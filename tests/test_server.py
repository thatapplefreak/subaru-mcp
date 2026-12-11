"""Exercise the MCP server through FastMCP's in-memory client."""

import pytest
import subarulink
from fastmcp import Client

from subaru_mcp.server import build_server

from .conftest import FAKE_PASSWORD, FAKE_PIN, FAKE_USERNAME, FAKE_VIN

READ_TOOLS = {
    "status",
    "fuel",
    "tire_pressure",
    "odometer",
    "lock_status",
    "list_climate_presets",
    "capabilities",
    "maintenance",
    "software_updates",
    "remote_activity",
    "valet_and_alerts",
}
WAKE_TOOLS = {"refresh_status", "locate"}
CONTROL_WORDS = ("lock", "unlock", "start", "stop", "horn", "light", "execute", "raw", "charge")


@pytest.fixture
async def client(car):
    async with Client(build_server(car)) as connected:
        yield connected


async def call(client: Client, name: str):
    return await client.call_tool(name, {}, raise_on_error=False)


def error_text(result) -> str:
    assert result.is_error
    return result.content[0].text


async def test_exactly_the_read_tools_are_exposed(client):
    names = {tool.name for tool in await client.list_tools()}
    assert names == READ_TOOLS | WAKE_TOOLS


async def test_no_control_or_raw_api_tool_exists(client):
    for tool in await client.list_tools():
        if tool.name == "lock_status":
            continue
        assert not any(word in tool.name for word in CONTROL_WORDS), tool.name


async def test_no_tool_takes_arguments_so_none_can_take_a_vin(client):
    for tool in await client.list_tools():
        assert tool.input_schema.get("properties", {}) == {}, tool.name


async def test_annotations_mark_cached_reads_and_wakes(client):
    tools = {tool.name: tool for tool in await client.list_tools()}
    for name in READ_TOOLS:
        assert tools[name].annotations.read_only_hint is True, name
    for name in WAKE_TOOLS:
        assert tools[name].annotations.read_only_hint is False, name
        assert "WAKES THE CAR" in tools[name].description


async def test_status_returns_structured_data(client, controller):
    result = await call(client, "status")
    assert not result.is_error
    assert result.data["odometer_miles"] == 4321
    assert result.data["data_freshness"]["age"] == "3 days ago"
    assert "update:force=True" not in controller.calls


@pytest.mark.parametrize(
    ("tool", "key"),
    [
        ("fuel", "fuel"),
        ("tire_pressure", "tire_pressure_psi"),
        ("odometer", "odometer_miles"),
        ("lock_status", "locks"),
    ],
)
async def test_focused_tools_return_their_slice_with_freshness(client, controller, tool, key):
    result = await call(client, tool)
    assert key in result.data
    assert "car_last_reported_at" in result.data["data_freshness"]
    assert "location" not in result.data
    assert not any(entry.startswith("update") for entry in controller.calls)


async def test_list_climate_presets(client):
    result = await call(client, "list_climate_presets")
    assert [preset["name"] for preset in result.data["presets"]] == ["Full Heat", "Winter Morning"]


async def test_unsupported_features_return_a_clean_code(client, controller):
    controller.res = False
    controller.tpms = False
    controller.locks = False
    for tool in ("list_climate_presets", "tire_pressure", "lock_status"):
        assert error_text(await call(client, tool)).startswith("[UNSUPPORTED]"), tool


async def test_locate_wakes_and_returns_only_location(client, controller):
    result = await call(client, "locate")
    assert result.data["location"]["valid"] is True
    assert set(result.data) == {"location", "data_freshness", "wake_budget"}
    assert controller.calls.count("update:force=True") == 1


async def test_wake_tools_share_one_budget(client, controller):
    assert not (await call(client, "refresh_status")).is_error
    assert error_text(await call(client, "locate")).startswith("[WAKE_BUDGET]")
    assert controller.calls.count("update:force=True") == 1


async def test_errors_carry_a_code_and_no_secrets(client, controller):
    controller.fetch_error = subarulink.InvalidPIN(
        f"Invalid PIN! {{'vin': '{FAKE_VIN}', 'pin': '{FAKE_PIN}', 'user': '{FAKE_USERNAME}'}}"
    )
    text = error_text(await call(client, "status"))
    assert text.startswith("[PIN_INVALID]")
    for secret in (FAKE_VIN, FAKE_PIN, FAKE_USERNAME, FAKE_PASSWORD):
        assert secret not in text


async def test_unexpected_crash_is_masked(client, controller, caplog):
    controller.fetch_error = RuntimeError(f"boom {FAKE_VIN} password={FAKE_PASSWORD}")
    text = error_text(await call(client, "status"))
    assert text.startswith("[INTERNAL]")
    assert FAKE_VIN not in text and FAKE_PASSWORD not in text
    assert FAKE_VIN not in caplog.text and FAKE_PASSWORD not in caplog.text


async def test_no_result_contains_the_vin(client):
    for tool in sorted(READ_TOOLS) + ["refresh_status"]:
        result = await call(client, tool)
        blob = str(result.content) + str(result.structured_content)
        assert FAKE_VIN not in blob, tool


@pytest.mark.parametrize(
    "tool",
    ["capabilities", "maintenance", "software_updates", "remote_activity", "valet_and_alerts"],
)
async def test_extra_reads_never_wake_and_never_leak(client, controller, tool):
    result = await call(client, tool)
    assert not result.is_error, result.content
    blob = str(result.content) + str(result.structured_content)
    for secret in (FAKE_VIN, FAKE_PIN, FAKE_USERNAME, FAKE_PASSWORD):
        assert secret not in blob
    assert not any(entry.startswith("update") for entry in controller.calls)


async def test_maintenance_tool_reports_the_next_service(client):
    data = (await call(client, "maintenance")).data
    assert data["next_services"][0]["due_at_miles"] == 6000
    assert data["next_services"][0]["miles_remaining"] == 6000 - 4321


async def test_extra_read_failure_is_a_clean_error(client, controller):
    from subaru_mcp import extras

    controller._connection.failing.add(extras.OTA_CAMPAIGNS)
    assert error_text(await call(client, "software_updates")).startswith("[SERVICE_UNAVAILABLE]")


async def test_every_tool_call_and_outcome_is_logged_without_arguments(client, controller, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="subaru_mcp.server"):
        await call(client, "odometer")
        controller.res = False
        await call(client, "list_climate_presets")
    lines = [record.getMessage() for record in caplog.records if record.name == "subaru_mcp.server"]
    assert lines == [
        "Tool odometer: called",
        "Tool odometer: ok",
        "Tool list_climate_presets: called",
        "Tool list_climate_presets: UNSUPPORTED",
    ]
    assert FAKE_VIN not in caplog.text


async def test_every_result_is_scrubbed_on_the_way_out(car, monkeypatch):
    """A field that slips past a module's own scrubbing still never reaches the client."""

    async def leaky() -> dict:
        return {"note": f"car {FAKE_VIN}", "vin": FAKE_VIN, "items": [{"email": "x@example.com"}]}

    monkeypatch.setattr(car, "status", leaky)
    async with Client(build_server(car)) as client:
        result = await client.call_tool("status", {})
    assert result.structured_content == {"note": "car [VIN]", "items": [{}]}
