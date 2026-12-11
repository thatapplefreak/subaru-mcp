"""subaru-mcp add-on: Meross garage door tools.

Enable with ``SUBARU_MCP_ADDONS=garage_meross``. Secrets ``MEROSS_EMAIL`` and
``MEROSS_PASSWORD`` are read like the MySubaru login (environment, or the
private env file, ``op://`` references allowed). Optional settings:
``MEROSS_API_BASE``, ``MEROSS_GARAGE_NAME``, and ``GARAGE_DEPARTURE_PRESET``,
the exact climate preset ``leave_for_daycare`` starts the car with.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from subaru_mcp_garage_meross.garage import Garage
from subaru_mcp_garage_meross.opener import DEFAULT_API_BASE, MerossOpener, Opener

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from subaru_mcp.addons import AddonContext

_LOGGER = logging.getLogger(__name__)

ENV_EMAIL = "MEROSS_EMAIL"
ENV_PASSWORD = "MEROSS_PASSWORD"  # noqa: S105 (variable name, not a secret)

INSTRUCTIONS = """
Garage door tools (Meross) are enabled. They act on a real garage door.

- `garage_status` reads the door. `garage_open` and `garage_close` move it; only
  when the user asked.
- Never remote start the car with the garage closed. Use `leave_for_daycare`,
  which starts the car only after the door reports open, instead of calling
  `garage_open` and `remote_start` yourself.
- Never close the garage while the car may be running inside it.
"""


def register(
    context: AddonContext,
    env: Mapping[str, str] | None = None,
    opener_factory: Callable[..., Opener] = MerossOpener,
) -> Garage:
    env = os.environ if env is None else env
    secrets = context.load_secrets((ENV_EMAIL, ENV_PASSWORD), (ENV_EMAIL, ENV_PASSWORD), env)
    opener = opener_factory(
        secrets[ENV_EMAIL],
        secrets[ENV_PASSWORD],
        (env.get("MEROSS_API_BASE") or DEFAULT_API_BASE).strip().rstrip("/"),
        (env.get("MEROSS_GARAGE_NAME") or "").strip() or None,
    )
    garage = Garage(opener)
    context.on_shutdown(opener.shutdown)
    context.add_instructions(INSTRUCTIONS)
    mcp, guarded = context.mcp, context.guarded

    @mcp.tool(annotations=context.read_only)
    @guarded
    async def garage_status() -> dict:
        """Whether the garage door is open, closed or unknown, as the Meross opener
        reports it now. Does not move the door or touch the car."""
        return await garage.status()

    @mcp.tool(annotations=context.destructive)
    @guarded
    async def garage_open() -> dict:
        """MOVES THE GARAGE DOOR: opens it and waits until it reports open. Only when
        the user asks. Does not start the car."""
        return await garage.open()

    @mcp.tool(annotations=context.destructive)
    @guarded
    async def garage_close(car_is_outside: bool = False) -> dict:
        """MOVES THE GARAGE DOOR: closes it and waits until it reports closed. Only
        when the user asks. Never close it while the car may be running inside.
        Within 15 minutes of `leave_for_daycare` starting the car this refuses unless
        `car_is_outside=true`, which you may only pass after the user confirms it."""
        return await garage.close(car_is_outside)

    preset = (env.get("GARAGE_DEPARTURE_PRESET") or "").strip()
    car, controls = context.car, context.controls
    if controls is None:
        _LOGGER.warning(
            "leave_for_daycare is off: it needs SUBARU_ENABLE_CONTROLS=true to start the car."
        )
    elif not preset:
        _LOGGER.warning("leave_for_daycare is off: set GARAGE_DEPARTURE_PRESET to a preset name.")
    else:

        @mcp.tool(annotations=context.destructive)
        @guarded
        async def leave_for_daycare() -> dict:
            """MOVES THE GARAGE DOOR AND STARTS THE ENGINE. Opens the garage, waits until
            the opener reports it open, then remote starts the car once with the
            configured climate preset. If the door does not report open, the car is
            NOT started. Never resend after `[UNCONFIRMED]`: check `status`."""
            return await garage.leave(preset, car, controls)

    return garage
