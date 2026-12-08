"""One authenticated session to the single vehicle on the MySubaru account.

This module only reads:

* ``fetch`` reads the snapshot cached on Subaru's servers. It does not wake the car.
* ``_read`` GETs a fixed allowlist of other server-side data (maintenance, software
  updates, activity log, valet and alert settings) that subarulink has no method for.
* ``update`` asks the car to report fresh status and location. It wakes the
  telematics unit, so it sits behind the wake budget.

Every operation starts on a MySubaru session no older than ``SESSION_MAX_AGE``.
Subaru drops an unused session after about half an hour, long before subarulink's
own four-hour re-login, and answers an expired one with HTTP 401, which
subarulink's session check raises instead of recovering from. Until the four
hours were up, every call failed. See ``docs/mysubaru-api.md``.

No control command (lock, unlock, engine, horn, lights, charge) is called here.
The VIN stays inside this class and never appears in a return value.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import aiohttp
import subarulink
import subarulink.const as sc

from subaru_mcp import errors, extras
from subaru_mcp.config import Credentials, Settings, load_credentials, load_device_id
from subaru_mcp.errors import CarError, log_detail, translate
from subaru_mcp.redact import register_secret
from subaru_mcp.wake import WakeBudget

_LOGGER = logging.getLogger(__name__)

FETCH_TIMEOUT = 90  # seconds, cached read from Subaru's servers
WAKE_TIMEOUT = 300  # seconds, subarulink polls the car for up to a few minutes
CONNECT_RETRY_DELAY = 60  # seconds between login attempts after a failure
# Seconds a MySubaru session is trusted for. Measured on 2026-12-08: a session left
# unused still answered after 20 minutes and was dead (HTTP 401) after 35.
SESSION_MAX_AGE = 5 * 60
_NEVER = datetime(1990, 1, 1, tzinfo=UTC)  # subarulink's "never fetched" is 1980

_UNKNOWN = "UNKNOWN"


def humanize_age(seconds: float) -> str:
    seconds = max(seconds, 0)
    if seconds < 90:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone().isoformat(timespec="seconds")


def _state(value: Any) -> str:
    if value is None:
        return _UNKNOWN
    # Subaru reports a shut window or sunroof as "CLOSE"; doors use "CLOSED".
    return "CLOSED" if value == sc.WINDOW_CLOSED else str(value)


def _number(value: Any) -> float | None:
    """Sensor value as a number, or None for missing and sentinel values."""
    if value is None or value in sc.BAD_SENSOR_VALUES:
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _pressure(value: Any) -> float | None:
    number = _number(value)
    return number if number else None  # subarulink reports an unknown tire as 0


def _all_equal(values: list[str], wanted: str) -> bool | None:
    """True if every value is *wanted*, False if any differs, None if any unknown."""
    if not values or any(value in sc.BAD_BINARY_SENSOR_VALUES for value in values):
        return None
    return all(value == wanted for value in values)


def build_snapshot(info: dict[str, Any], capabilities: dict[str, Any], now: datetime) -> dict:
    """Turn subarulink's ``VehicleInfo`` into the dict tools return. No VIN."""
    status = info.get(sc.VEHICLE_STATUS) or {}
    health = info.get(sc.VEHICLE_HEALTH) or {}
    if not status:
        raise CarError(errors.NO_DATA, "MySubaru returned no status data for the vehicle.")

    reported = status.get(sc.TIMESTAMP)
    if isinstance(reported, datetime) and reported.tzinfo is None:
        reported = reported.replace(tzinfo=UTC)
    fetched = info.get(sc.VEHICLE_LAST_FETCH)
    woken = info.get(sc.VEHICLE_LAST_UPDATE)

    recommended = health.get(sc.HEALTH_RECOMMENDED_TIRE_PRESSURE) or {}
    tires = None
    if capabilities.get("tire_pressure"):
        tires = {
            "front_left": _pressure(status.get(sc.TIRE_PRESSURE_FL)),
            "front_right": _pressure(status.get(sc.TIRE_PRESSURE_FR)),
            "rear_left": _pressure(status.get(sc.TIRE_PRESSURE_RL)),
            "rear_right": _pressure(status.get(sc.TIRE_PRESSURE_RR)),
            "recommended_front": recommended.get(sc.HEALTH_RECOMMENDED_TIRE_PRESSURE_FRONT),
            "recommended_rear": recommended.get(sc.HEALTH_RECOMMENDED_TIRE_PRESSURE_REAR),
        }

    doors = {
        "front_left": _state(status.get(sc.DOOR_FRONT_LEFT_POSITION)),
        "front_right": _state(status.get(sc.DOOR_FRONT_RIGHT_POSITION)),
        "rear_left": _state(status.get(sc.DOOR_REAR_LEFT_POSITION)),
        "rear_right": _state(status.get(sc.DOOR_REAR_RIGHT_POSITION)),
        "tailgate": _state(status.get(sc.DOOR_BOOT_POSITION)),
        "hood": _state(status.get(sc.DOOR_ENGINE_HOOD_POSITION)),
    }
    windows = {
        name: _state(status[key])
        for name, key in (
            ("front_left", sc.WINDOW_FRONT_LEFT_STATUS),
            ("front_right", sc.WINDOW_FRONT_RIGHT_STATUS),
            ("rear_left", sc.WINDOW_REAR_LEFT_STATUS),
            ("rear_right", sc.WINDOW_REAR_RIGHT_STATUS),
            ("sunroof", sc.WINDOW_SUNROOF_STATUS),
        )
        if key in status
    }
    locks = {
        "front_left": _state(status.get(sc.LOCK_FRONT_LEFT_STATUS)),
        "front_right": _state(status.get(sc.LOCK_FRONT_RIGHT_STATUS)),
        "rear_left": _state(status.get(sc.LOCK_REAR_LEFT_STATUS)),
        "rear_right": _state(status.get(sc.LOCK_REAR_RIGHT_STATUS)),
        "tailgate": _state(status.get(sc.LOCK_BOOT_STATUS)),
    }
    locks["all_locked"] = _all_equal(list(locks.values()), sc.LOCK_LOCKED)

    odometer = _number(status.get(sc.ODOMETER))
    features = health.get(sc.HEALTH_FEATURES) or {}
    return {
        "vehicle": {
            "model_year": info.get(sc.VEHICLE_MODEL_YEAR),
            "model": info.get(sc.VEHICLE_MODEL_NAME),
            "telematics_generation": capabilities.get("telematics_generation"),
        },
        "plan": {
            "subscription_active": capabilities.get("subscription_active"),
            "remote_services": capabilities.get("remote_services"),
            "remote_engine_start": capabilities.get("remote_engine_start"),
        },
        "data_freshness": {
            "car_last_reported_at": _iso(reported) if isinstance(reported, datetime) else None,
            "age": humanize_age((now - reported).total_seconds())
            if isinstance(reported, datetime)
            else "unknown",
            "read_from_subaru_at": _iso(fetched) if fetched and fetched > _NEVER else None,
            "car_last_woken_by_this_server_at": _iso(woken) if woken and woken > _NEVER else None,
        },
        "ignition": _state(status.get(sc.VEHICLE_STATE)),
        "odometer_miles": int(odometer) if odometer is not None else None,
        "fuel": {
            "remaining_percent": _number(status.get(sc.REMAINING_FUEL_PERCENT)),
            "range_miles": _number(status.get(sc.DIST_TO_EMPTY)),
            "average_mpg": _number(status.get(sc.AVG_FUEL_CONSUMPTION)),
        },
        "tire_pressure_psi": tires,
        "doors": doors,
        "windows": windows,
        "locks": locks if capabilities.get("lock_status") else None,
        "location": {
            "latitude": status.get(sc.LATITUDE),
            "longitude": status.get(sc.LONGITUDE),
            "valid": bool(status.get(sc.LOCATION_VALID)),
        },
        "warning_lights": {
            "any_active": bool(health.get(sc.HEALTH_TROUBLE)),
            "active": sorted(
                code for code, item in features.items() if item.get(sc.HEALTH_TROUBLE)
            ),
        },
    }


_PRESET_FIELDS = (
    ("name", sc.PRESET_NAME),
    ("type", sc.PRESET_TYPE),
    ("run_time_minutes", sc.RUNTIME),
    ("temperature_f", sc.TEMP_F),
    ("air_mode", sc.MODE),
    ("fan_speed", sc.FAN_SPEED),
    ("recirculation", sc.RECIRCULATE),
    ("rear_defrost", sc.REAR_DEFROST),
    ("driver_seat", sc.HEAT_SEAT_LEFT),
    ("passenger_seat", sc.HEAT_SEAT_RIGHT),
)


class Car:
    def __init__(
        self,
        settings: Settings,
        *,
        credentials_loader: Callable[[Settings], Credentials] = load_credentials,
        controller_factory: Callable[..., Any] = subarulink.Controller,
        session_factory: Callable[[], Any] = aiohttp.ClientSession,
        budget: WakeBudget | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._credentials_loader = credentials_loader
        self._controller_factory = controller_factory
        self._session_factory = session_factory
        self._clock = clock
        self._budget = budget or WakeBudget(
            settings.wake_log_path, settings.wake_cooldown, settings.wake_daily_cap, clock
        )
        self._lock = asyncio.Lock()
        self._session: Any = None
        self._ctrl: Any = None
        self._vin: str | None = None
        self._has_pin = False
        self._latched: CarError | None = None  # a login failure that must not be retried
        self._retry_after = 0.0
        self._session_at = 0.0  # when the current MySubaru session was logged in

    # --- connection ----------------------------------------------------------

    async def _connect(self) -> None:
        if self._latched is not None:
            raise self._latched
        if self._ctrl is not None:
            return
        if self._clock() < self._retry_after:
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "The last MySubaru login attempt failed. Try again in a minute.",
            )
        device_id = load_device_id(self._settings)
        if device_id is None:
            raise CarError(
                errors.DEVICE_2FA_REQUIRED,
                "This device is not registered with MySubaru. Run `uv run subaru-mcp-login`.",
            )
        credentials = await asyncio.to_thread(self._credentials_loader, self._settings)
        session = self._session_factory()
        try:
            ctrl = self._controller_factory(
                session,
                credentials.username,
                credentials.password,
                device_id,
                credentials.pin or "",
                self._settings.device_name,
                country=self._settings.country,
            )
            async with asyncio.timeout(FETCH_TIMEOUT):
                found = await ctrl.connect()
            if not found:
                raise CarError(errors.VEHICLE_UNAVAILABLE, "No vehicle on the MySubaru account.")
            if not ctrl.device_registered:
                raise CarError(
                    errors.DEVICE_2FA_REQUIRED,
                    "This device is not registered with MySubaru. Run `uv run subaru-mcp-login`.",
                )
            vins = ctrl.get_vehicles()
            if len(vins) != 1:
                raise CarError(
                    errors.VEHICLE_UNAVAILABLE,
                    f"Expected exactly one vehicle on the account, found {len(vins)}.",
                )
        except BaseException as exc:
            await session.close()
            if isinstance(exc, Exception):
                error = translate(exc)
                if error.code == errors.AUTH_FAILURE:
                    self._latched = error  # retrying a bad password can lock the account
                else:
                    self._retry_after = self._clock() + CONNECT_RETRY_DELAY
                raise error from None
            raise
        self._session, self._ctrl, self._vin = session, ctrl, vins[0]
        register_secret(vins[0])  # belt and braces on top of the VIN pattern
        self._has_pin = credentials.pin is not None
        self._session_at = self._clock()
        _LOGGER.info("Connected to MySubaru")

    async def _ensure_session(self) -> None:
        """Log in again unless the session is recent. Sends nothing to the car.

        subarulink keeps a session for four hours and, before most requests, asks
        Subaru whether it is still valid. Subaru answers that question for an
        expired session with HTTP 401, which subarulink raises instead of logging
        in again. And ``remote_start`` sends its first request with no check at
        all. Dropping the cookie first makes the check log in afresh.
        """
        age = self._clock() - self._session_at
        if age < SESSION_MAX_AGE:
            return
        connection = self._ctrl._connection
        connection.reset_session()
        async with asyncio.timeout(FETCH_TIMEOUT):
            renewed = await connection.validate_session(self._vin)
        if not renewed:
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "MySubaru did not accept a new login. Nothing was sent to the car.",
            )
        self._session_at = self._clock()
        _LOGGER.info("MySubaru session renewed")

    def distrust_session(self) -> None:
        """Make the next operation log in again, whatever the session's age."""
        self._session_at = 0.0

    async def close(self) -> None:
        session, self._session, self._ctrl, self._vin = self._session, None, None, None
        if session is not None:
            await session.close()

    def _capabilities(self) -> dict[str, Any]:
        ctrl, vin = self._ctrl, self._vin
        return {
            "telematics_generation": ctrl.get_api_gen(vin),
            "subscription_active": ctrl.get_subscription_status(vin),
            "remote_services": ctrl.get_remote_status(vin),
            "remote_engine_start": ctrl.get_res_status(vin),
            "tire_pressure": ctrl.has_tpms(vin),
        }

    async def _snapshot(self, *, force: bool = False) -> dict:
        ctrl, vin = self._ctrl, self._vin
        partial = False
        async with asyncio.timeout(FETCH_TIMEOUT):
            try:
                await ctrl.fetch(vin, force=force)
            except (KeyError, ValueError, TypeError) as exc:
                # subarulink could not parse part of Subaru's reply. g4 responses are
                # still being characterized upstream, so keep whatever it did parse.
                _LOGGER.warning("Status response only partly parsed (%s)", type(exc).__name__)
                partial = True
            info = await ctrl.get_data(vin)
            capabilities = self._capabilities()
            capabilities["lock_status"] = await ctrl.has_lock_status(vin)
        snapshot = build_snapshot(info, capabilities, datetime.fromtimestamp(self._clock(), UTC))
        extras.enrich_snapshot(snapshot, ctrl.get_raw_data(vin))
        if partial:
            snapshot["data_freshness"]["partial"] = (
                "MySubaru sent data this server could not fully read. Some fields are missing."
            )
        return snapshot

    async def _run(self, operation: Callable[[], Any]) -> Any:
        async with self._lock:
            try:
                await self._connect()
                await self._ensure_session()
                return await operation()
            except Exception as exc:
                error = translate(exc)
                if error.code == errors.AUTH_FAILURE:
                    # Renewing the session logs in again. A rejected password must
                    # stop that for good, or repeated tries could lock the account.
                    self._latched = error
                if error is not exc:
                    # An unexplained failure may be a dead session: do not reuse it.
                    self.distrust_session()
                    _LOGGER.warning("MySubaru call failed: %s (%s)", error.code, log_detail(exc))
                raise error from None

    async def _read(self, *paths: str, optional: bool = False) -> dict[str, Any]:
        """GET allowlisted read-only endpoints. Returns ``{path: data}``.

        subarulink exposes no public way to make its own requests, so this uses the
        controller's connection object. The contract tests pin that dependency.
        """
        connection = self._ctrl._connection
        replies: dict[str, Any] = {}
        async with asyncio.timeout(FETCH_TIMEOUT):
            await connection.validate_session(self._vin)
            for path in paths:
                if path not in extras.READ_ENDPOINTS:
                    raise CarError(errors.INTERNAL, "That data is not on the read allowlist.")
                params = {"vin": self._vin} if path in extras.NEEDS_VIN else None
                try:
                    reply = await connection.get(path, params)
                    if not reply.get("success"):
                        raise CarError(
                            errors.SERVICE_UNAVAILABLE, "MySubaru did not return that data."
                        )
                    replies[path] = reply.get("data")
                except Exception:
                    if not optional:
                        raise
                    replies[path] = extras.UNAVAILABLE
        return replies

    # --- cached reads (never wake the car) ------------------------------------

    async def status(self) -> dict:
        """Snapshot cached on Subaru's servers."""
        snapshot = await self._run(self._snapshot)
        snapshot["data_freshness"]["source"] = "cached on Subaru's servers; car was not woken"
        return snapshot

    async def climate_presets(self) -> list[dict]:
        async def operation() -> list[dict]:
            ctrl, vin = self._ctrl, self._vin
            async with asyncio.timeout(FETCH_TIMEOUT):
                # Raises VehicleNotSupported without a remote-start capable plan.
                await ctrl.list_climate_preset_names(vin)
                info = await ctrl.get_data(vin)
            return [
                {label: preset.get(key) for label, key in _PRESET_FIELDS}
                for preset in info.get(sc.VEHICLE_CLIMATE) or []
            ]

        return await self._run(operation)

    async def capabilities(self) -> dict:
        """What the car and plan support. Uses only data returned at login."""

        async def operation() -> dict:
            ctrl, vin = self._ctrl, self._vin
            plan = self._capabilities()
            async with asyncio.timeout(FETCH_TIMEOUT):
                plan["lock_status"] = await ctrl.has_lock_status(vin)
            vehicle = ctrl.get_raw_data(vin).get("switchVehicle") or {}
            return extras.shape_capabilities(vehicle, plan)

        return await self._run(operation)

    async def maintenance(self) -> dict:
        async def operation() -> dict:
            replies = await self._read(extras.MAINTENANCE_SCHEDULE, extras.SERVICE_HISTORY)
            return extras.shape_maintenance(
                replies[extras.MAINTENANCE_SCHEDULE], replies[extras.SERVICE_HISTORY]
            )

        return await self._run(operation)

    async def software_updates(self) -> dict:
        async def operation() -> dict:
            replies = await self._read(extras.OTA_CAMPAIGNS)
            return extras.shape_software_updates(replies[extras.OTA_CAMPAIGNS])

        return await self._run(operation)

    async def remote_activity(self) -> dict:
        async def operation() -> dict:
            replies = await self._read(extras.USAGE_REPORT)
            return extras.shape_remote_activity(replies[extras.USAGE_REPORT])

        return await self._run(operation)

    async def valet_and_alerts(self) -> dict:
        async def operation() -> dict:
            replies = await self._read(
                extras.VALET_STATUS,
                extras.VALET_SETTINGS,
                extras.BOUNDARY_ALERT,
                extras.SPEED_ALERT,
                extras.CURFEW_ALERT,
                optional=True,
            )
            return extras.shape_valet_and_alerts(replies)

        return await self._run(operation)

    # --- wake (drains the 12V battery, budgeted) ------------------------------

    def wake_budget(self) -> dict:
        return self._budget.summary()

    async def refresh(self) -> dict:
        """Wake the car, wait for it to report, and return the fresh snapshot."""

        async def operation() -> dict:
            ctrl, vin = self._ctrl, self._vin
            if not ctrl.get_remote_status(vin):
                raise CarError(
                    errors.UNSUPPORTED,
                    "Refreshing from the car needs an active remote services plan (Companion+).",
                )
            if not self._has_pin:
                raise CarError(
                    errors.AUTH_NOT_CONFIGURED,
                    "SUBARU_PIN is not configured, so the car cannot be woken.",
                )
            if ctrl.invalid_pin_entered():
                raise translate(subarulink.PINLockoutProtect("PIN lockout"))
            self._budget.reserve()
            _LOGGER.info("Waking the car for a status refresh")
            async with asyncio.timeout(WAKE_TIMEOUT):
                confirmed = await ctrl.update(vin, force=True)
            if not confirmed:
                raise CarError(
                    errors.VEHICLE_UNAVAILABLE,
                    "The car did not confirm the refresh. Cached data is unchanged.",
                )
            snapshot = await self._snapshot(force=True)
            snapshot["data_freshness"]["source"] = "car was woken and reported fresh data"
            return snapshot

        snapshot = await self._run(operation)
        snapshot["wake_budget"] = self._budget.summary()
        return snapshot
