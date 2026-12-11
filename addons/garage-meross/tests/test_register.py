"""The add-on through the real server and FastMCP's in-memory client."""

from __future__ import annotations

import subaru_mcp_garage_meross
from conftest import PRESET, FakeOpener
from fastmcp import Client

from subaru_mcp.config import Settings
from subaru_mcp.server import build_server

SECRETS = {"MEROSS_EMAIL": "owner@example.com", "MEROSS_PASSWORD": "not-a-real-password"}
GARAGE_TOOLS = {"garage_status", "garage_open", "garage_close"}


def make(tmp_path, car, controls, env, opener):
    def register(context):
        subaru_mcp_garage_meross.register(context, env=env, opener_factory=lambda *a: opener)

    settings = Settings(config_dir=tmp_path / "config", state_dir=tmp_path / "state")
    return build_server(car, controls, addons=[("garage_meross", register)], settings=settings)


async def names(server) -> set[str]:
    async with Client(server) as client:
        return {tool.name for tool in await client.list_tools()}


async def test_departure_tool_needs_controls_and_a_preset(tmp_path, car, controls):
    env = {**SECRETS, "GARAGE_DEPARTURE_PRESET": PRESET}
    assert GARAGE_TOOLS | {"leave_for_daycare"} <= await names(
        make(tmp_path, car, controls, env, FakeOpener())
    )
    without_controls = await names(make(tmp_path, car, None, env, FakeOpener()))
    assert GARAGE_TOOLS <= without_controls
    assert "leave_for_daycare" not in without_controls
    assert "leave_for_daycare" not in await names(
        make(tmp_path, car, controls, SECRETS, FakeOpener())
    )


async def test_tools_are_annotated(tmp_path, car, controls):
    env = {**SECRETS, "GARAGE_DEPARTURE_PRESET": PRESET}
    server = make(tmp_path, car, controls, env, FakeOpener())
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert tools["garage_status"].annotations.read_only_hint is True
    for name in ("garage_open", "garage_close", "leave_for_daycare"):
        assert tools[name].annotations.destructive_hint is True, name
    assert "Never remote start the car with the garage closed" in server.instructions
    assert server.instructions.startswith("Access to the owner's Subaru")


async def test_failure_is_a_clean_error_and_the_car_is_not_started(tmp_path, car, controls):
    opener = FakeOpener(opens_after=None)
    env = {**SECRETS, "GARAGE_DEPARTURE_PRESET": PRESET}
    server = make(tmp_path, car, controls, env, opener)
    opener.error = RuntimeError("secret detail")
    async with Client(server) as client:
        result = await client.call_tool("leave_for_daycare", {}, raise_on_error=False)
    text = result.content[0].text
    assert result.is_error
    assert text.startswith("[GARAGE_NOT_OPEN]")
    assert "secret detail" not in text
    assert controls.starts == []


async def test_opener_is_shut_down_with_the_server(tmp_path, car, controls):
    opener = FakeOpener()
    async with Client(make(tmp_path, car, controls, SECRETS, opener)):
        pass
    assert "shutdown" in opener.calls
    assert car.closed
