"""What both door paths, LAN and cloud, share: the requests, what can happen to
one, and how to read the opener's replies.

Only two requests exist: read everything (``GET Appliance.System.All``) and set
the door (``SET Appliance.GarageDoor.State``), exactly as ``meross-iot`` sends them.
The LAN's own message format lives with the LAN path in ``local.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

SYSTEM_ALL = "Appliance.System.All"
GARAGE_DOOR_STATE = "Appliance.GarageDoor.State"
SYSTEM_ONLINE = "Appliance.System.Online"

DoorState = Literal["open", "closed", "unknown"]


def door_payload(device_uuid: str, channel: int, target_open: bool) -> dict:
    """``GarageOpenerMixin._async_operate``'s payload."""
    return {"state": {"channel": channel, "open": 1 if target_open else 0, "uuid": device_uuid}}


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


class DoorPath(Protocol):
    """One way of reaching the opener. Both raise the ``SendError``s above."""

    name: Literal["local", "cloud"]

    async def read(self) -> dict:
        """``GET Appliance.System.All``'s payload."""
        ...

    async def set_door(self, target_open: bool) -> None:
        """``SET Appliance.GarageDoor.State``. Returns once the opener acknowledges."""
        ...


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
