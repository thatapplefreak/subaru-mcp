"""Interactive MySubaru login and one-time 2FA device registration.

Run by hand in a terminal: ``uv run subaru-mcp-login``. It registers this
machine's device ID with MySubaru so the MCP server can log in unattended.

It only logs in. It does not fetch status, does not validate the PIN (Subaru's
PIN check sends a locate command, which wakes the car) and sends no command.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable
from typing import Any

import aiohttp
import subarulink

from subaru_mcp.config import Settings
from subaru_mcp.credentials import (
    Credentials,
    create_device_id,
    load_credentials,
    load_device_id,
)
from subaru_mcp.errors import CarError, translate
from subaru_mcp.redact import install_log_scrubbing

CONNECT_TIMEOUT = 90
# submit_auth_code() loops until Subaru reports the device as registered.
VERIFY_TIMEOUT = 90
MAX_CODE_ATTEMPTS = 3


def _choose_contact_method(
    methods: dict[str, str], ask: Callable[[str], str], say: Callable[[str], None]
) -> str:
    keys = list(methods)
    if len(keys) == 1:
        return keys[0]
    say("Where should MySubaru send the verification code?")
    for number, key in enumerate(keys, start=1):
        say(f"  {number}. {methods[key]}")
    while True:
        answer = ask(f"Choose 1-{len(keys)}: ").strip()
        if answer.isdecimal() and 1 <= int(answer) <= len(keys):
            return keys[int(answer) - 1]


def _describe(ctrl: Any, say: Callable[[str], None]) -> None:
    """Print what the account supports. Uses only data from the login response."""
    vins = ctrl.get_vehicles()
    say(f"Vehicles on the account: {len(vins)}")
    if len(vins) != 1:
        say("  Warning: subaru-mcp expects exactly one vehicle.")
    for vin in vins:  # the VIN is used for lookups only and never printed
        say(f"  {ctrl.get_model_year(vin)} {ctrl.get_model_name(vin)}")
        say(f"    Telematics generation:       {ctrl.get_api_gen(vin)}")
        say(f"    Subscription active:         {_yes(ctrl.get_subscription_status(vin))}")
        say(f"    Remote services (Companion+): {_yes(ctrl.get_remote_status(vin))}")
        say(f"    Remote engine start:         {_yes(ctrl.get_res_status(vin))}")
        say(f"    Tire pressure reporting:     {_yes(ctrl.has_tpms(vin))}")


def _yes(value: bool) -> str:
    return "yes" if value else "no"


async def run_login(
    settings: Settings,
    *,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    credentials_loader: Callable[[Settings], Credentials] = load_credentials,
    controller_factory: Callable[..., Any] = subarulink.Controller,
    session_factory: Callable[[], Any] = aiohttp.ClientSession,
) -> int:
    """Run the login flow. Returns a process exit code."""
    session = None
    try:
        credentials = credentials_loader(settings)
        device_id = load_device_id(settings)
        if device_id is None:
            device_id = create_device_id(settings)
            say(f"Created a new device ID in {settings.device_id_path} (mode 0600).")

        session = session_factory()
        ctrl = controller_factory(
            session,
            credentials.username,
            credentials.password,
            device_id,
            credentials.pin or "",
            settings.device_name,
            country=settings.country,
        )
        say("Logging in to MySubaru...")
        async with asyncio.timeout(CONNECT_TIMEOUT):
            found = await ctrl.connect()

        if ctrl.device_registered:
            say("This device is already registered. No 2FA needed.")
        else:
            methods = ctrl.contact_methods or {}
            if not methods:
                say("MySubaru offered no way to send a verification code.")
                return 1
            method = _choose_contact_method(methods, ask, say)
            if not await ctrl.request_auth_code(method):
                say("MySubaru did not accept the request for a verification code.")
                return 1
            say(f"Verification code sent to {methods[method]}.")
            for attempt in range(1, MAX_CODE_ATTEMPTS + 1):
                code = ask("Enter the 6-digit code: ").strip()
                async with asyncio.timeout(VERIFY_TIMEOUT):
                    verified = await ctrl.submit_auth_code(code)
                if verified:
                    break
                say(f"Code not accepted ({attempt}/{MAX_CODE_ATTEMPTS}).")
            else:
                say("Too many failed attempts. Run the script again for a new code.")
                return 1
            say(f"Device registered with MySubaru as '{settings.device_name}'.")

        if not found:
            say("Login worked, but the account has no vehicles.")
            return 1
        _describe(ctrl, say)
        if credentials.pin is None:
            say("Note: SUBARU_PIN is not set. Cached reads work; waking the car will not.")
        say("Done. The MCP server can now log in without 2FA.")
        return 0
    except KeyboardInterrupt, EOFError:
        say("\nCancelled.")
        return 130
    except Exception as exc:
        # Print the fixed message only; subarulink's text can hold raw responses.
        say(str(translate(exc)) if not isinstance(exc, CarError) else str(exc))
        return 1
    finally:
        if session is not None:
            await session.close()


def main() -> None:
    if not sys.stdin.isatty():
        print("subaru-mcp-login is interactive. Run it in a terminal.", file=sys.stderr)
        raise SystemExit(2)
    install_log_scrubbing()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    logging.getLogger("subarulink").setLevel(logging.WARNING)
    try:
        code = asyncio.run(run_login(Settings.from_env()))
    except KeyboardInterrupt:
        print("\nCancelled.")
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
