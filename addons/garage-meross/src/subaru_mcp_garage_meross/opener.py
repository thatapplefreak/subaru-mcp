"""The Meross garage door opener, through Meross's cloud (``meross-iot``, unofficial).

Only this module imports ``meross_iot``. The rest of the add-on talks to the
small ``Opener`` protocol, so the logic can be tested without it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from subaru_mcp import errors
from subaru_mcp.errors import CarError

_LOGGER = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://iotx-us.meross.com"
CALL_TIMEOUT = 20  # seconds for any single Meross cloud call


class Opener(Protocol):
    async def is_open(self) -> bool | None:
        """True open, False closed, None unknown. Asks the device for fresh state."""

    async def open(self) -> None: ...

    async def close(self) -> None: ...

    async def shutdown(self) -> None: ...


class MerossOpener:
    """Connects lazily on first use and keeps one connection for the server's life."""

    def __init__(
        self, email: str, password: str, api_base: str = DEFAULT_API_BASE, name: str | None = None
    ) -> None:
        self._email = email
        self._password = password
        self._api_base = api_base
        self._name = name
        self._client = None
        self._manager = None
        self._device = None
        self._lock = asyncio.Lock()
        # meross-iot's DEBUG output includes cloud credentials and tokens.
        logging.getLogger("meross_iot").setLevel(logging.WARNING)

    async def _connect(self):
        from meross_iot.controller.mixins.garage import GarageOpenerMixin
        from meross_iot.http_api import MerossHttpClient
        from meross_iot.manager import MerossManager

        client = await MerossHttpClient.async_from_user_password(
            api_base_url=self._api_base, email=self._email, password=self._password
        )
        manager = MerossManager(http_client=client)
        await manager.async_init()
        await manager.async_device_discovery()
        found = manager.find_devices(device_class=GarageOpenerMixin)
        if self._name is not None:
            found = [device for device in found if device.name == self._name]
        if len(found) != 1:
            manager.close()
            await client.async_logout()
            if not found:
                raise CarError(
                    errors.UNSUPPORTED,
                    "No Meross garage door opener found on the Meross account. Add it in "
                    "the Meross app (not only Apple Home).",
                )
            raise CarError(
                errors.INVALID_ARGUMENT,
                "More than one Meross garage opener is on the account. Set "
                "MEROSS_GARAGE_NAME to the one to use.",
            )
        self._client, self._manager, self._device = client, manager, found[0]
        return found[0]

    async def _device_fresh(self):
        async with self._lock:
            async with asyncio.timeout(CALL_TIMEOUT):
                device = self._device or await self._connect()
                await device.async_update()
                return device

    async def is_open(self) -> bool | None:
        device = await self._device_fresh()
        return device.get_is_open()

    async def open(self) -> None:
        device = await self._device_fresh()
        async with asyncio.timeout(CALL_TIMEOUT):
            await device.async_open()

    async def close(self) -> None:
        device = await self._device_fresh()
        async with asyncio.timeout(CALL_TIMEOUT):
            await device.async_close()

    async def shutdown(self) -> None:
        if self._manager is not None:
            self._manager.close()
        if self._client is not None:
            await self._client.async_logout()
        self._client = self._manager = self._device = None
