"""Signed HTTP to the opener on the LAN.

The one distinction that matters is whether a request could have reached the
opener. ``NotReached`` means it provably did not: the connection was never
established, so the request was never written. Anything that fails after that
is ``MaybeReached``. A command that fails that way may already be moving the
door, and the caller must not send it again by any path.
"""

from __future__ import annotations

import json
import logging

import aiohttp

from subaru_mcp.garage import protocol
from subaru_mcp.garage.settings import DeviceRecord

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 8.0


class LocalError(Exception):
    """The local path failed. The message is a fixed description, never device data."""


class NotReached(LocalError):
    """The request never left this machine."""


class MaybeReached(LocalError):
    """The request was sent; whether the opener acted is unknown."""


class Rejected(LocalError):
    """The opener answered, verifiably, with an error."""


class LocalClient:
    def __init__(self, app_id: str, session_factory=aiohttp.ClientSession) -> None:
        self._app_id = app_id
        self._session_factory = session_factory

    async def read(self, device: DeviceRecord) -> dict:
        """``GET Appliance.System.All``. Any failure raises a ``LocalError``."""
        return await self._request(device, "GET", protocol.SYSTEM_ALL, {})

    async def set_door(self, device: DeviceRecord, target_open: bool) -> None:
        """``SET Appliance.GarageDoor.State``. Returns once the opener acknowledges."""
        payload = protocol.door_payload(device.uuid, device.channel, target_open)
        await self._request(device, "SET", protocol.GARAGE_DOOR_STATE, payload)

    async def _request(self, device: DeviceRecord, method: str, namespace: str, payload: dict):
        if not device.lan_ip:
            raise NotReached("no LAN address known")
        if device.encrypted and not device.mac:
            raise NotReached("encryption needs the MAC address, which is not known")
        body, message_id = protocol.build_message(
            method,
            namespace,
            payload,
            device_uuid=device.uuid,
            key=device.key,
            reply_topic=protocol.reply_topic(device.user_id, self._app_id),
        )
        cipher_key = None
        if device.encrypted:
            cipher_key = protocol.encryption_key(device.uuid, device.key, device.mac or "")
            body = protocol.encrypt(body, cipher_key).encode()

        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=CONNECT_TIMEOUT,
            sock_connect=CONNECT_TIMEOUT,
            sock_read=READ_TIMEOUT,
        )
        # A new session per request, with no pooled connection: a reused keep-alive
        # socket could fail after the request was written and look like a connect error.
        connector = aiohttp.TCPConnector(force_close=True, limit=1)
        try:
            async with self._session_factory(timeout=timeout, connector=connector) as session:
                try:
                    response = await session.post(
                        f"http://{device.lan_ip}/config",
                        data=body,
                        headers={"Content-Type": "application/json"},
                    )
                except aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError:
                    raise NotReached("could not connect") from None
                except aiohttp.ClientError, TimeoutError:
                    raise MaybeReached("no reply after sending") from None
                async with response:
                    try:
                        raw = await response.read()
                    except aiohttp.ClientError, TimeoutError:
                        raise MaybeReached("reply cut off") from None
                    if response.status != 200:
                        raise MaybeReached(f"HTTP {response.status}")
        except LocalError:
            raise
        except Exception as exc:  # anything unexpected after the request may have gone out
            _LOGGER.warning("Garage local request: unexpected %s", type(exc).__name__)
            raise MaybeReached("unexpected failure") from None

        try:
            if cipher_key is not None:
                raw = protocol.decrypt(raw, cipher_key)
            message = protocol.check_reply(
                json.loads(raw.decode("utf-8")),
                key=device.key,
                device_uuid=device.uuid,
                message_id=message_id,
            )
        except protocol.BadReply as exc:
            raise MaybeReached(f"unverifiable reply ({exc})") from None
        except ValueError, UnicodeDecodeError:
            raise MaybeReached("unreadable reply") from None

        reply_method = message["header"].get("method")
        if reply_method == "ERROR":
            raise Rejected("the opener answered with an error")
        if reply_method != f"{method}ACK":
            raise MaybeReached("unexpected reply type")
        result = message.get("payload")
        return result if isinstance(result, dict) else {}
