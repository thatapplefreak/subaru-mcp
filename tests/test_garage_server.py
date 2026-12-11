"""The garage tools as MCP clients see them, with the garage service stubbed."""

import pytest
from fastmcp import Client

from subaru_mcp import errors, server
from subaru_mcp.errors import CarError
from subaru_mcp.server import build_server

GARAGE_READS = {"garage_status", "garage_activity"}
GARAGE_CONTROLS = {"garage_open", "garage_close"}


class StubGarage:
    def __init__(self, controls_enabled: bool) -> None:
        self.controls_enabled = controls_enabled
        self.calls = []

    async def start(self):
        self.calls.append("start")

    async def shutdown(self):
        self.calls.append("shutdown")

    async def status(self):
        self.calls.append("status")
        return {"door": "closed", "online": True, "checked_at": "x", "source": "local"}

    def activity(self, limit):
        self.calls.append(("activity", limit))
        return {"entries": [], "monitoring_now": True}

    async def open(self):
        self.calls.append("open")
        raise CarError(errors.UNCONFIRMED, "The door sensor did not report open.")

    async def close(self):
        self.calls.append("close")
        return {"command": "garage_close", "confirmed": True}


async def tool_names(car, garage=None) -> set[str]:
    async with Client(build_server(car, garage=garage)) as client:
        return {tool.name for tool in await client.list_tools()}


async def test_no_garage_tools_by_default(car):
    assert not (await tool_names(car)) & (GARAGE_READS | GARAGE_CONTROLS)


async def test_read_only_garage(car):
    names = await tool_names(car, StubGarage(controls_enabled=False))
    assert GARAGE_READS <= names
    assert not names & GARAGE_CONTROLS


async def test_garage_with_controls(car):
    assert GARAGE_READS | GARAGE_CONTROLS <= await tool_names(car, StubGarage(True))


async def test_annotations(car):
    async with Client(build_server(car, garage=StubGarage(True))) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    for name in GARAGE_READS:
        assert tools[name].annotations.read_only_hint is True, name
    for name in GARAGE_CONTROLS:
        assert tools[name].annotations.destructive_hint is True, name
        assert tools[name].annotations.read_only_hint is False, name
        assert tools[name].input_schema.get("properties", {}) == {}, name


async def test_lifespan_starts_and_stops_the_garage(car):
    garage = StubGarage(True)
    async with Client(build_server(car, garage=garage)) as client:
        await client.call_tool("garage_status", {})
    assert garage.calls[0] == "start"
    assert garage.calls[-1] == "shutdown"


async def test_tools_reach_the_garage_and_errors_keep_their_code(car):
    garage = StubGarage(True)
    async with Client(build_server(car, garage=garage)) as client:
        assert (await client.call_tool("garage_close", {})).data["confirmed"] is True
        failed = await client.call_tool("garage_open", {}, raise_on_error=False)
        await client.call_tool("garage_activity", {"limit": 5})
        too_many = await client.call_tool("garage_activity", {"limit": 500}, raise_on_error=False)
    assert failed.is_error
    assert failed.content[0].text.startswith("[UNCONFIRMED]")
    assert too_many.is_error
    assert ("activity", 5) in garage.calls


async def test_instructions_mention_the_garage_only_when_present(car):
    assert "garage door" not in (build_server(car).instructions or "")
    read_only = build_server(car, garage=StubGarage(False)).instructions
    assert "garage_status" in read_only and "Garage controls are enabled" not in read_only
    assert "Garage controls are enabled" in build_server(car, garage=StubGarage(True)).instructions


@pytest.mark.parametrize("enabled", ["", "false"])
def test_build_garage_is_none_when_disabled(monkeypatch, settings, enabled):
    monkeypatch.setenv("MEROSS_ENABLE", enabled)
    assert server._build_garage(settings) is None


def test_build_garage_when_enabled(monkeypatch, settings):
    monkeypatch.setenv("MEROSS_ENABLE", "true")
    monkeypatch.setenv("MEROSS_ENABLE_CONTROLS", "true")
    garage = server._build_garage(settings)
    assert garage is not None and garage.controls_enabled
