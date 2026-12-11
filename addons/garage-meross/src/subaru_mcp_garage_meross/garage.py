"""Garage door logic, and the one combined action: open the garage, then start the car.

Safety rules:

* ``leave_for_daycare`` starts the engine only after the opener *reports* the
  door open. Any error, an unknown state or a timeout stops before the car is
  touched.
* Remote start is sent at most once, through the core's ``Controls``, so its
  preset matching, command budget and ``[UNCONFIRMED]`` handling all apply. It is
  never retried here.
* For a while after this add-on starts the car, closing the garage is refused
  unless the caller says the car is outside.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp_garage_meross.opener import Opener

if TYPE_CHECKING:
    from subaru_mcp.car import Car
    from subaru_mcp.controls import Controls

_LOGGER = logging.getLogger(__name__)

GARAGE_NOT_OPEN = "GARAGE_NOT_OPEN"
DOOR_TIMEOUT = 45  # seconds; a door takes about 10 to 15 to travel
POLL_EVERY = 3
CLOSE_GUARD_SECONDS = 15 * 60  # longer than the longest remote-start run time (10 min)
# Errors the core raises before a command leaves for the car.
_NOTHING_SENT = {
    errors.INVALID_PRESET,
    errors.COMMAND_BUDGET,
    errors.UNSUPPORTED,
    errors.AUTH_NOT_CONFIGURED,
    errors.PIN_INVALID,
}


def _door(state: bool | None) -> str:
    return {True: "open", False: "closed"}.get(state, "unknown")


class Garage:
    def __init__(
        self,
        opener: Opener,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        timeout: float = DOOR_TIMEOUT,
        poll_every: float = POLL_EVERY,
    ) -> None:
        self._opener = opener
        self._sleep = sleep
        self._clock = clock
        self._timeout = timeout
        self._poll_every = poll_every
        self._last_start: float | None = None  # when this add-on last sent remote start

    async def _meross[T](self, call: Callable[[], Awaitable[T]]) -> T:
        try:
            return await call()
        except CarError:
            raise
        except TimeoutError:
            raise CarError(errors.TIMEOUT, "The Meross service did not answer in time.") from None
        except Exception as exc:
            _LOGGER.warning("Meross call failed (%s)", type(exc).__name__)
            raise CarError(
                errors.SERVICE_UNAVAILABLE, "The Meross service returned an error."
            ) from None

    async def _wait_for(self, want_open: bool) -> bool:
        waited = 0.0
        while True:
            if await self._meross(self._opener.is_open) is want_open:
                return True
            if waited >= self._timeout:
                return False
            await self._sleep(self._poll_every)
            waited += self._poll_every

    # --- tools -------------------------------------------------------------------

    async def status(self) -> dict:
        return {"garage_door": _door(await self._meross(self._opener.is_open))}

    async def open(self) -> dict:
        if await self._meross(self._opener.is_open) is True:
            return {"garage_door": "open", "note": "It was already open."}
        await self._meross(self._opener.open)
        if not await self._wait_for(True):
            raise CarError(
                errors.UNCONFIRMED,
                f"Sent open, but the door did not report open within {self._timeout:g} "
                "seconds. Check `garage_status` before trying again.",
            )
        return {"garage_door": "open", "confirmed": True}

    async def close(self, car_is_outside: bool = False) -> dict:
        recent = self._last_start is not None and (
            self._clock() - self._last_start < CLOSE_GUARD_SECONDS
        )
        if recent and not car_is_outside:
            raise CarError(
                errors.INVALID_ARGUMENT,
                "The car was remote started from here in the last 15 minutes and may be "
                "running in the garage. Nothing was sent. Only close it once the car is "
                "outside: confirm that with the user, then call again with "
                "car_is_outside=true.",
            )
        await self._meross(self._opener.close)
        if not await self._wait_for(False):
            raise CarError(
                errors.UNCONFIRMED,
                f"Sent close, but the door did not report closed within {self._timeout:g} "
                "seconds. Check `garage_status`.",
            )
        return {"garage_door": "closed", "confirmed": True}

    async def leave(self, preset: str, car: Car, controls: Controls) -> dict:
        """Open the garage, confirm it is open, then remote start once."""
        # Checks that need nothing sent, so a bad setup does not leave the door open.
        presets = [item.get("name") or "" for item in await car.climate_presets()]
        if not any(name.casefold() == preset.strip().casefold() for name in presets):
            listed = ", ".join(f'"{name}"' for name in presets) or "none"
            raise CarError(
                errors.INVALID_PRESET,
                f"GARAGE_DEPARTURE_PRESET does not match a climate preset. Nothing was "
                f"done. Presets on this car: {listed}.",
            )
        budget = controls.budget()
        if budget.get("daily_cap") == 0 or budget.get("next_command_allowed_at") != "now":
            raise CarError(
                errors.COMMAND_BUDGET,
                "The car's command budget is spent, so the car could not be started. The "
                f"garage was not opened. Next command allowed at "
                f"{budget.get('next_command_allowed_at')}.",
            )

        try:
            if await self._meross(self._opener.is_open) is not True:
                _LOGGER.info("Departure: opening the garage")
                await self._meross(self._opener.open)
                if not await self._wait_for(True):
                    raise CarError(
                        GARAGE_NOT_OPEN,
                        f"The garage door did not report open within {self._timeout:g} "
                        "seconds. The car was NOT started.",
                    )
        except CarError as exc:
            if exc.code == GARAGE_NOT_OPEN:
                raise
            raise CarError(
                GARAGE_NOT_OPEN,
                f"Could not confirm the garage door is open ({exc.message}) The car was "
                "NOT started.",
            ) from None

        _LOGGER.info("Departure: garage reports open, starting the car")
        self._last_start = self._clock()  # set before sending: a start may happen unconfirmed
        try:
            result: dict[str, Any] = await controls.remote_start(preset)
        except CarError as exc:
            if exc.code in _NOTHING_SENT:
                self._last_start = None
            raise CarError(exc.code, f"The garage door is open. {exc.message}") from None
        return {"garage_door": "open", **result}
