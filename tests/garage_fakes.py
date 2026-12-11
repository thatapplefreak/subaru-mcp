"""Made-up Meross data and fakes shared by the garage tests. Nothing here is real.

A small simulated garage (``World``) backs both door-path fakes, so a command that
reaches the opener moves the simulated door and the sensor then reports it.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from subaru_mcp.garage import local
from subaru_mcp.garage.protocol import NotSent, Offline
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
            "sign": local.sign(reply_id, key, timestamp),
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


class World:
    """One simulated garage door and the two ways of reaching its opener."""

    def __init__(self, door: str = "closed") -> None:
        self.door = door
        self.online = True
        self.ip = record().lan_ip
        self.local_read_error: Exception | None = None
        self.local_set_error: Exception | None = None
        self.cloud_read_error: Exception | None = None
        self.cloud_set_error: Exception | None = None
        self.door_moves = True  # False: the opener acts but the door never arrives
        self.frozen = False  # True: any command fails the test (setup must not move the door)
        self.move_on_ambiguous = False  # a lost acknowledgement after the door did move
        self.sends: list[tuple[str, bool]] = []

    def move(self, target_open: bool) -> None:
        if self.frozen:
            pytest.fail("nothing here may move the door")
        if self.door_moves:
            self.door = "open" if target_open else "closed"


class FakeLocal:
    def __init__(self, world: World) -> None:
        self.world = world

    async def read(self, device):
        if self.world.local_read_error:
            raise self.world.local_read_error
        return system_all(self.world.door)

    async def set_door(self, device, target_open):
        error = self.world.local_set_error
        if isinstance(error, NotSent):
            raise error
        self.world.sends.append(("local", target_open))
        if error is None or self.world.move_on_ambiguous:
            self.world.move(target_open)
        if error:
            raise error


class FakeCloud:
    name = "cloud"

    def __init__(self, world: World) -> None:
        self.world = world
        self.connected = False
        self.closed = False
        self.on_push = None
        self.connect_error: Exception | None = None

    @property
    def online(self):
        return self.world.online

    async def connect(self, on_push):
        if self.connect_error:
            raise self.connect_error
        self.connected = True
        self.on_push = on_push
        await on_push("Appliance.System.All", system_all(self.world.door))
        return record(lan_ip=self.world.ip)

    async def read(self):
        if not self.world.online:
            raise Offline("offline")
        if self.world.cloud_read_error:
            raise self.world.cloud_read_error
        return system_all(self.world.door, ip=self.world.ip)

    async def set_door(self, target_open):
        error = self.world.cloud_set_error
        if isinstance(error, (NotSent, Offline)):
            raise error
        self.world.sends.append(("cloud", target_open))
        if error is None or self.world.move_on_ambiguous:
            self.world.move(target_open)
        if error:
            raise error

    async def close(self):
        self.closed = True
        self.connected = False
