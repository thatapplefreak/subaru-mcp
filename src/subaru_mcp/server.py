"""MCP server for the car, over stdio or authenticated HTTP.

Read tools are always present. Control tools are registered only when
``SUBARU_ENABLE_CONTROLS=true``, and ``unlock`` only when ``SUBARU_ENABLE_UNLOCK=true``
as well, so a client of a default install cannot even see them.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from subaru_mcp import errors
from subaru_mcp.addons import AddonContext, Register, load_addons
from subaru_mcp.car import Car
from subaru_mcp.config import Settings
from subaru_mcp.controls import Controls
from subaru_mcp.errors import CarError, translate
from subaru_mcp.redact import install_log_scrubbing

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


def _guarded[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Convert every failure into ``[CODE] message`` with no exception text."""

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
        return result

    return wrapper


def _slice(snapshot: dict, *keys: str) -> dict:
    return {key: snapshot[key] for key in (*keys, "data_freshness")}


def build_server(
    car: Car,
    controls: Controls | None = None,
    auth: Any = None,
    addons: Sequence[tuple[str, Register]] = (),
    settings: Settings | None = None,
) -> FastMCP:
    """Build the server. Control tools exist only when *controls* is given.

    *auth* is the OAuth provider for HTTP mode. stdio has no use for one: its
    security boundary is the process that launched it. *addons* are
    ``(name, register)`` pairs from ``load_addons``; each adds its own tools.
    """
    closers: list[Callable[[], Awaitable[None]]] = []

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {}
        finally:
            for closer in reversed(closers):
                try:
                    await closer()
                except Exception as exc:
                    _LOGGER.warning("Add-on shutdown failed (%s)", type(exc).__name__)
            await car.close()

    mcp = FastMCP(
        "subaru",
        instructions=INSTRUCTIONS + (CONTROL_INSTRUCTIONS if controls else ""),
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
        return _slice(await car.status(), "fuel")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def tire_pressure() -> dict:
        """Cached tire pressures in PSI with the recommended values. Does not wake
        the car. Pressures only update while the car is moving."""
        snapshot = await car.status()
        if snapshot["tire_pressure_psi"] is None:
            raise CarError(errors.UNSUPPORTED, "This vehicle does not report tire pressures.")
        return _slice(snapshot, "tire_pressure_psi")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def odometer() -> dict:
        """Cached odometer reading in miles. Does not wake the car."""
        return _slice(await car.status(), "odometer_miles")

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def lock_status() -> dict:
        """Cached door lock state as of the car's last report. Does not wake the
        car, so it can be stale: check `data_freshness` before calling it locked."""
        snapshot = await car.status()
        if snapshot["locks"] is None:
            raise CarError(errors.UNSUPPORTED, "This vehicle does not report door lock status.")
        return _slice(snapshot, "locks", "doors")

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
        return await car.maintenance()

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def software_updates() -> dict:
        """Over-the-air software update campaigns for the car and whether each is
        installed. Does not wake the car."""
        return await car.software_updates()

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def remote_activity() -> dict:
        """Log of remote actions on the car this month (lock, unlock, engine start,
        locate, alerts), from any app or device on the account. Use it to audit
        what was done remotely. Does not wake the car."""
        return await car.remote_activity()

    @mcp.tool(annotations=_CACHED)
    @_guarded
    async def valet_and_alerts() -> dict:
        """Valet mode status and settings, and the boundary, speed and curfew
        alerts configured for the car. Read-only. Does not wake the car."""
        return await car.valet_and_alerts()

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
        snapshot = await car.refresh()
        return {**_slice(snapshot, "location"), "wake_budget": snapshot["wake_budget"]}

    if controls is not None:
        _register_controls(mcp, controls)
    for name, register in addons:
        context = AddonContext(
            mcp=mcp,
            settings=settings or car._settings,
            car=car,
            controls=controls,
            guarded=_guarded,
            read_only=_CACHED,
            destructive=_CONTROL,
            _closers=closers,
        )
        register(context)
        _LOGGER.info("Add-on %s: loaded", name)
    return mcp


def _register_controls(mcp: FastMCP, controls: Controls) -> None:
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
        return await controls.remote_start(preset_name)

    @mcp.tool(annotations=_CONTROL)
    @_guarded
    async def remote_stop() -> dict:
        """ACTS ON THE CAR: stops an engine that was started remotely. Wakes the car."""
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

    settings = Settings.from_env()
    try:
        addons = load_addons(settings.addons)
    except CarError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    car = Car(settings)
    controls = Controls(car, settings) if settings.enable_controls else None
    _LOGGER.info(
        "Transport %s. Controls %s, unlock %s",
        args.transport,
        "ENABLED" if settings.enable_controls else "disabled",
        "ENABLED" if settings.enable_unlock else "disabled",
    )
    if args.transport == "stdio":
        build_server(car, controls, addons=addons, settings=settings).run(
            transport="stdio", show_banner=False
        )
        return

    from subaru_mcp import http  # imported late: stdio never needs the OAuth stack

    try:
        auth = http.load_auth(settings)  # raises rather than serve unprotected
    except CarError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    http.run_http(build_server(car, controls, auth, addons, settings), settings)


if __name__ == "__main__":
    main()
