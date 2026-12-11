"""MCP server for the car, over stdio or authenticated HTTP.

Read tools are always present. Control tools are registered only when
``SUBARU_ENABLE_CONTROLS=true``, and ``unlock`` only when ``SUBARU_ENABLE_UNLOCK=true``
as well, so a client of a default install cannot even see them.

The garage door tools exist only when ``MEROSS_ENABLE=true``, and its open and close
only when ``MEROSS_ENABLE_CONTROLS=true`` as well.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from subaru_mcp import extras, snapshot
from subaru_mcp.car import Car
from subaru_mcp.config import Settings
from subaru_mcp.controls import Controls
from subaru_mcp.errors import CarError, translate
from subaru_mcp.redact import install_log_scrubbing, scrub
from subaru_mcp.session import MySubaruSession

if TYPE_CHECKING:  # the garage package imports meross-iot, which is only loaded when enabled
    from subaru_mcp.garage.door import Garage
    from subaru_mcp.garage_safety import GarageSafety

_LOGGER = logging.getLogger(__name__)

INSTRUCTIONS = """\
Access to the owner's Subaru through MySubaru Connected Services.

- Use `status` (or the focused `fuel`, `tire_pressure`, `odometer`, `lock_status`)
  for every question. These read the snapshot cached on Subaru's servers and do
  not wake the car.
- `capabilities`, `maintenance`, `software_updates`, `remote_activity` and
  `valet_and_alerts` also read Subaru's servers only and never wake the car.
- `refresh_status` and `locate` wake the car and drain its 12V battery, which
  matters most on a car that sits for days. Only call them when the user
  explicitly asks for fresh data. They are limited by a wake budget.
- Always tell the user when the data was last reported by the car
  (`data_freshness`). Cached data can be days old.
- Errors look like `[CODE] message`. `UNSUPPORTED` means the vehicle or its plan
  lacks the feature: say so, do not retry.
"""

# Reads of Subaru's cached copy: no side effects.
_CACHED = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)
# Wakes have a real-world cost (12V battery), so they are not marked read-only
# and clients should confirm before running them.
_WAKE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
# Commands act on the physical car. Marked destructive so clients prompt first.
_CONTROL = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)

CONTROL_INSTRUCTIONS = """
Controls are enabled on this server. They act on the real car.

- Only send a command the user asked for in this conversation, once.
- `[UNCONFIRMED]` means the car did not confirm. Never resend on your own: tell
  the user and suggest checking `status`.
- `remote_start` needs an exact preset name from `list_climate_presets`. If the
  name does not match, show the real names and ask. Never pick a substitute.
- Each command wakes the car and counts against a command budget.
"""

GARAGE_INSTRUCTIONS = """
The owner's garage door (one Meross opener) is also available.

- `garage_status` reads the opener live. `open` means "not closed": the opener
  has one sensor, so a partly open door reads as open.
- `garage_activity` lists door commands and the movements seen while the server
  was monitoring. Movements during a gap in monitoring are not listed: say so
  rather than claiming the door did not move.
"""

GARAGE_CONTROL_INSTRUCTIONS = """
Garage controls are enabled. They move the real door.

- Only open or close the door when the user asked for it in this conversation, once.
- `[UNCONFIRMED]` means the sensor did not confirm. Never resend on your own: tell
  the user and suggest checking `garage_status`.
- Closing moves a heavy door where people, pets or cars may be. Mention that when
  the user may not be able to see the door.
"""

SAFETY_INSTRUCTIONS = """
Garage safety: `remote_start` and `garage_close` may return a `safety_warning`
(inside the message, for an `[UNCONFIRMED]` error). It means the car may be in the
closed garage with its engine running. Always pass it on to the user. Nothing was
blocked: the server cannot tell the garage from the driveway.
"""


def _guarded[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Scrub every result, and convert every failure into ``[CODE] message`` with no
    exception text."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        # One line per call and per outcome: the audit trail of what a client did.
        # Arguments are not logged.
        name = fn.__name__
        _LOGGER.info("Tool %s: called", name)
        try:
            result = await fn(*args, **kwargs)
        except Exception as exc:
            error = translate(exc)
            if isinstance(exc, CarError):
                _LOGGER.info("Tool %s: %s", name, error.code)
            else:
                _LOGGER.error("Tool %s: failed (%s)", name, type(exc).__name__)
            raise ToolError(str(error)) from None
        _LOGGER.info("Tool %s: ok", name)
        return scrub(result)

    return wrapper


def build_server(
    car: Car,
    controls: Controls | None = None,
    auth: Any = None,
    garage: Garage | None = None,
    safety: GarageSafety | None = None,
) -> FastMCP:
    """Build the server. Control tools exist only when *controls* is given, and
    garage tools only when *garage* is. *safety*, when given, adds the garage safety
    warning to `remote_start` and `garage_close`.

    *auth* is the OAuth provider for HTTP mode. stdio has no use for one: its
    security boundary is the process that launched it.
    """

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[dict[str, Any]]:
        if garage is not None:
            await garage.start()
        try:
            yield {}
        finally:
            try:
                if garage is not None:
                    await garage.shutdown()
            finally:
                await car.close()

    instructions = INSTRUCTIONS + (CONTROL_INSTRUCTIONS if controls else "")
    if garage is not None:
        instructions += GARAGE_INSTRUCTIONS
        if garage.controls_enabled:
            instructions += GARAGE_CONTROL_INSTRUCTIONS
    if safety is not None:
        instructions += SAFETY_INSTRUCTIONS
    mcp = FastMCP(
        "subaru",
        instructions=instructions,
        lifespan=lifespan,
        mask_error_details=True,
        auth=auth,
    )

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def status() -> dict:
        """Full cached snapshot of the car: fuel, odometer, tires, doors, windows,
        locks, last known location, warning lights, and when the car last reported.
        Does not wake the car. Use this by default."""
        return await car.status()

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def fuel() -> dict:
        """Cached fuel level, range and average MPG. Does not wake the car."""
        return snapshot.view(await car.status(), "fuel")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def tire_pressure() -> dict:
        """Cached tire pressures in PSI with the recommended values. Does not wake
        the car. Pressures only update while the car is moving."""
        return snapshot.view(await car.status(), "tire_pressure")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def odometer() -> dict:
        """Cached odometer reading in miles. Does not wake the car."""
        return snapshot.view(await car.status(), "odometer")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def lock_status() -> dict:
        """Cached door lock state as of the car's last report. Does not wake the
        car, so it can be stale: check `data_freshness` before calling it locked."""
        return snapshot.view(await car.status(), "lock_status")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def list_climate_presets() -> dict:
        """List remote-start climate presets by exact name. Does not wake the car.
        Returns UNSUPPORTED if the plan has no remote engine start."""
        return {"presets": await car.climate_presets()}

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def capabilities() -> dict:
        """What this car and its MySubaru plan support: remote start, climate and
        seat options, valet mode, lock and window reporting. Does not wake the car."""
        return await car.capabilities()

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def maintenance() -> dict:
        """Next scheduled services with miles remaining and the work each includes,
        plus the dealer service history. Does not wake the car."""
        return await car.read(extras.MAINTENANCE)

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def software_updates() -> dict:
        """Over-the-air software update campaigns for the car and whether each is
        installed. Does not wake the car."""
        return await car.read(extras.SOFTWARE_UPDATES)

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def remote_activity() -> dict:
        """Log of remote actions on the car this month (lock, unlock, engine start,
        locate, alerts), from any app or device on the account. Use it to audit
        what was done remotely. Does not wake the car."""
        return await car.read(extras.REMOTE_ACTIVITY)

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def valet_and_alerts() -> dict:
        """Valet mode status and settings, and the boundary, speed and curfew
        alerts configured for the car. Read-only. Does not wake the car."""
        return await car.read(extras.VALET_AND_ALERTS)

    @mcp.tool(annotations=_WAKE)
    @_guarded
    async def refresh_status() -> dict:
        """WAKES THE CAR and drains its 12V battery. Asks the car to report fresh
        status, then returns the full snapshot. Only use when the user explicitly
        asks for fresh data. Limited by a wake budget; can take a few minutes."""
        return await car.refresh()

    @mcp.tool(annotations=_WAKE)
    @_guarded
    async def locate() -> dict:
        """WAKES THE CAR and drains its 12V battery. Returns its current location.
        For the last known location without waking the car, use `status`. Limited
        by a wake budget; can take a few minutes."""
        return snapshot.view(await car.refresh(), "location")

    if controls is not None:
        _register_controls(mcp, controls, safety)
    if garage is not None:
        _register_garage(mcp, garage, safety)
    return mcp


# Live reads of the opener: no side effects.
_GARAGE_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)
# The activity log is local to this machine.
_GARAGE_LOG = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


def _register_garage(mcp: FastMCP, garage: Garage, safety: GarageSafety | None) -> None:
    @mcp.tool(annotations=_GARAGE_READ)
    @_guarded
    async def garage_status() -> dict:
        """Live state of the garage door: `door` is closed, open or unknown, where
        open means "not closed" (one sensor). Also whether the opener is online,
        when this was read, and whether it answered over the LAN or the cloud."""
        return await garage.status()

    @mcp.tool(annotations=_GARAGE_LOG)
    @_guarded
    async def garage_activity(limit: Annotated[int, Field(ge=1, le=200)] = 20) -> dict:
        """Recent garage door activity, newest first: open and close commands sent
        through this server, door movements seen from any source (wall button,
        remote, Meross app), and when monitoring started and stopped. Movements
        during a monitoring gap are not recorded."""
        return garage.activity(limit)

    if not garage.controls_enabled:
        return

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def garage_open() -> dict:
        """MOVES THE GARAGE DOOR: opens it, giving access to the garage. Only when
        the user explicitly asks. Checks the door first and sends nothing if it is
        already open. Waits up to a minute for the sensor to confirm."""
        return await garage.open()

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def garage_close() -> dict:
        """MOVES THE GARAGE DOOR: closes it. Only when the user explicitly asks.
        Checks the door first and sends nothing if it is already closed. Waits up
        to a minute for the sensor to confirm the door is down."""
        if safety is not None:
            return await safety.garage_close(garage.close)
        return await garage.close()


def _register_controls(mcp: FastMCP, controls: Controls, safety: GarageSafety | None) -> None:
    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def lock() -> dict:
        """ACTS ON THE CAR: locks all doors. Wakes the car."""
        return await controls.lock()

    if controls.unlock_enabled:

        @mcp.tool(annotations=_CONTROL)
        @_guarded
        async def unlock(door: Literal["all", "driver", "tailgate"] = "all") -> dict:
            """ACTS ON THE CAR: unlocks doors, leaving the car open to anyone nearby.
            Only when the user explicitly asks. `door` is all doors, the driver's
            door only, or the tailgate only. Wakes the car."""
            return await controls.unlock(door)

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def remote_start(preset_name: str) -> dict:
        """ACTS ON THE CAR: starts the engine with a climate preset. `preset_name`
        must exactly match a name from `list_climate_presets` (case is ignored);
        otherwise nothing is sent and the real names are returned. Never start the
        engine in an enclosed space such as a closed garage. Wakes the car."""
        if safety is not None:
            return await safety.remote_start(lambda: controls.remote_start(preset_name))
        return await controls.remote_start(preset_name)

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def remote_stop() -> dict:
        """ACTS ON THE CAR: stops an engine that was started remotely. Wakes the car."""
        if safety is not None:
            return await safety.remote_stop(controls.remote_stop)
        return await controls.remote_stop()

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def horn(stop: bool = False) -> dict:
        """ACTS ON THE CAR: sounds the horn and flashes the lights, which is loud
        and public. `stop=true` ends it early. Wakes the car."""
        return await controls.horn(stop)

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def lights(stop: bool = False) -> dict:
        """ACTS ON THE CAR: flashes the lights without the horn. `stop=true` ends
        it early. Wakes the car."""
        return await controls.lights(stop)

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def save_climate_preset(
        name: Annotated[str, Field(min_length=1, max_length=30)],
        temperature_f: Annotated[int, Field(ge=60, le=85)],
        run_time_minutes: Literal[5, 10] = 10,
        air_mode: Literal[
            "auto", "face", "feet", "face_and_feet", "feet_and_defrost", "defrost"
        ] = "auto",
        fan_speed: Literal["auto", "low", "medium", "high"] = "auto",
        recirculate: bool = False,
        rear_defrost: bool = False,
        air_conditioning: bool = False,
        driver_seat_heat: Literal["off", "low", "medium", "high"] = "off",
        passenger_seat_heat: Literal["off", "low", "medium", "high"] = "off",
    ) -> dict:
        """Creates a remote-start climate preset on the MySubaru account, or replaces
        the user preset with the same name. Up to 4 user presets. Does not start
        the car or wake it. Seat cooling can only be set in the MySubaru app."""
        return await controls.save_climate_preset(
            name,
            temperature_f,
            run_time_minutes,
            air_mode,
            fan_speed,
            recirculate,
            rear_defrost,
            air_conditioning,
            driver_seat_heat,
            passenger_seat_heat,
        )

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def delete_climate_preset(name: str) -> dict:
        """Deletes a user climate preset from the MySubaru account by exact name
        (case is ignored). Built-in presets cannot be deleted. Does not wake the car."""
        return await controls.delete_climate_preset(name)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="subaru-mcp", description=__doc__)
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=os.environ.get("SUBARU_MCP_TRANSPORT", "stdio"),
        help="stdio for a local client (default); http for remote clients through a tunnel",
    )
    args = parser.parse_args(argv)

    install_log_scrubbing()
    # stdout carries the MCP protocol on stdio, so logs go to stderr.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # subarulink's DEBUG output includes the PIN and raw API responses.
    logging.getLogger("subarulink").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    # meross-iot logs its auth token, login parameters and raw device messages,
    # some of them at ERROR. The garage package logs its own failures instead.
    logging.getLogger("meross_iot").setLevel(logging.CRITICAL)

    settings = Settings.from_env()
    session = MySubaruSession(settings)
    car = Car(session, settings)
    controls = Controls(session, settings) if settings.enable_controls else None
    try:
        garage = _build_garage(settings)
        safety = _build_safety(settings, car, garage)
    except CarError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    _LOGGER.info(
        "Transport %s. Controls %s, unlock %s. Garage %s. Garage safety warning %s",
        args.transport,
        "ENABLED" if settings.enable_controls else "disabled",
        "ENABLED" if settings.enable_unlock else "disabled",
        "off" if garage is None else "controls ENABLED" if garage.controls_enabled else "read-only",
        "on" if safety else "off (needs the garage and subaru-mcp-set-home)",
    )
    if args.transport == "stdio":
        build_server(car, controls, garage=garage, safety=safety).run(
            transport="stdio", show_banner=False
        )
        return

    from subaru_mcp import http  # imported late: stdio never needs the OAuth stack

    try:
        auth = http.load_auth(settings)  # raises rather than serve unprotected
    except CarError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    http.run_http(build_server(car, controls, auth, garage, safety), settings)


def _build_safety(settings: Settings, car: Car, garage: Garage | None) -> GarageSafety | None:
    """The garage safety warning, or None without the garage or a recorded home.
    Raises if the home file exists but cannot be trusted."""
    if garage is None:
        return None
    from subaru_mcp.garage_safety import GarageSafety, load_home

    home = load_home(settings.home_path)
    if home is None:
        return None
    return GarageSafety(home, car, garage)


def _build_garage(settings: Settings) -> Garage | None:
    """The garage, or None when ``MEROSS_ENABLE`` is off. Imported only when on."""
    from subaru_mcp.garage.settings import GarageSettings

    garage_settings = GarageSettings.from_env(settings)
    if garage_settings is None:
        return None
    from subaru_mcp.garage.door import Garage
    from subaru_mcp.garage.settings import load_meross_credentials

    return Garage(garage_settings, lambda: load_meross_credentials(settings))


if __name__ == "__main__":
    main()
