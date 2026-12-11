"""Commands that act on the car. Off unless ``SUBARU_ENABLE_CONTROLS=true``.

Only commands that ``subarulink`` implements and other owners use every day are
here: lock, unlock, horn, lights, remote start and stop, and editing climate
presets. There is no generic "send this request" path.

Rules every command follows:

* The car must have remote services, a PIN must be configured, and a previously
  rejected PIN blocks everything (three bad PINs lock the MySubaru account).
* Each command starts on a fresh MySubaru session (see ``session.py``), so a
  stale one cannot fail it, and is charged to a command budget before it is sent.
* Success is reported only when subarulink says the car confirmed it. Anything
  else is ``UNCONFIRMED``: the command is never retried here.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import subarulink
import subarulink.const as sc

from subaru_mcp import errors
from subaru_mcp.budget import Budget
from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError, log_detail
from subaru_mcp.session import NOT_SENT_TO_CAR, Link, MySubaruSession
from subaru_mcp.times import local_iso

_LOGGER = logging.getLogger(__name__)

# Errors that keep their own meaning (PIN_INVALID, UNSUPPORTED, AUTH_FAILURE, ...)
# instead of becoming UNCONFIRMED. Only NOT_SENT_TO_CAR among them refunds the charge.
_REPORTED_AS_THEMSELVES = (
    subarulink.InvalidPIN,
    subarulink.PINLockoutProtect,
    subarulink.VehicleNotSupported,
    subarulink.InvalidCredentials,
    subarulink.IncompleteCredentials,
)

COMMAND_TIMEOUT = 330  # subarulink polls for up to about five minutes
MAX_USER_PRESETS = 4

DOORS = {"all": sc.ALL_DOORS, "driver": sc.DRIVERS_DOOR, "tailgate": sc.TAILGATE_DOOR}
AIR_MODES = {
    "auto": sc.MODE_AUTO,
    "face": sc.MODE_FACE,
    "feet": sc.MODE_FEET,
    "face_and_feet": sc.MODE_SPLIT,
    "feet_and_defrost": sc.MODE_FEET_DEFROST,
    "defrost": sc.MODE_DEFROST,
}
FAN_SPEEDS = {
    "auto": sc.FAN_SPEED_AUTO,
    "low": sc.FAN_SPEED_LOW,
    "medium": sc.FAN_SPEED_MED,
    "high": sc.FAN_SPEED_HI,
}
SEAT_HEAT = {
    "off": sc.HEAT_SEAT_OFF,
    "low": sc.HEAT_SEAT_LOW,
    "medium": sc.HEAT_SEAT_MED,
    "high": sc.HEAT_SEAT_HI,
}

# Subaru's rejection reasons look like "NegativeAcknowledge:ignitionIsOn". Only text
# of that shape is passed on; the rest of the exception can hold the VIN.
_REASON_RE = re.compile(r"\b([A-Za-z]{3,40}:[A-Za-z0-9]{1,40})\s*$")


def _reason(exc: BaseException) -> str:
    match = _REASON_RE.search(str(exc))
    if not match or match.group(1).endswith(":null") or match.group(1).endswith(":None"):
        return ""
    return f" Subaru's reason: {match.group(1)}."


def _text_bool(value: bool) -> str:
    return "true" if value else "false"  # the API wants these as strings


class Controls:
    def __init__(
        self,
        session: MySubaruSession,
        settings: Settings,
        budget: Budget | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._session = session
        self._clock = clock
        self.unlock_enabled = settings.enable_unlock
        self._budget = budget or Budget(
            settings.command_log_path,
            settings.command_cooldown,
            settings.command_daily_cap,
            clock,
            noun="command",
            code=errors.COMMAND_BUDGET,
        )

    def budget(self) -> dict:
        return self._budget.summary()

    async def _command(
        self,
        name: str,
        send: Callable[[Any, str], Awaitable[bool]],
        *,
        unconfirmed: str = "It may or may not have happened. Check `status` before trying again.",
        prepare: Callable[[Any, str], Awaitable[Any]] | None = None,
    ) -> dict:

        async def operation(link: Link) -> dict:
            ctrl, vin = link.ctrl, link.vin
            link.require_remote("command")
            if prepare is not None:
                await prepare(ctrl, vin)  # validation that must pass before anything is sent
            with self._budget.spend(refund_on=NOT_SENT_TO_CAR):
                _LOGGER.info("Command %s: sending", name)
                try:
                    async with asyncio.timeout(COMMAND_TIMEOUT):
                        confirmed = await send(ctrl, vin)
                except (subarulink.RemoteServiceFailure, TimeoutError) as exc:
                    _LOGGER.warning("Command %s: not confirmed (%s)", name, log_detail(exc))
                    raise CarError(
                        errors.UNCONFIRMED,
                        f"The car did not confirm `{name}`.{_reason(exc)} {unconfirmed}",
                    ) from None
                except _REPORTED_AS_THEMSELVES:
                    raise  # the budget refunds only NOT_SENT_TO_CAR
                except subarulink.SubaruException as exc:
                    # MySubaru failed somewhere between accepting the request and reporting
                    # its result. Whether the car acted is unknown, so it must not read as
                    # a plain failure that a client would retry. The session sees the
                    # cause and will not reuse itself.
                    _LOGGER.warning("Command %s: MySubaru error (%s)", name, log_detail(exc))
                    raise CarError(
                        errors.UNCONFIRMED,
                        f"MySubaru returned an error while `{name}` was being sent. {unconfirmed}",
                    ) from None
            if not confirmed:
                _LOGGER.warning("Command %s: not confirmed", name)
                raise CarError(
                    errors.UNCONFIRMED, f"The car did not confirm `{name}`. {unconfirmed}"
                )
            _LOGGER.info("Command %s: confirmed by the car", name)
            return {
                "command": name,
                "confirmed": True,
                "confirmed_at": local_iso(self._clock()),
                "note": "Cached `status` updates when the car next reports, not instantly.",
            }

        result = await self._session.run(operation)
        result["command_budget"] = self._budget.summary()
        return result

    # --- doors ---------------------------------------------------------------------

    async def lock(self) -> dict:
        return await self._command("lock", lambda ctrl, vin: ctrl.lock(vin))

    async def unlock(self, door: str = "all") -> dict:
        if not self.unlock_enabled:
            raise CarError(
                errors.UNSUPPORTED, "Unlock is disabled. Set SUBARU_ENABLE_UNLOCK=true to allow it."
            )
        if door not in DOORS:
            raise CarError(errors.INVALID_ARGUMENT, f"door must be one of: {', '.join(DOORS)}.")
        return await self._command(
            f"unlock ({door})", lambda ctrl, vin: ctrl.unlock(vin, DOORS[door])
        )

    # --- horn and lights -------------------------------------------------------------

    async def horn(self, stop: bool = False) -> dict:
        if stop:
            return await self._command("horn stop", lambda ctrl, vin: ctrl.horn_stop(vin))
        return await self._command("horn", lambda ctrl, vin: ctrl.horn(vin))

    async def lights(self, stop: bool = False) -> dict:
        if stop:
            return await self._command("lights stop", lambda ctrl, vin: ctrl.lights_stop(vin))
        return await self._command("lights", lambda ctrl, vin: ctrl.lights(vin))

    # --- engine ----------------------------------------------------------------------

    async def remote_start(self, preset_name: str) -> dict:
        """Start the engine with a climate preset named exactly (ignoring case)."""
        chosen: dict[str, str] = {}

        async def resolve(ctrl: Any, vin: str) -> None:
            names = await ctrl.list_climate_preset_names(vin)
            matches = [name for name in names if name.casefold() == preset_name.strip().casefold()]
            if len(matches) != 1:
                listed = ", ".join(f'"{name}"' for name in names) or "none"
                raise CarError(
                    errors.INVALID_PRESET,
                    f"No climate preset is named exactly that. Nothing was sent. "
                    f"Presets on this car: {listed}.",
                )
            chosen["name"] = matches[0]

        async def send(ctrl: Any, vin: str) -> bool:
            return await ctrl.remote_start(vin, chosen["name"])

        result = await self._command(
            "remote_start",
            send,
            prepare=resolve,
            unconfirmed=(
                "On some cars (reported on 2026 Outbacks) the engine starts even when MySubaru "
                "reports this. "
                "Do not send it again. Check `status`, or look at the car."
            ),
        )
        result["preset"] = chosen["name"]
        return result

    async def remote_stop(self) -> dict:
        return await self._command("remote_stop", lambda ctrl, vin: ctrl.remote_stop(vin))

    # --- climate presets (stored on Subaru's servers; nothing is sent to the car) ----

    async def _edit_presets(self, name: str, edit: Callable[[Any, str], Awaitable[dict]]) -> dict:

        async def operation(link: Link) -> dict:
            try:
                async with asyncio.timeout(COMMAND_TIMEOUT):
                    return await edit(link.ctrl, link.vin)
            except subarulink.SubaruException as exc:
                # subarulink re-validates every preset it saves, including ones made in
                # the MySubaru app with settings it does not know (seat cooling).
                if type(exc) is subarulink.SubaruException and str(exc).startswith("Invalid"):
                    raise CarError(
                        errors.UNSUPPORTED,
                        "An existing preset uses a setting this server cannot re-save, such "
                        "as seat cooling. Edit presets in the MySubaru app. Nothing changed.",
                    ) from None
                raise

        _LOGGER.info("Preset change %s: sending", name)
        result = await self._session.run(operation)
        _LOGGER.info("Preset change %s: saved", name)
        return result

    async def save_climate_preset(
        self,
        name: str,
        temperature_f: int,
        run_time_minutes: int = 10,
        air_mode: str = "auto",
        fan_speed: str = "auto",
        recirculate: bool = False,
        rear_defrost: bool = False,
        air_conditioning: bool = False,
        driver_seat_heat: str = "off",
        passenger_seat_heat: str = "off",
    ) -> dict:
        """Create a user preset, or replace the one with the same name."""
        name = name.strip()
        problems = []
        if not 1 <= len(name) <= 30:
            problems.append("name must be 1 to 30 characters")
        if not sc.TEMP_F_MIN <= temperature_f <= sc.TEMP_F_MAX:
            problems.append(f"temperature_f must be {sc.TEMP_F_MIN} to {sc.TEMP_F_MAX}")
        if run_time_minutes not in (5, 10):
            problems.append("run_time_minutes must be 5 or 10")
        for label, value, allowed in (
            ("air_mode", air_mode, AIR_MODES),
            ("fan_speed", fan_speed, FAN_SPEEDS),
            ("driver_seat_heat", driver_seat_heat, SEAT_HEAT),
            ("passenger_seat_heat", passenger_seat_heat, SEAT_HEAT),
        ):
            if value not in allowed:
                problems.append(f"{label} must be one of: {', '.join(allowed)}")
        if problems:
            raise CarError(errors.INVALID_ARGUMENT, "; ".join(problems) + ". Nothing was saved.")

        preset = {
            sc.PRESET_NAME: name,
            sc.RUNTIME: str(run_time_minutes),
            sc.TEMP_F: str(temperature_f),
            sc.MODE: AIR_MODES[air_mode],
            sc.FAN_SPEED: FAN_SPEEDS[fan_speed],
            sc.RECIRCULATE: sc.RECIRCULATE_ON if recirculate else sc.RECIRCULATE_OFF,
            sc.REAR_DEFROST: _text_bool(rear_defrost),
            sc.REAR_AC: _text_bool(air_conditioning),
            sc.HEAT_SEAT_LEFT: SEAT_HEAT[driver_seat_heat],
            sc.HEAT_SEAT_RIGHT: SEAT_HEAT[passenger_seat_heat],
        }

        async def edit(ctrl: Any, vin: str) -> dict:
            all_names = await ctrl.list_climate_preset_names(vin)
            existing = list(await ctrl.get_user_climate_preset_data(vin))
            user_names = {item[sc.PRESET_NAME].casefold() for item in existing}
            if name.casefold() in {n.casefold() for n in all_names} - user_names:
                raise CarError(
                    errors.INVALID_ARGUMENT,
                    "That name belongs to a built-in preset. Choose another. Nothing was saved.",
                )
            kept = [p for p in existing if p[sc.PRESET_NAME].casefold() != name.casefold()]
            replaced = len(kept) != len(existing)
            if len(kept) >= MAX_USER_PRESETS:
                raise CarError(
                    errors.INVALID_ARGUMENT,
                    f"MySubaru allows {MAX_USER_PRESETS} user presets and all are used. "
                    "Delete one first. Nothing was saved.",
                )
            if not await ctrl.update_user_climate_presets(vin, [*kept, preset]):
                raise CarError(errors.UNCONFIRMED, "MySubaru did not confirm saving the preset.")
            return {"saved": name, "replaced_existing": replaced}

        return await self._edit_presets(f"save {name!r}", edit)

    async def delete_climate_preset(self, name: str) -> dict:
        """Delete a user preset named exactly (ignoring case). Built-ins cannot be deleted."""

        async def edit(ctrl: Any, vin: str) -> dict:
            existing = await ctrl.get_user_climate_preset_data(vin)
            matches = [
                p[sc.PRESET_NAME]
                for p in existing
                if p[sc.PRESET_NAME].casefold() == name.strip().casefold()
            ]
            if len(matches) != 1:
                listed = ", ".join(f'"{p[sc.PRESET_NAME]}"' for p in existing) or "none"
                raise CarError(
                    errors.INVALID_PRESET,
                    f"No user preset is named exactly that. Nothing was deleted. "
                    f"User presets: {listed}.",
                )
            if len(existing) == 1:
                # subarulink refuses to save an empty list, so the last one cannot go.
                raise CarError(
                    errors.UNSUPPORTED,
                    "This is the only user preset, and MySubaru's API cannot save an empty "
                    "list. Delete it in the MySubaru app. Nothing was deleted.",
                )
            if not await ctrl.delete_climate_preset_by_name(vin, matches[0]):
                raise CarError(errors.UNCONFIRMED, "MySubaru did not confirm deleting the preset.")
            return {"deleted": matches[0]}

        return await self._edit_presets(f"delete {name!r}", edit)
