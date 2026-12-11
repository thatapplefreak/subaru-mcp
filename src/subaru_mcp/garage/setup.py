"""One-time Meross setup: ``uv run subaru-mcp-garage-setup``.

Logs in to Meross, finds the one garage opener, caches what the LAN path needs
(mode 0600, in the state directory) and checks that the opener answers on the
LAN. It only reads: it never opens or closes the door.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Callable

from meross_iot.utilities.mqtt import generate_client_and_app_id

from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError
from subaru_mcp.garage import local, protocol
from subaru_mcp.garage.cloud import CloudError, CloudLink, LoginRejected
from subaru_mcp.garage.settings import (
    GarageSettings,
    load_meross_credentials,
    save_device_record,
)
from subaru_mcp.redact import install_log_scrubbing


async def run(say: Callable[[str], None] = print) -> int:
    settings = Settings.from_env()
    garage_settings = GarageSettings.from_env(settings, {**os.environ, "MEROSS_ENABLE": "true"})
    if garage_settings is None:  # cannot happen: enabled just above
        return 1
    try:
        credentials = load_meross_credentials(settings)
    except CarError as exc:
        say(f"Error: {exc.message}")
        return 1

    async def ignore(namespace: str, data: dict) -> None:
        return None

    link = CloudLink(credentials)
    say("Logging in to Meross...")
    try:
        record = await link.connect(ignore)
    except LoginRejected:
        say("Meross refused the login. Check MEROSS_EMAIL and MEROSS_PASSWORD.")
        say("Accounts with two-factor authentication are not supported.")
        return 1
    except CloudError as exc:
        say(f"Could not set up the opener: {exc}")
        return 1
    try:
        save_device_record(garage_settings.device_path, record)
        say(
            f"Found a {record.model}, hardware {record.hardware_version}, "
            f"firmware {record.firmware_version}."
        )
        say(f"LAN messages are {'encrypted' if record.encrypted else 'signed, not encrypted'}.")
        say(f"Saved the device record to {garage_settings.device_path} (mode 0600).")

        client = local.LocalClient(app_id=generate_client_and_app_id()[0])
        try:
            snapshot = protocol.parse_system_all(await client.read(record))
        except protocol.SendError as exc:
            say(f"The opener did not answer on the LAN ({exc}). The server will use the cloud.")
            try:
                snapshot = protocol.parse_system_all(await link.read())
            except protocol.SendError as cloud_exc:
                say(f"The cloud could not read the door either ({cloud_exc}).")
                return 1
            say(f"Door, read through the cloud: {snapshot.door}.")
        else:
            say(f"The opener answered on the LAN. Door: {snapshot.door}.")
    finally:
        await link.close()
    return 0


def main() -> None:
    install_log_scrubbing()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    logging.getLogger("meross_iot").setLevel(logging.CRITICAL)
    raise SystemExit(asyncio.run(run()))


if __name__ == "__main__":
    main()
