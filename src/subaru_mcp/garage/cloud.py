"""Meross cloud: login, finding the opener, MQTT requests and push events.

Built on ``meross-iot``, with three of its defaults overridden:

* Login goes through ``MerossHttpClient.async_login(creds_env_var_name=None)``.
  The library's usual entry point copies the token and signing key into
  ``os.environ``, where every child process (such as ``op``) would inherit them.
* Requests always use ``TransportMode.MQTT_ONLY``. Its ``LAN_HTTP_FIRST`` mode
  resends over MQTT after any local error, which could send a door command twice.
  The local path lives in ``local.py`` instead.
* Before a request, the MQTT connection is established separately, with a time
  limit. A failure there means nothing was published; a failure after it means
  the request may have reached the opener.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import ClassVar, Literal

from meross_iot.controller.device import BaseDevice
from meross_iot.controller.mixins.garage import GarageOpenerMixin
from meross_iot.http_api import MerossHttpClient
from meross_iot.manager import MerossManager, TransportMode
from meross_iot.model.enums import Namespace, OnlineStatus
from meross_iot.model.exception import CommandError, CommandTimeoutError
from meross_iot.model.http.exception import (
    BadLoginException,
    TokenExpiredException,
    TooManyTokensException,
    UnauthorizedException,
)

from subaru_mcp.garage import protocol
from subaru_mcp.garage.protocol import MaybeSent, NotSent, Offline, Rejected
from subaru_mcp.garage.settings import DeviceRecord, MerossCredentials
from subaru_mcp.redact import register_secret

_LOGGER = logging.getLogger(__name__)

# The library follows Meross's redirect if the account lives in another region.
API_BASE_URL = "https://iotx-us.meross.com"
CONNECT_TIMEOUT = 20.0
REQUEST_TIMEOUT = 10.0
LOGIN_TIMEOUT = 30.0

# (namespace, data) for every push the opener sends, plus SYSTEM_ALL after updates.
PushHandler = Callable[[str, dict], Awaitable[None]]


class CloudError(Exception):
    """Connecting to Meross failed. The message is a fixed description, never API text."""


class LoginRejected(CloudError):
    """Meross refused the login. Retrying could lock the account."""


class CloudLink:
    """The cloud door path, once connected. Also where pushes and the opener's record come from."""

    name: ClassVar[Literal["cloud"]] = "cloud"

    def __init__(self, credentials: MerossCredentials) -> None:
        self._credentials = credentials
        self._http: MerossHttpClient | None = None
        self._manager: MerossManager | None = None
        self._device: BaseDevice | None = None
        self._channel: int | None = None

    @property
    def connected(self) -> bool:
        return self._device is not None

    async def connect(self, on_push: PushHandler) -> DeviceRecord:
        """Log in, find the one opener, subscribe to its pushes and read it once.

        Returns a fresh device record for the local path and the cache.
        """
        try:
            async with asyncio.timeout(LOGIN_TIMEOUT):
                creds = await MerossHttpClient.async_login(
                    api_base_url=API_BASE_URL,
                    email=self._credentials.email,
                    password=self._credentials.password,
                    creds_env_var_name=None,
                )
        except (BadLoginException, TooManyTokensException, UnauthorizedException) as exc:
            # MissingMFA and WrongMFA are BadLoginException subclasses.
            raise LoginRejected(type(exc).__name__) from None
        except Exception as exc:
            raise CloudError(f"login failed ({type(exc).__name__})") from None
        for value in (creds.token, creds.key, str(creds.user_id)):
            register_secret(value)

        self._http = MerossHttpClient(cloud_credentials=creds)
        self._manager = MerossManager(http_client=self._http, auto_discovery_on_connection=True)
        self._manager.default_transport_mode = TransportMode.MQTT_ONLY
        try:
            async with asyncio.timeout(LOGIN_TIMEOUT + CONNECT_TIMEOUT):
                await self._manager.async_device_discovery()
        except TokenExpiredException, UnauthorizedException:
            raise LoginRejected("token refused") from None
        except Exception as exc:
            raise CloudError(f"device discovery failed ({type(exc).__name__})") from None

        openers = [d for d in self._manager.find_devices() if isinstance(d, GarageOpenerMixin)]
        if len(openers) != 1:
            raise CloudError(f"expected one garage opener on the account, found {len(openers)}")
        device = openers[0]
        register_secret(device.uuid)
        register_secret(device.mqtt_host)

        async def forward(namespace: Namespace, data: dict, device_internal_id: str) -> None:
            await on_push(namespace.value, data)

        device.register_push_notification_handler_coroutine(forward)
        self._device = device

        try:
            payload = await self.read()
        except protocol.SendError as exc:
            raise CloudError(f"could not read the opener ({exc})") from None
        # Updates the library's view of the device and hands the reading to on_push.
        await device.async_handle_update(namespace=Namespace.SYSTEM_ALL, data=payload)
        snapshot = protocol.parse_system_all(payload)
        if snapshot.channel is None:
            raise CloudError("the opener does not report exactly one door")
        self._channel = snapshot.channel
        return DeviceRecord(
            uuid=device.uuid,
            key=creds.key,
            user_id=str(creds.user_id),
            mac=snapshot.mac,
            lan_ip=snapshot.lan_ip,
            encrypted=bool(device.support_encryption()),
            channel=snapshot.channel,
            mqtt_host=device.mqtt_host,
            mqtt_port=device.mqtt_port,
            model=str(device.type),
            hardware_version=str(device.hardware_version),
            firmware_version=str(device.firmware_version),
        )

    async def read(self) -> dict:
        """``GET Appliance.System.All`` over MQTT. Failures raise ``protocol.SendError``."""
        return await self._request("GET", Namespace.SYSTEM_ALL, {})

    async def set_door(self, target_open: bool) -> None:
        if self._device is None or self._channel is None:
            raise NotSent("not connected to Meross")
        payload = protocol.door_payload(self._device.uuid, self._channel, target_open)
        await self._request("SET", Namespace.GARAGE_DOOR_STATE, payload)

    async def _request(self, method: str, namespace: Namespace, payload: dict) -> dict:
        device, manager = self._device, self._manager
        if device is None or manager is None:
            raise NotSent("not connected to Meross")
        if device.online_status != OnlineStatus.ONLINE:
            raise Offline("Meross reports the opener offline")
        try:
            # Private, pinned in pyproject.toml and covered by the contract tests: the
            # only way to learn that the broker is reachable before publishing.
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await manager._async_get_create_mqtt_client(device.mqtt_host, device.mqtt_port)
        except Exception as exc:
            raise NotSent(f"MQTT connection failed ({type(exc).__name__})") from None
        try:
            result = await manager.async_execute_cmd(
                mqtt_hostname=device.mqtt_host,
                mqtt_port=device.mqtt_port,
                destination_device_uuid=device.uuid,
                method=method,
                namespace=namespace,
                payload=payload,
                timeout=REQUEST_TIMEOUT,
                override_transport_mode=TransportMode.MQTT_ONLY,
            )
        except CommandError:
            raise Rejected("the opener answered with an error") from None
        except CommandTimeoutError:
            raise MaybeSent("no acknowledgement") from None
        except Exception as exc:
            # meross-iot raises a bare Exception with this text before publishing.
            if str(exc) == "MQTT client not connected.":
                raise NotSent("MQTT disconnected") from None
            raise MaybeSent(f"unexpected {type(exc).__name__}") from None
        return result if isinstance(result, dict) else {}

    async def close(self) -> None:
        if self._manager is not None:
            self._manager.close()
        if self._http is not None:
            try:
                async with asyncio.timeout(10):
                    await self._http.async_logout()  # invalidate the token
            except Exception as exc:
                _LOGGER.info("Meross logout failed (%s)", type(exc).__name__)
        self._device = None
        self._manager = None
        self._http = None
