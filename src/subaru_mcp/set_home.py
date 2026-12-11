"""Record home: ``uv run subaru-mcp-set-home``, with the car parked in the garage.

Reads the car's last known position from the snapshot cached on Subaru's servers
(it does not wake the car), shows it, and saves it as home only after asking.
Home turns on the garage safety warning (see ``garage_safety.py``). It is kept in
``~/.config/subaru-mcp/home.json``, mode 0600, never in the repository.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable

from subaru_mcp.car import Car
from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError, translate
from subaru_mcp.garage_safety import CarReads, Home, car_position, load_home, save_home
from subaru_mcp.redact import install_log_scrubbing
from subaru_mcp.session import MySubaruSession

READ_TIMEOUT = 120


async def run_set_home(
    settings: Settings,
    car: CarReads,
    *,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> int:
    """Run the flow. Returns a process exit code."""
    try:
        async with asyncio.timeout(READ_TIMEOUT):
            snapshot = await car.status()
    except Exception as exc:
        say(str(exc) if isinstance(exc, CarError) else str(translate(exc)))
        return 1

    position = car_position(snapshot)
    if position is None:
        say("MySubaru has no valid position for the car, so home cannot be recorded.")
        say("Drive the car into the garage, turn it off, and try again later.")
        return 1

    reported = (snapshot.get("location") or {}).get("reported_at") or (
        snapshot.get("data_freshness") or {}
    ).get("car_last_reported_at")
    say(f"The car's last known position: {position[0]}, {position[1]}")
    say(f"Reported by the car at {reported or 'an unknown time'}.")
    say("It should be parked in the garage now, and should not have moved since then.")

    try:
        old = load_home(settings.home_path)
    except CarError as exc:
        say(f"{exc.message} It will be replaced.")
        old = None
    home = Home(*position) if old is None else Home(*position, radius_m=old.radius_m)
    if old is not None:
        say(f"That is {old.distance_to(position):.0f} m from the home recorded now.")

    answer = ask(f"Save this as home (radius {home.radius_m:g} m)? [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        say("Nothing was saved.")
        return 1
    save_home(settings.home_path, home)
    say(f"Saved home to {settings.home_path} (mode 0600).")
    say("Restart the server to use it: systemctl --user restart subaru-mcp")
    return 0


async def _run(settings: Settings) -> int:
    car = Car(MySubaruSession(settings), settings)
    try:
        return await run_set_home(settings, car)
    finally:
        await car.close()


def main() -> None:
    if not sys.stdin.isatty():
        print("subaru-mcp-set-home is interactive. Run it in a terminal.", file=sys.stderr)
        raise SystemExit(2)
    install_log_scrubbing()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    logging.getLogger("subarulink").setLevel(logging.WARNING)
    try:
        code = asyncio.run(_run(Settings.from_env()))
    except KeyboardInterrupt, EOFError:
        print("\nCancelled.")
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
