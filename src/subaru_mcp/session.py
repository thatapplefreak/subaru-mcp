"""The one MySubaru session, and the rules every request to MySubaru follows.

``MySubaruSession.run(operation)`` is the only way to reach MySubaru. It:

* logs in on first use, and never again after MySubaru rejects the password
  (repeated tries could lock the account);
* runs one operation at a time;
* starts every operation on a session no older than ``SESSION_MAX_AGE``. Subaru
  drops an unused session after about half an hour, long before subarulink's own
  four-hour re-login, and answers an expired one with HTTP 401, which
  subarulink's session check raises instead of recovering from. See
  ``docs/mysubaru-api.md``;
* turns every failure into a ``CarError`` with a fixed message, and does not
  reuse the session after a failure that anything outside this server caused
  (an exception from subarulink, aiohttp or a timeout), even when the operation
  turned that exception into its own ``CarError``. A refusal this server decides
  on by itself, with no exception behind it, leaves the session alone.

The operation gets a ``Vehicle``: subarulink's ``Controller``, the VIN and the checks
every remote request needs. The VIN stays inside this module and the operations; it
never appears in a return value.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import aiohttp
import subarulink

from subaru_mcp import errors, extras
from subaru_mcp.config import Settings
from subaru_mcp.credentials import Credentials, load_credentials, load_device_id
from subaru_mcp.errors import CarError, log_detail, translate
from subaru_mcp.redact import register_secret

_LOGGER = logging.getLogger(__name__)

FETCH_TIMEOUT = 90  # seconds, one read from Subaru's servers
CONNECT_RETRY_DELAY = 60  # seconds between login attempts after a failure
# Seconds a MySubaru session is trusted for. Measured on 2026-12-08: a session left
# unused still answered after 20 minutes and was dead (HTTP 401) after 35.
SESSION_MAX_AGE = 5 * 60

# Raised by subarulink only before a request is sent: a PIN already rejected once,
# or no plan for the feature. Nothing else proves that. InvalidPIN and
# InvalidCredentials can also come back while subarulink polls for the result of a
# command MySubaru already accepted, so they do not belong here.
NOT_SENT_TO_CAR = (subarulink.PINLockoutProtect, subarulink.VehicleNotSupported)

Purpose = Literal["refresh", "command"]
_REMOTE_REFUSALS: dict[Purpose, tuple[str, str]] = {
    "refresh": (
        "Refreshing from the car needs an active remote services plan (Companion+).",
        "SUBARU_PIN is not configured, so the car cannot be woken.",
    ),
    "command": (
        "Remote commands need an active remote services plan (Companion+).",
        "SUBARU_PIN is not configured, so commands cannot be sent.",
    ),
}


def _outside_cause(exc: BaseException) -> BaseException | None:
    """The first exception in *exc*'s chain that is not one of this server's ``CarError``s."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if not isinstance(current, CarError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


@dataclass(frozen=True)
class Vehicle:
    """The one car, as an operation inside ``MySubaruSession.run`` sees it."""

    ctrl: Any  # subarulink.Controller, already logged in
    vin: str
    has_pin: bool

    def require_remote(self, purpose: Purpose) -> None:
        """Refuse, before anything is sent, unless the car can take a remote request."""
        no_plan, no_pin = _REMOTE_REFUSALS[purpose]
        if not self.ctrl.get_remote_status(self.vin):
            raise CarError(errors.UNSUPPORTED, no_plan)
        if not self.has_pin:
            raise CarError(errors.AUTH_NOT_CONFIGURED, no_pin)
        if self.ctrl.invalid_pin_entered():
            raise translate(subarulink.PINLockoutProtect("PIN lockout"))

    async def plan(self) -> dict[str, Any]:
        """What the car and its plan support, from the data returned at login."""
        ctrl, vin = self.ctrl, self.vin
        async with asyncio.timeout(FETCH_TIMEOUT):
            lock_status = await ctrl.has_lock_status(vin)
        return {
            "telematics_generation": ctrl.get_api_gen(vin),
            "subscription_active": ctrl.get_subscription_status(vin),
            "remote_services": ctrl.get_remote_status(vin),
            "remote_engine_start": ctrl.get_res_status(vin),
            "tire_pressure": ctrl.has_tpms(vin),
            "lock_status": lock_status,
        }

    def raw(self) -> dict[str, Any]:
        """Subaru's raw replies as subarulink last stored them."""
        return self.ctrl.get_raw_data(self.vin)

    async def get(self, *paths: str, optional: bool = False) -> dict[str, Any]:
        """GET allowlisted read-only endpoints. Returns ``{path: data}``.

        subarulink exposes no public way to make its own requests, so this uses the
        controller's connection object. The contract tests pin that dependency.
        With *optional*, a path that fails reads as ``extras.UNAVAILABLE``.
        """
        connection = self.ctrl._connection
        replies: dict[str, Any] = {}
        async with asyncio.timeout(FETCH_TIMEOUT):
            await connection.validate_session(self.vin)
            for path in paths:
                if path not in extras.READ_ENDPOINTS:
                    raise CarError(errors.INTERNAL, "That data is not on the read allowlist.")
                params = {"vin": self.vin} if path in extras.NEEDS_VIN else None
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


class MySubaruSession:
    def __init__(
        self,
        settings: Settings,
        *,
        credentials_loader: Callable[[Settings], Credentials] = load_credentials,
        controller_factory: Callable[..., Any] = subarulink.Controller,
        http_factory: Callable[[], Any] = aiohttp.ClientSession,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._credentials_loader = credentials_loader
        self._controller_factory = controller_factory
        self._http_factory = http_factory
        self.clock = clock
        self._lock = asyncio.Lock()
        self._http: Any = None
        self._vehicle: Vehicle | None = None
        self._latched: CarError | None = None  # a login failure that must not be retried
        self._retry_after = 0.0
        self._session_at = 0.0  # when the current MySubaru session was logged in

    async def run[T](self, operation: Callable[[Vehicle], Awaitable[T]]) -> T:
        """Run *operation* on a fresh session. Every failure is a ``CarError``."""
        async with self._lock:
            try:
                vehicle = await self._connect()
                await self._ensure_session(vehicle)
                return await operation(vehicle)
            except Exception as exc:
                error = translate(exc)
                if error.code == errors.AUTH_FAILURE:
                    # Renewing the session logs in again. A rejected password must
                    # stop that for good, or repeated tries could lock the account.
                    self._latched = error
                if _outside_cause(exc) is not None:
                    # An unexplained failure may be a dead session: do not reuse it.
                    self._session_at = 0.0
                if error is not exc:
                    _LOGGER.warning("MySubaru call failed: %s (%s)", error.code, log_detail(exc))
                raise error from None

    async def close(self) -> None:
        http, self._http, self._vehicle = self._http, None, None
        if http is not None:
            await http.close()

    async def _connect(self) -> Vehicle:
        if self._latched is not None:
            raise self._latched
        if self._vehicle is not None:
            return self._vehicle
        if self.clock() < self._retry_after:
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
        http = self._http_factory()
        try:
            ctrl = self._controller_factory(
                http,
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
            await http.close()
            if isinstance(exc, Exception) and translate(exc).code != errors.AUTH_FAILURE:
                self._retry_after = self.clock() + CONNECT_RETRY_DELAY
            raise
        register_secret(vins[0])  # belt and braces on top of the VIN pattern
        self._http = http
        self._vehicle = Vehicle(ctrl, vins[0], credentials.pin is not None)
        self._session_at = self.clock()
        _LOGGER.info("Connected to MySubaru")
        return self._vehicle

    async def _ensure_session(self, vehicle: Vehicle) -> None:
        """Log in again unless the session is recent. Sends nothing to the car.

        subarulink keeps a session for four hours and, before most requests, asks
        Subaru whether it is still valid. Subaru answers that question for an
        expired session with HTTP 401, which subarulink raises instead of logging
        in again. And ``remote_start`` sends its first request with no check at
        all. Dropping the cookie first makes the check log in afresh.
        """
        if self.clock() - self._session_at < SESSION_MAX_AGE:
            return
        connection = vehicle.ctrl._connection
        connection.reset_session()
        async with asyncio.timeout(FETCH_TIMEOUT):
            renewed = await connection.validate_session(vehicle.vin)
        if not renewed:
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "MySubaru did not accept a new login. Nothing was sent to the car.",
            )
        self._session_at = self.clock()
        _LOGGER.info("MySubaru session renewed")
