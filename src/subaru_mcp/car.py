"""Reads from the single vehicle on the MySubaru account.

This module only reads, through ``session.MySubaruSession``:

* subarulink's ``Controller.fetch`` reads the snapshot cached on Subaru's servers.
  It does not wake the car.
* ``Vehicle.get`` GETs a fixed allowlist of other server-side data (maintenance,
  software updates, activity log, valet and alert settings) that subarulink has no
  method for.
* subarulink's ``Controller.update`` asks the car to report fresh status and
  location. It wakes the telematics unit, so it sits behind the wake budget.

No control command (lock, unlock, engine, horn, lights, charge) is called here.
The VIN never appears in a return value.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import subarulink.const as sc

from subaru_mcp import errors, extras, snapshot
from subaru_mcp.budget import Budget
from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError
from subaru_mcp.session import FETCH_TIMEOUT, NOT_SENT_TO_CAR, MySubaruSession, Vehicle

_LOGGER = logging.getLogger(__name__)

WAKE_TIMEOUT = 300  # seconds, subarulink polls the car for up to a few minutes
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
    """Reads from MySubaru, and the one budgeted wake. Every call goes through the session."""

    def __init__(
        self, session: MySubaruSession, settings: Settings, *, budget: Budget | None = None
    ) -> None:
        self._session = session
        self._clock = session.clock
        self._budget = budget or Budget(
            settings.wake_log_path, settings.wake_cooldown, settings.wake_daily_cap, self._clock
        )

    async def close(self) -> None:
        await self._session.close()

    async def _snapshot(self, vehicle: Vehicle, *, source: str, force: bool = False) -> dict:
        ctrl, vin = vehicle.ctrl, vehicle.vin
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
        return snapshot.build(
            info,
            await vehicle.plan(),
            vehicle.raw(),
            datetime.fromtimestamp(self._clock(), UTC),
            source=source,
            partial=partial,
        )

    # --- cached reads (never wake the car) ------------------------------------

    async def status(self) -> dict:
        """Snapshot cached on Subaru's servers."""

        async def operation(vehicle: Vehicle) -> dict:
            return await self._snapshot(
                vehicle, source="cached on Subaru's servers; car was not woken"
            )

        return await self._session.run(operation)

    async def climate_presets(self) -> list[dict]:
        async def operation(vehicle: Vehicle) -> list[dict]:
            async with asyncio.timeout(FETCH_TIMEOUT):
                # Raises VehicleNotSupported without a remote-start capable plan.
                await vehicle.ctrl.list_climate_preset_names(vehicle.vin)
                info = await vehicle.ctrl.get_data(vehicle.vin)
            return [
                {label: preset.get(key) for label, key in _PRESET_FIELDS}
                for preset in info.get(sc.VEHICLE_CLIMATE) or []
            ]

        return await self._session.run(operation)

    async def capabilities(self) -> dict:
        """What the car and plan support. Uses only data returned at login."""

        async def operation(vehicle: Vehicle) -> dict:
            described = vehicle.raw().get("switchVehicle") or {}
            return extras.shape_capabilities(described, await vehicle.plan())

        return await self._session.run(operation)

    async def read(self, spec: extras.Read) -> dict:
        """Server-side data subarulink has no method for: maintenance, updates, alerts."""

        async def operation(vehicle: Vehicle) -> dict:
            return spec.shape(await vehicle.get(*spec.paths, optional=spec.optional))

        return await self._session.run(operation)

    # --- wake (drains the 12V battery, budgeted) ------------------------------

    def wake_budget(self) -> dict:
        return self._budget.summary()

    async def refresh(self) -> dict:
        """Wake the car, wait for it to report, and return the fresh snapshot."""

        async def operation(vehicle: Vehicle) -> dict:
            vehicle.require_remote("refresh")
            with self._budget.charge(refund_on=NOT_SENT_TO_CAR):
                _LOGGER.info("Waking the car for a status refresh")
                async with asyncio.timeout(WAKE_TIMEOUT):
                    confirmed = await vehicle.ctrl.update(vehicle.vin, force=True)
            if not confirmed:
                raise CarError(
                    errors.VEHICLE_UNAVAILABLE,
                    "The car did not confirm the refresh. Cached data is unchanged.",
                )
            return await self._snapshot(
                vehicle, source="car was woken and reported fresh data", force=True
            )

        fresh = await self._session.run(operation)
        fresh["wake_budget"] = self._budget.summary()
        return fresh
