"""The LAN door path: signed HTTP to the opener, and the Meross message format.

The message format is copied from ``meross-iot`` (``MerossManager._build_mqtt_message``,
``utilities.mqtt.verify_message_signature`` and ``EncryptionSuiteMixin``) and
checked against it in ``tests/test_garage_contract.py``. Nothing is guessed:
CLAUDE.md forbids sending an unverified request format to real hardware.

The one distinction that matters is whether a request could have reached the
opener. ``NotSent`` means it provably did not: the connection was never
established, so the request was never written. Anything that fails after that
is ``MaybeSent``. A command that fails that way may already be moving the door,
and the caller must not send it again by any path.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Literal

import aiohttp
from Cryptodome.Cipher import AES

from subaru_mcp.garage import protocol
from subaru_mcp.garage.protocol import MaybeSent, NotSent, Rejected
from subaru_mcp.garage.settings import DeviceRecord

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 8.0
_IV = b"0000000000000000"


# --- the message format -----------------------------------------------------------------


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest().lower()  # noqa: S324 (Meross protocol)


def sign(message_id: str, key: str, timestamp: int) -> str:
    return _md5(f"{message_id}{key}{timestamp}")


def build_message(
    method: Literal["GET", "SET"],
    namespace: str,
    payload: dict,
    *,
    device_uuid: str,
    key: str,
    reply_topic: str,
    clock: Callable[[], float] = time.time,
) -> tuple[bytes, str]:
    """Serialize a request the way ``meross-iot`` does. Returns (bytes, message ID)."""
    message_id = _md5(secrets.token_hex(8).upper())
    timestamp = int(round(clock()))
    data = {
        "header": {
            "from": reply_topic,
            "messageId": message_id,
            "method": method,
            "namespace": namespace,
            "payloadVersion": 1,
            "sign": sign(message_id, key, timestamp),
            "timestamp": timestamp,
            "triggerSrc": "Android",
            "uuid": device_uuid,
        },
        "payload": payload,
    }
    return json.dumps(data, separators=(",", ":")).encode("utf-8"), message_id


def reply_topic(user_id: str, app_id: str) -> str:
    return f"/app/{user_id}-{app_id}/subscribe"


class BadReply(Exception):
    """A reply that is not provably from the opener, for the message that was sent."""


def check_reply(message: dict, *, key: str, device_uuid: str, message_id: str) -> dict:
    """Verify a reply's signature, sender and message ID. Returns the whole message."""
    header = message.get("header")
    if not isinstance(header, dict):
        raise BadReply("no header")
    try:
        signed = sign(str(header["messageId"]), key, int(header["timestamp"]))
    except KeyError, TypeError, ValueError:
        raise BadReply("incomplete header") from None
    if not secrets.compare_digest(signed, str(header.get("sign", ""))):
        raise BadReply("bad signature")
    if header.get("messageId") != message_id:
        raise BadReply("reply to another message")
    sender = str(header.get("from", "")).split("/")
    if len(sender) < 3 or sender[1] != "appliance" or sender[2] != device_uuid:
        raise BadReply("reply from another device")
    return message


# --- encryption (newer firmware) ------------------------------------------------------


def encryption_key(device_uuid: str, key: str, mac: str) -> bytes:
    """``EncryptionSuiteMixin.set_encryption_key``."""
    return _md5(device_uuid[3:22] + key[1:9] + mac + key[10:28]).encode("utf-8")


def encrypt(data: bytes, cipher_key: bytes) -> str:
    padded = data + bytes(16 - len(data) % 16)
    return base64.b64encode(AES.new(cipher_key, AES.MODE_CBC, _IV).encrypt(padded)).decode()


def decrypt(data: bytes, cipher_key: bytes) -> bytes:
    plain = AES.new(cipher_key, AES.MODE_CBC, _IV).decrypt(base64.b64decode(data))
    return plain.rstrip(b"\0")


# --- the client -----------------------------------------------------------------------


class LocalClient:
    def __init__(self, app_id: str, session_factory=aiohttp.ClientSession) -> None:
        self._app_id = app_id
        self._session_factory = session_factory

    async def read(self, device: DeviceRecord) -> dict:
        """``GET Appliance.System.All``. Any failure raises a ``protocol.SendError``."""
        return await self._request(device, "GET", protocol.SYSTEM_ALL, {})

    async def set_door(self, device: DeviceRecord, target_open: bool) -> None:
        """``SET Appliance.GarageDoor.State``. Returns once the opener acknowledges."""
        payload = protocol.door_payload(device.uuid, device.channel, target_open)
        await self._request(device, "SET", protocol.GARAGE_DOOR_STATE, payload)

    async def _request(self, device: DeviceRecord, method: str, namespace: str, payload: dict):
        if not device.lan_ip:
            raise NotSent("no LAN address known")
        if device.encrypted and not device.mac:
            raise NotSent("encryption needs the MAC address, which is not known")
        body, message_id = build_message(
            method,
            namespace,
            payload,
            device_uuid=device.uuid,
            key=device.key,
            reply_topic=reply_topic(device.user_id, self._app_id),
        )
        cipher_key = None
        if device.encrypted:
            cipher_key = encryption_key(device.uuid, device.key, device.mac or "")
            body = encrypt(body, cipher_key).encode()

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
                    raise NotSent("could not connect") from None
                except aiohttp.ClientError, TimeoutError:
                    raise MaybeSent("no reply after sending") from None
                async with response:
                    try:
                        raw = await response.read()
                    except aiohttp.ClientError, TimeoutError:
                        raise MaybeSent("reply cut off") from None
                    if response.status != 200:
                        raise MaybeSent(f"HTTP {response.status}")
        except protocol.SendError:
            raise
        except Exception as exc:  # anything unexpected after the request may have gone out
            _LOGGER.warning("Garage local request: unexpected %s", type(exc).__name__)
            raise MaybeSent("unexpected failure") from None

        try:
            if cipher_key is not None:
                raw = decrypt(raw, cipher_key)
            message = check_reply(
                json.loads(raw.decode("utf-8")),
                key=device.key,
                device_uuid=device.uuid,
                message_id=message_id,
            )
        except BadReply as exc:
            raise MaybeSent(f"unverifiable reply ({exc})") from None
        except ValueError, UnicodeDecodeError:
            raise MaybeSent("unreadable reply") from None

        reply_method = message["header"].get("method")
        if reply_method == "ERROR":
            raise Rejected("the opener answered with an error")
        if reply_method != f"{method}ACK":
            raise MaybeSent("unexpected reply type")
        result = message.get("payload")
        return result if isinstance(result, dict) else {}


@dataclass(frozen=True)
class LanPath:
    """The LAN door path to one opener."""

    client: LocalClient
    record: DeviceRecord
    name: ClassVar[Literal["local"]] = "local"

    async def read(self) -> dict:
        return await self.client.read(self.record)

    async def set_door(self, target_open: bool) -> None:
        await self.client.set_door(self.record, target_open)
