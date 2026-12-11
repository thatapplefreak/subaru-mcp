"""Reads from the single vehicle on the MySubaru account.

This module only reads, through ``session.MySubaruSession``:

* ``fetch`` reads the snapshot cached on Subaru's servers. It does not wake the car.
* ``Link.get`` GETs a fixed allowlist of other server-side data (maintenance, software
  updates, activity log, valet and alert settings) that subarulink has no method for.
* ``update`` asks the car to report fresh status and location. It wakes the
  telematics unit, so it sits behind the wake budget.

No control command (lock, unlock, engine, horn, lights, charge) is called here.
The VIN never appears in a return value.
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

from subaru_mcp import errors, extras, snapshot
from subaru_mcp.budget import Budget
from subaru_mcp.config import Settings
from subaru_mcp.credentials import Credentials, load_credentials
from subaru_mcp.errors import CarError
from subaru_mcp.session import FETCH_TIMEOUT, NOT_SENT_TO_CAR, Link, MySubaruSession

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
        self,
        settings: Settings,
        *,
        credentials_loader: Callable[[Settings], Credentials] = load_credentials,
        controller_factory: Callable[..., Any] = subarulink.Controller,
        session_factory: Callable[[], Any] = aiohttp.ClientSession,
        budget: Budget | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.session = MySubaruSession(
            settings,
            credentials_loader=credentials_loader,
            controller_factory=controller_factory,
            session_factory=session_factory,
            clock=clock,
        )
        self._clock = clock
        self._budget = budget or Budget(
            settings.wake_log_path, settings.wake_cooldown, settings.wake_daily_cap, clock
        )

    async def close(self) -> None:
        await self.session.close()

    async def _snapshot(self, link: Link, *, source: str, force: bool = False) -> dict:
        ctrl, vin = link.ctrl, link.vin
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
            capabilities = link.plan()
            capabilities["lock_status"] = await ctrl.has_lock_status(vin)
        return snapshot.build(
            info,
            capabilities,
            ctrl.get_raw_data(vin),
            datetime.fromtimestamp(self._clock(), UTC),
            source=source,
            partial=partial,
        )

    # --- cached reads (never wake the car) ------------------------------------

    async def status(self) -> dict:
        """Snapshot cached on Subaru's servers."""

        async def operation(link: Link) -> dict:
            return await self._snapshot(
                link, source="cached on Subaru's servers; car was not woken"
            )

        return await self.session.run(operation)

    async def climate_presets(self) -> list[dict]:
        async def operation(link: Link) -> list[dict]:
            async with asyncio.timeout(FETCH_TIMEOUT):
                # Raises VehicleNotSupported without a remote-start capable plan.
                await link.ctrl.list_climate_preset_names(link.vin)
                info = await link.ctrl.get_data(link.vin)
            return [
                {label: preset.get(key) for label, key in _PRESET_FIELDS}
                for preset in info.get(sc.VEHICLE_CLIMATE) or []
            ]

        return await self.session.run(operation)

    async def capabilities(self) -> dict:
        """What the car and plan support. Uses only data returned at login."""

        async def operation(link: Link) -> dict:
            plan = link.plan()
            async with asyncio.timeout(FETCH_TIMEOUT):
                plan["lock_status"] = await link.ctrl.has_lock_status(link.vin)
            vehicle = link.ctrl.get_raw_data(link.vin).get("switchVehicle") or {}
            return extras.shape_capabilities(vehicle, plan)

        return await self.session.run(operation)

    async def read(self, read: extras.Read) -> dict:
        """Server-side data subarulink has no method for: maintenance, updates, alerts."""

        async def operation(link: Link) -> dict:
            return read.shape(await link.get(*read.paths, optional=read.optional))

        return await self.session.run(operation)

    # --- wake (drains the 12V battery, budgeted) ------------------------------

    def wake_budget(self) -> dict:
        return self._budget.summary()

    async def refresh(self) -> dict:
        """Wake the car, wait for it to report, and return the fresh snapshot."""

        async def operation(link: Link) -> dict:
            link.require_remote("refresh")
            with self._budget.spend(refund_on=NOT_SENT_TO_CAR):
                _LOGGER.info("Waking the car for a status refresh")
                async with asyncio.timeout(WAKE_TIMEOUT):
                    confirmed = await link.ctrl.update(link.vin, force=True)
            if not confirmed:
                raise CarError(
                    errors.VEHICLE_UNAVAILABLE,
                    "The car did not confirm the refresh. Cached data is unchanged.",
                )
            return await self._snapshot(
                link, source="car was woken and reported fresh data", force=True
            )

        fresh = await self.session.run(operation)
        fresh["wake_budget"] = self._budget.summary()
        return fresh
