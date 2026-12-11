"""Checks the garage code against the real ``meross-iot`` package.

``garage/protocol.py`` copies the message format, signature and encryption from
``meross-iot`` so the LAN path can be controlled independently. These tests fail
if the copy and the library drift apart, and if the private pieces of the library
that ``garage/cloud.py`` relies on change shape.
"""

import functools
import inspect
import json
import os
from types import SimpleNamespace

from meross_iot.controller.mixins.encryption import EncryptionSuiteMixin
from meross_iot.controller.mixins.garage import GarageOpenerMixin
from meross_iot.http_api import MerossHttpClient
from meross_iot.manager import MerossManager, TransportMode
from meross_iot.model.credentials import MerossCloudCreds
from meross_iot.model.enums import Namespace
from meross_iot.utilities.mqtt import verify_message_signature

from subaru_mcp.garage import protocol

FAKE_UUID = "1912200000000000000048e1e9000001"  # made-up
FAKE_KEY = "0123456789abcdef0123456789abcdef"  # made-up
FAKE_MAC = "48:e1:e9:00:00:01"  # made-up


def fake_creds() -> MerossCloudCreds:
    return MerossCloudCreds(
        token="fake-token",
        key=FAKE_KEY,
        user_id="1000001",
        user_email="owner@example.com",
        issued_on="2026-12-01T00:00:00",
        domain="https://iotx-us.meross.com",
        mqtt_domain="mqtt-us.meross.com",
    )


def test_namespaces_match_the_library():
    assert protocol.SYSTEM_ALL == Namespace.SYSTEM_ALL.value
    assert protocol.GARAGE_DOOR_STATE == Namespace.GARAGE_DOOR_STATE.value
    assert protocol.SYSTEM_ONLINE == Namespace.SYSTEM_ONLINE.value


async def test_message_has_the_same_shape_as_the_librarys():
    manager = MerossManager(http_client=MerossHttpClient(cloud_credentials=fake_creds()))
    theirs, _ = manager._build_mqtt_message("SET", Namespace.GARAGE_DOOR_STATE, {"x": 1}, FAKE_UUID)
    ours, message_id = protocol.build_message(
        "SET",
        protocol.GARAGE_DOOR_STATE,
        {"x": 1},
        device_uuid=FAKE_UUID,
        key=FAKE_KEY,
        reply_topic=manager._client_response_topic,
    )
    theirs_json, ours_json = json.loads(theirs), json.loads(ours)
    assert list(ours_json) == list(theirs_json)
    assert list(ours_json["header"]) == list(theirs_json["header"])
    for field in ("from", "method", "namespace", "payloadVersion", "triggerSrc", "uuid"):
        assert ours_json["header"][field] == theirs_json["header"][field], field
    assert ours_json["payload"] == theirs_json["payload"]
    assert ours_json["header"]["messageId"] == message_id
    assert len(message_id) == len(theirs_json["header"]["messageId"]) == 32
    # Compact separators, as the library sends.
    assert b": " not in ours and b", " not in ours


def test_signature_verifies_with_the_librarys_check():
    body, _ = protocol.build_message(
        "GET",
        protocol.SYSTEM_ALL,
        {},
        device_uuid=FAKE_UUID,
        key=FAKE_KEY,
        reply_topic="/app/1-a/subscribe",
    )
    header = json.loads(body)["header"]
    assert verify_message_signature(header, FAKE_KEY)
    assert not verify_message_signature(header, "f" * 32)


async def test_door_payload_matches_the_librarys_operate():
    sent = []

    async def execute(**kwargs):
        sent.append(kwargs)

    fake_device = SimpleNamespace(
        uuid=FAKE_UUID,
        _channels=[object()],
        _execute_command=execute,
    )
    # The library's own channel choice: a single-channel opener uses channel 0.
    fake_device._get_default_channel_index = functools.partial(
        GarageOpenerMixin._get_default_channel_index, fake_device
    )
    for target_open in (True, False):
        sent.clear()
        await GarageOpenerMixin._async_operate(fake_device, state=target_open)
        assert sent[0]["method"] == "SET"
        assert sent[0]["namespace"] == Namespace.GARAGE_DOOR_STATE
        assert sent[0]["payload"] == protocol.door_payload(FAKE_UUID, 0, target_open)


def test_encryption_key_and_cipher_match_the_library():
    holder = SimpleNamespace(_encryption_key=None)
    holder._pad_to_16_bytes = functools.partial(EncryptionSuiteMixin._pad_to_16_bytes, holder)
    EncryptionSuiteMixin.set_encryption_key(holder, FAKE_UUID, FAKE_KEY, FAKE_MAC)
    ours = protocol.encryption_key(FAKE_UUID, FAKE_KEY, FAKE_MAC)
    assert ours == holder._encryption_key

    message = b'{"header":{},"payload":{}}'
    theirs = EncryptionSuiteMixin._ecdhe256_encrypt(holder, message)
    assert protocol.encrypt(message, ours) == theirs
    assert protocol.decrypt(theirs.encode(), ours) == message


def test_private_library_pieces_used_by_cloud_py_still_exist():
    assert inspect.iscoroutinefunction(MerossManager._async_get_create_mqtt_client)
    execute = inspect.signature(MerossManager.async_execute_cmd)
    assert "override_transport_mode" in execute.parameters
    assert TransportMode.MQTT_ONLY in TransportMode
    login = inspect.signature(MerossHttpClient.async_login)
    assert "creds_env_var_name" in login.parameters
    # cloud.py treats this exact exception text as "nothing was published".
    assert '"MQTT client not connected."' in inspect.getsource(
        MerossManager._async_send_and_wait_ack
    )
    # The local fallback this project deliberately avoids still retries over MQTT.
    assert "Retrying with MQTT" in inspect.getsource(MerossManager.async_execute_cmd)


async def test_login_without_env_var_leaves_the_environment_alone(monkeypatch):
    async def fake_post(**kwargs):
        return {
            "token": "fake-token",
            "key": FAKE_KEY,
            "userid": "1000001",
            "email": "owner@example.com",
            "domain": "https://iotx-us.meross.com",
            "mqttDomain": "mqtt-us.meross.com",
        }

    monkeypatch.setattr(MerossHttpClient, "_async_authenticated_post", staticmethod(fake_post))
    before = dict(os.environ)
    creds = await MerossHttpClient.async_login(
        api_base_url="https://iotx-us.meross.com",
        email="owner@example.com",
        password="not-a-real-password",
        creds_env_var_name=None,
    )
    assert creds.key == FAKE_KEY
    assert dict(os.environ) == before
