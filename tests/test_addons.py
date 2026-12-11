"""The optional add-on loader. Add-ons are off unless named in SUBARU_MCP_ADDONS."""

from types import SimpleNamespace

import pytest
from fastmcp import Client

from subaru_mcp import addons
from subaru_mcp.config import Settings, load_secrets
from subaru_mcp.errors import CarError
from subaru_mcp.redact import redact
from subaru_mcp.server import build_server

from .test_server import READ_TOOLS, WAKE_TOOLS


def test_no_addons_by_default():
    assert Settings.from_env({}).addons == ()
    assert addons.load_addons(()) == []


def test_addon_names_are_split_trimmed_and_deduplicated():
    env = {"SUBARU_MCP_ADDONS": " garage_meross, other ,garage_meross,"}
    assert Settings.from_env(env).addons == ("garage_meross", "other")


def test_a_listed_addon_that_is_not_installed_stops_the_server(monkeypatch):
    monkeypatch.setattr(addons, "entry_points", lambda group: [])
    with pytest.raises(CarError, match="not installed"):
        addons.load_addons(("garage_meross",))


def test_listed_addons_load_in_order(monkeypatch):
    def fake(name):
        return SimpleNamespace(name=name, load=lambda: f"register-{name}")

    monkeypatch.setattr(addons, "entry_points", lambda group: [fake("b"), fake("a")])
    assert addons.load_addons(("a", "b")) == [("a", "register-a"), ("b", "register-b")]


def test_load_secrets_resolves_references_and_scrubs_values(settings):
    env = {"ADDON_USER": "someone@example.com", "ADDON_PASS": "op://Vault/Item/password"}
    values = load_secrets(
        settings,
        ("ADDON_USER", "ADDON_PASS"),
        ("ADDON_USER", "ADDON_PASS"),
        env,
        op_reader=lambda ref, token: "resolved-addon-password",
    )
    assert values == {"ADDON_USER": "someone@example.com", "ADDON_PASS": "resolved-addon-password"}
    assert "resolved-addon-password" not in redact("leak resolved-addon-password")


def test_missing_addon_secret_is_a_clean_error(settings):
    with pytest.raises(CarError, match="Missing ADDON_USER"):
        load_secrets(settings, ("ADDON_USER",), ("ADDON_USER",), {})


async def test_addon_tools_share_the_server_and_its_error_handling(car, settings):
    closed = []

    def register(context):
        assert context.controls is None
        context.add_instructions("\nExtra guidance.")

        async def closer():
            closed.append(True)

        context.on_shutdown(closer)

        @context.mcp.tool(annotations=context.read_only)
        @context.guarded
        async def addon_ping() -> dict:
            raise RuntimeError("internal detail")

    server = build_server(car, addons=[("ping", register)], settings=settings)
    assert server.instructions.endswith("Extra guidance.")
    async with Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert names == READ_TOOLS | WAKE_TOOLS | {"addon_ping"}
        result = await client.call_tool("addon_ping", {}, raise_on_error=False)
    assert result.is_error
    assert result.content[0].text.startswith("[INTERNAL]")
    assert "internal detail" not in result.content[0].text
    assert closed == [True]


async def test_without_addons_the_server_is_unchanged(car):
    async with Client(build_server(car)) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names == READ_TOOLS | WAKE_TOOLS
