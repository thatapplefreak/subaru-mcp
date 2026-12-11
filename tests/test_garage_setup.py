"""The setup script, with the cloud and the LAN replaced. It must never move the door."""

import pytest

from subaru_mcp.garage import setup
from subaru_mcp.garage.protocol import NotSent
from subaru_mcp.garage.settings import MerossCredentials, load_device_record

from .garage_fakes import FAKE_EMAIL, FAKE_MEROSS_PASSWORD, record, system_all


class FakeLink:
    def __init__(self, credentials):
        self.closed = False

    async def connect(self, on_push):
        return record()

    async def read(self):
        return system_all("open")

    async def set_door(self, *args):
        pytest.fail("setup must never move the door")

    async def close(self):
        self.closed = True


class FakeLocal:
    def __init__(self, app_id, error=None):
        self.error = error

    async def read(self, device):
        if self.error:
            raise self.error
        return system_all("closed")

    async def set_door(self, *args):
        pytest.fail("setup must never move the door")


@pytest.fixture
def patched(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(
        setup,
        "load_meross_credentials",
        lambda settings: MerossCredentials(FAKE_EMAIL, FAKE_MEROSS_PASSWORD),
    )
    monkeypatch.setattr(setup, "CloudLink", FakeLink)
    return tmp_path


async def test_setup_caches_the_record_and_reads_over_the_lan(patched, monkeypatch):
    monkeypatch.setattr(setup.local, "LocalClient", FakeLocal)
    lines = []
    assert await setup.run(lines.append) == 0
    assert "Door: closed" in lines[-1]
    assert load_device_record(patched / "state" / "subaru-mcp" / "meross_device.json")


async def test_setup_reads_the_door_through_the_cloud_when_the_lan_fails(patched, monkeypatch):
    monkeypatch.setattr(
        setup.local, "LocalClient", lambda app_id: FakeLocal(app_id, NotSent("refused"))
    )
    lines = []
    assert await setup.run(lines.append) == 0
    assert lines[-1] == "Door, read through the cloud: open."
