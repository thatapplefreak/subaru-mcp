"""The setup script, with the cloud and the LAN replaced. It must never move the door."""

import pytest

from subaru_mcp.garage import setup
from subaru_mcp.garage.protocol import NotSent
from subaru_mcp.garage.settings import MerossCredentials, load_device_record

from .garage_fakes import FAKE_EMAIL, FAKE_MEROSS_PASSWORD, FakeCloud, FakeLocal, World


@pytest.fixture
def world():
    world = World()
    world.frozen = True  # setup must never move the door
    return world


@pytest.fixture
def patched(monkeypatch, tmp_path, world):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(
        setup,
        "load_meross_credentials",
        lambda settings: MerossCredentials(FAKE_EMAIL, FAKE_MEROSS_PASSWORD),
    )
    monkeypatch.setattr(setup, "CloudLink", lambda credentials: FakeCloud(world))
    monkeypatch.setattr(setup.local, "LocalClient", lambda app_id: FakeLocal(world))
    return tmp_path


async def test_setup_caches_the_record_and_reads_over_the_lan(patched):
    lines = []
    assert await setup.run(lines.append) == 0
    assert "Door: closed" in lines[-1]
    assert load_device_record(patched / "state" / "subaru-mcp" / "meross_device.json")


async def test_setup_reads_the_door_through_the_cloud_when_the_lan_fails(patched, world):
    world.door = "open"
    world.local_read_error = NotSent("refused")
    lines = []
    assert await setup.run(lines.append) == 0
    assert lines[-1] == "Door, read through the cloud: open."
