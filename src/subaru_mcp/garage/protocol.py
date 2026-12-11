"""The Meross message format, for talking to the opener over the LAN.

Every rule here is copied from ``meross-iot`` (``MerossManager._build_mqtt_message``,
``utilities.mqtt.verify_message_signature`` and ``EncryptionSuiteMixin``) and
checked against it in ``tests/test_garage_contract.py``. Nothing is guessed:
CLAUDE.md forbids sending an unverified request format to real hardware.

Only two requests exist: read everything (``GET Appliance.System.All``) and set
the door (``SET Appliance.GarageDoor.State``), exactly as ``meross-iot`` sends them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from Cryptodome.Cipher import AES

SYSTEM_ALL = "Appliance.System.All"
GARAGE_DOOR_STATE = "Appliance.GarageDoor.State"
SYSTEM_ONLINE = "Appliance.System.Online"

DoorState = Literal["open", "closed", "unknown"]
_IV = b"0000000000000000"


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


def door_payload(device_uuid: str, channel: int, target_open: bool) -> dict:
    """``GarageOpenerMixin._async_operate``'s payload."""
    return {"state": {"channel": channel, "open": 1 if target_open else 0, "uuid": device_uuid}}


def reply_topic(user_id: str, app_id: str) -> str:
    return f"/app/{user_id}-{app_id}/subscribe"


# --- what happened to a request -------------------------------------------------------
# Both paths, LAN and cloud, raise these. Messages are fixed text, never device data.


class SendError(Exception):
    """A request to the opener failed."""


class NotSent(SendError):
    """The request provably never left this machine. Safe to try another path."""


class Offline(NotSent):
    """Meross reports the opener as not connected, so nothing was sent."""


class MaybeSent(SendError):
    """The request may have reached the opener; whether it acted is unknown."""


class Rejected(SendError):
    """The opener answered, and the answer was an error."""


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


# --- reading System.All -----------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """The parts of ``Appliance.System.All`` this module uses."""

    door: DoorState
    channel: int | None
    last_changed: datetime | None
    lan_ip: str | None
    mac: str | None
    online: bool | None  # None when the payload does not say


def parse_system_all(payload: dict) -> Snapshot:
    """Door state and identity from a ``System.All`` payload.

    The door is ``unknown`` unless the digest lists exactly one door: this module
    controls one door and never guesses which channel is meant.
    """
    everything = payload.get("all") if isinstance(payload, dict) else None
    everything = everything if isinstance(everything, dict) else {}
    system = everything.get("system") or {}
    digest = everything.get("digest") or {}
    doors = digest.get("garageDoor") if isinstance(digest, dict) else None

    door: DoorState = "unknown"
    channel = None
    last_changed = None
    if isinstance(doors, list) and len(doors) == 1 and isinstance(doors[0], dict):
        entry = doors[0]
        door = _door_state(entry)
        if isinstance(entry.get("channel"), int):
            channel = entry["channel"]
        changed = entry.get("lmTime")
        if isinstance(changed, int) and changed > 0:
            last_changed = datetime.fromtimestamp(changed).astimezone()

    firmware = system.get("firmware") or {}
    hardware = system.get("hardware") or {}
    online_status = (system.get("online") or {}).get("status")
    return Snapshot(
        door=door,
        channel=channel,
        last_changed=last_changed,
        lan_ip=firmware.get("innerIp") or None,
        mac=hardware.get("macAddress") or None,
        online=None if online_status is None else online_status == 1,
    )


def parse_door_push(data: dict, channel: int) -> DoorState:
    """Door state for *channel* from an ``Appliance.GarageDoor.State`` push."""
    entries = data.get("state") if isinstance(data, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("channel") == channel:
            return _door_state(entry)
    return "unknown"


def _door_state(entry: dict) -> DoorState:
    """Meross reports ``open`` as 1 or 0. Anything else is not a reading."""
    match entry.get("open"):
        case 1:
            return "open"
        case 0:
            return "closed"
        case _:
            return "unknown"
