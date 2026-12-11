"""CloudLink with meross-iot's network layer replaced. No socket is opened."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from meross_iot.controller.mixins.garage import GarageOpenerMixin
from meross_iot.model.enums import Namespace, OnlineStatus
from meross_iot.model.exception import CommandError, CommandTimeoutError
from meross_iot.model.http.exception import BadLoginException, MissingMFA

from subaru_mcp.garage import cloud as cloud_module
from subaru_mcp.garage.cloud import CloudLink
from subaru_mcp.garage.settings import MerossCredentials

from .garage_fakes import (
    FAKE_EMAIL,
    FAKE_IP,
    FAKE_KEY,
    FAKE_MEROSS_PASSWORD,
    FAKE_UUID,
    system_all,
)


class FakeOpener(GarageOpenerMixin):
    """Passes the isinstance check; everything else is plain attributes."""

    def __init__(self):  # skips the mixin's constructor on purpose
        self.uuid = FAKE_UUID
        self.online_status = OnlineStatus.ONLINE
        self.mqtt_host = "mqtt-us.example.com"
        self.mqtt_port = 443
        self.type = "msg100"
        self.hardware_version = "4.0.0"
        self.firmware_version = "4.2.8"
        self.handlers = []
        self.updates = []

    def register_push_notification_handler_coroutine(self, coro):
        self.handlers.append(coro)

    async def async_handle_update(self, namespace, data):
        self.updates.append(namespace)
        for handler in self.handlers:
            await handler(namespace=namespace, data=data, device_internal_id="x")

    def support_encryption(self):
        return False


class FakeManager:
    def __init__(self, devices, execute):
        self._devices = devices
        self._execute = execute
        self.default_transport_mode = None
        self.closed = False
        self.calls = []
        self.connect_delay = 0.0

    async def async_device_discovery(self):
        return self._devices

    def find_devices(self):
        return self._devices

    async def _async_get_create_mqtt_client(self, host, port):
        await asyncio.sleep(self.connect_delay)

    async def async_execute_cmd(self, **kwargs):
        self.calls.append(kwargs)
        return await self._execute(**kwargs)

    def close(self):
        self.closed = True


@pytest.fixture
def opener():
    return FakeOpener()


@pytest.fixture
def patched(monkeypatch, opener):
    """Replace the login and the manager. Returns the state the fakes share."""
    state = SimpleNamespace(login_kwargs=None, manager=None, devices=[opener], login_error=None)

    async def execute(**kwargs):
        return system_all("closed") if kwargs["method"] == "GET" else {}

    state.execute = execute

    async def fake_login(**kwargs):
        state.login_kwargs = kwargs
        if state.login_error:
            raise state.login_error
        return SimpleNamespace(key=FAKE_KEY, token="fake-token", user_id=1000001)

    def fake_manager(http_client, **kwargs):
        state.manager = FakeManager(state.devices, lambda **kw: state.execute(**kw))
        return state.manager

    class FakeHttp:
        def __init__(self, cloud_credentials):
            pass

        @staticmethod
        async def async_login(**kwargs):
            return await fake_login(**kwargs)

        async def async_logout(self):
            state.logged_out = True

    monkeypatch.setattr(cloud_module, "MerossHttpClient", FakeHttp)
    monkeypatch.setattr(cloud_module, "MerossManager", fake_manager)
    return state


def link() -> CloudLink:
    return CloudLink(MerossCredentials(FAKE_EMAIL, FAKE_MEROSS_PASSWORD), "https://iotx-us.example")


async def connected(pushes=None) -> CloudLink:
    pushes = [] if pushes is None else pushes

    async def on_push(namespace, data):
        pushes.append(namespace)

    cloud = link()
    await cloud.connect(on_push)
    return cloud


async def test_connect_returns_the_device_record(patched, opener):
    pushes = []
    cloud = await connected(pushes)
    assert patched.login_kwargs["creds_env_var_name"] is None  # token never put in os.environ
    assert "__MEROSS_CREDS" not in os.environ
    assert patched.manager.default_transport_mode == cloud_module.TransportMode.MQTT_ONLY
    assert pushes == ["Appliance.System.All"]
    assert cloud.connected


async def test_connect_record_fields(patched):
    cloud = link()

    async def ignore(namespace, data):
        return None

    record = await cloud.connect(ignore)
    assert (record.uuid, record.key, record.lan_ip, record.channel) == (
        FAKE_UUID,
        FAKE_KEY,
        FAKE_IP,
        0,
    )
    assert record.user_id == "1000001"
    assert record.model == "msg100"
    assert FAKE_KEY not in repr(record) and FAKE_UUID not in repr(record)


@pytest.mark.parametrize("error", [BadLoginException("x"), MissingMFA()])
async def test_a_refused_login_is_login_rejected(patched, error):
    patched.login_error = error
    with pytest.raises(cloud_module.LoginRejected):
        await connected()


async def test_other_login_failures_are_plain_cloud_errors(patched):
    patched.login_error = OSError("network down")
    with pytest.raises(cloud_module.CloudError) as caught:
        await connected()
    assert not isinstance(caught.value, cloud_module.LoginRejected)


@pytest.mark.parametrize("count", [0, 2])
async def test_exactly_one_opener_is_required(patched, opener, count):
    patched.devices = [opener] * count
    with pytest.raises(cloud_module.CloudError, match=f"found {count}"):
        await connected()


async def test_every_request_is_mqtt_only(patched):
    cloud = await connected()
    await cloud.set_door(0, True)
    assert {c["override_transport_mode"] for c in patched.manager.calls} == {
        cloud_module.TransportMode.MQTT_ONLY
    }
    set_call = patched.manager.calls[-1]
    assert set_call["namespace"] == Namespace.GARAGE_DOOR_STATE
    assert set_call["payload"] == {"state": {"channel": 0, "open": 1, "uuid": FAKE_UUID}}


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (CommandTimeoutError("m", FAKE_UUID, 10), cloud_module.MaybeSent),
        (CommandError({"error": 1}), cloud_module.Rejected),
        (Exception("MQTT client not connected."), cloud_module.NotSent),
        (RuntimeError("other"), cloud_module.MaybeSent),
    ],
)
async def test_request_failures_are_classified(patched, raised, expected):
    cloud = await connected()

    async def fail(**kwargs):
        raise raised

    patched.execute = fail
    with pytest.raises(expected):
        await cloud.set_door(0, False)


async def test_a_broker_that_never_connects_means_nothing_was_sent(patched, monkeypatch):
    cloud = await connected()
    monkeypatch.setattr(cloud_module, "CONNECT_TIMEOUT", 0.01)
    patched.manager.connect_delay = 1
    calls_before = len(patched.manager.calls)
    with pytest.raises(cloud_module.NotSent):
        await cloud.set_door(0, False)
    assert len(patched.manager.calls) == calls_before


async def test_an_offline_opener_is_not_asked(patched, opener):
    cloud = await connected()
    opener.online_status = OnlineStatus.OFFLINE
    calls_before = len(patched.manager.calls)
    with pytest.raises(cloud_module.Offline):
        await cloud.read()
    assert len(patched.manager.calls) == calls_before


async def test_close_logs_out(patched):
    cloud = await connected()
    await cloud.close()
    assert patched.manager.closed
    assert patched.logged_out
    assert not cloud.connected
