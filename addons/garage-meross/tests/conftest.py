"""Fakes for the garage add-on. No test touches Meross, MySubaru or the network."""

from __future__ import annotations

import socket

import pytest
from subaru_mcp_garage_meross.garage import Garage

from subaru_mcp import errors
from subaru_mcp.errors import CarError

PRESET = "Winter Morning"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("tests must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


class FakeOpener:
    """A door that opens after *opens_after* polls, or never (None)."""

    def __init__(self, state: bool | None = False, opens_after: int | None = 1) -> None:
        self.state = state
        self.opens_after = opens_after
        self.calls: list[str] = []
        self.error: Exception | None = None
        self._polls_since_open: int | None = None

    async def is_open(self) -> bool | None:
        self.calls.append("is_open")
        if self.error:
            raise self.error
        if self._polls_since_open is not None:
            self._polls_since_open += 1
            if self.opens_after is not None and self._polls_since_open > self.opens_after:
                self.state = True
        return self.state

    async def open(self) -> None:
        self.calls.append("open")
        if self.error:
            raise self.error
        self._polls_since_open = 0

    async def close(self) -> None:
        self.calls.append("close")
        self._polls_since_open = None
        self.state = False

    async def shutdown(self) -> None:
        self.calls.append("shutdown")


class FakeCar:
    def __init__(self) -> None:
        self.presets = [{"name": "Full Heat"}, {"name": PRESET}]
        self.closed = False

    async def climate_presets(self) -> list[dict]:
        return self.presets

    async def close(self) -> None:
        self.closed = True


class FakeControls:
    unlock_enabled = False

    def __init__(self) -> None:
        self.starts: list[str] = []
        self.next_allowed = "now"
        self.error: CarError | None = None

    def budget(self) -> dict:
        return {"daily_cap": 20, "next_command_allowed_at": self.next_allowed}

    async def remote_start(self, preset_name: str) -> dict:
        self.starts.append(preset_name)
        if self.error:
            raise self.error
        return {"command": "remote_start", "confirmed": True, "preset": preset_name}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def opener() -> FakeOpener:
    return FakeOpener()


@pytest.fixture
def car() -> FakeCar:
    return FakeCar()


@pytest.fixture
def controls() -> FakeControls:
    return FakeControls()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def garage(opener, clock) -> Garage:
    async def no_sleep(_seconds: float) -> None:
        clock.now += _seconds

    return Garage(opener, sleep=no_sleep, clock=clock, timeout=45, poll_every=3)


UNCONFIRMED = CarError(errors.UNCONFIRMED, "The car did not confirm `remote_start`.")
