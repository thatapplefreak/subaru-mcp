"""Made-up Meross data and fakes shared by the garage tests. Nothing here is real."""

from __future__ import annotations

import asyncio
import json

from subaru_mcp.garage import protocol
from subaru_mcp.garage.settings import DeviceRecord

FAKE_UUID = "1912200000000000000048e1e9000001"
FAKE_KEY = "0123456789abcdef0123456789abcdef"
FAKE_USER_ID = "1000001"
FAKE_MAC = "48:e1:e9:00:00:01"
FAKE_IP = "10.20.30.40"
FAKE_EMAIL = "garage-owner@example.com"
FAKE_MEROSS_PASSWORD = "not-the-real-meross-password"
# Values that must never appear in a tool result, log line or activity entry.
SENSITIVE = (FAKE_UUID, FAKE_KEY, FAKE_MAC, FAKE_IP, FAKE_EMAIL, FAKE_MEROSS_PASSWORD)


def record(**changes) -> DeviceRecord:
    values = dict(
        uuid=FAKE_UUID,
        key=FAKE_KEY,
        user_id=FAKE_USER_ID,
        mac=FAKE_MAC,
        lan_ip=FAKE_IP,
        encrypted=False,
        channel=0,
        mqtt_host="mqtt-us.example.com",
        mqtt_port=443,
        model="msg100",
        hardware_version="4.0.0",
        firmware_version="4.2.8",
    )
    values.update(changes)
    return DeviceRecord(**values)


def system_all(door: str = "closed", *, ip: str = FAKE_IP, online: int = 1, **door_extra) -> dict:
    return {
        "all": {
            "system": {
                "hardware": {"macAddress": FAKE_MAC, "uuid": FAKE_UUID},
                "firmware": {"innerIp": ip},
                "online": {"status": online},
            },
            "digest": {
                "garageDoor": [{"channel": 0, "open": 1 if door == "open" else 0, **door_extra}]
            },
        }
    }


def reply_bytes(
    request: bytes,
    *,
    method_suffix: str = "ACK",
    payload: dict | None = None,
    key: str = FAKE_KEY,
    uuid: str = FAKE_UUID,
    message_id: str | None = None,
    timestamp: int = 1_800_000_000,
) -> bytes:
    """What the opener would answer to *request*, signed with *key*."""
    header = json.loads(request)["header"]
    reply_id = message_id or header["messageId"]
    reply = {
        "header": {
            "messageId": reply_id,
            "namespace": header["namespace"],
            "method": "ERROR" if method_suffix == "ERROR" else header["method"] + method_suffix,
            "payloadVersion": 1,
            "from": f"/appliance/{uuid}/publish",
            "timestamp": timestamp,
            "sign": protocol.sign(reply_id, key, timestamp),
        },
        "payload": payload if payload is not None else {},
    }
    return json.dumps(reply).encode()


class Clock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)
