"""Fakes for the garage safety warning: the car and door reads it makes.

All positions are made up.
"""

from subaru_mcp.garage_safety import Home

HOME = Home(latitude=40.0, longitude=-75.0, radius_m=50)
AT_HOME = (40.0001, -75.0001)  # about 14 m away
AWAY = (40.01, -75.0)  # about 1.1 km away


def snapshot(position=AT_HOME, ignition="IGNITION_OFF", valid=True) -> dict:
    latitude, longitude = position if position else (None, None)
    return {
        "ignition": ignition,
        "location": {"latitude": latitude, "longitude": longitude, "valid": valid},
    }


class FakeCar:
    def __init__(self, status: dict | Exception | None = None) -> None:
        self.status_reply = snapshot() if status is None else status
        self.activity_reply: dict | Exception = {"by_service": {"Remote Engine Start": []}}

    async def status(self) -> dict:
        if isinstance(self.status_reply, Exception):
            raise self.status_reply
        return self.status_reply

    async def read(self, spec) -> dict:
        if isinstance(self.activity_reply, Exception):
            raise self.activity_reply
        return self.activity_reply


class FakeDoor:
    def __init__(self, door: str = "closed") -> None:
        self.door = door

    async def status(self) -> dict:
        if isinstance(self.door, Exception):
            raise self.door
        return {"door": self.door, "online": True}
