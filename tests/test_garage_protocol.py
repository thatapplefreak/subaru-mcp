import json

import pytest

from subaru_mcp.garage import protocol

from .garage_fakes import FAKE_IP, FAKE_KEY, FAKE_MAC, FAKE_UUID, reply_bytes, system_all


def request(method="GET", namespace=protocol.SYSTEM_ALL) -> tuple[bytes, str]:
    return protocol.build_message(
        method, namespace, {}, device_uuid=FAKE_UUID, key=FAKE_KEY, reply_topic="/app/1-a/subscribe"
    )


def test_check_reply_accepts_a_signed_reply_from_the_opener():
    body, message_id = request()
    reply = json.loads(reply_bytes(body))
    assert protocol.check_reply(reply, key=FAKE_KEY, device_uuid=FAKE_UUID, message_id=message_id)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"key": "f" * 32}, "bad signature"),
        ({"uuid": "2" * 32}, "another device"),
        ({"message_id": "0" * 32}, "another message"),
    ],
)
def test_check_reply_rejects_replies_not_provably_from_the_opener(changes, reason):
    body, message_id = request()
    reply = json.loads(reply_bytes(body, **changes))
    with pytest.raises(protocol.BadReply, match=reason):
        protocol.check_reply(reply, key=FAKE_KEY, device_uuid=FAKE_UUID, message_id=message_id)


@pytest.mark.parametrize("reply", [{}, {"header": "x"}, {"header": {"messageId": "a"}}])
def test_check_reply_rejects_malformed_replies(reply):
    with pytest.raises(protocol.BadReply):
        protocol.check_reply(reply, key=FAKE_KEY, device_uuid=FAKE_UUID, message_id="a")


def test_parse_system_all_reads_the_door_and_identity():
    snapshot = protocol.parse_system_all(system_all("open", lmTime=1_799_999_000))
    assert snapshot.door == "open"
    assert snapshot.channel == 0
    assert snapshot.lan_ip == FAKE_IP
    assert snapshot.mac == FAKE_MAC
    assert snapshot.online is True
    assert snapshot.last_changed is not None
    assert int(snapshot.last_changed.timestamp()) == 1_799_999_000


def test_parse_system_all_without_a_change_time_leaves_it_out():
    assert protocol.parse_system_all(system_all("closed")).last_changed is None


def test_two_doors_are_never_guessed_between():
    payload = system_all("open")
    payload["all"]["digest"]["garageDoor"].append({"channel": 1, "open": 0})
    snapshot = protocol.parse_system_all(payload)
    assert snapshot.door == "unknown"
    assert snapshot.channel is None


@pytest.mark.parametrize("payload", [{}, {"all": None}, {"all": {"digest": {}}}, []])
def test_parse_system_all_tolerates_missing_parts(payload):
    snapshot = protocol.parse_system_all(payload)
    assert snapshot.door == "unknown"
    assert snapshot.online is None


def test_door_push_is_read_for_our_channel_only():
    data = {"state": [{"channel": 1, "open": 1}, {"channel": 0, "open": 0}]}
    assert protocol.parse_door_push(data, 0) == "closed"
    assert protocol.parse_door_push(data, 1) == "open"
    assert protocol.parse_door_push(data, 2) == "unknown"
    assert protocol.parse_door_push({}, 0) == "unknown"
