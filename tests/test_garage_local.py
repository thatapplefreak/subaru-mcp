"""The LAN client, with aiohttp replaced: no socket is ever opened."""

import json
from unittest.mock import MagicMock

import aiohttp
import pytest

from subaru_mcp.garage import local, protocol
from subaru_mcp.garage.protocol import MaybeSent, NotSent, Rejected, SendError

from .garage_fakes import FAKE_IP, FAKE_KEY, FAKE_MAC, FAKE_UUID, record, reply_bytes, system_all


class FakeResponse:
    def __init__(self, status: int, body: bytes | Exception) -> None:
        self.status = status
        self._body = body

    async def read(self) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Stands in for aiohttp.ClientSession. *answer* builds the reply to a request."""

    def __init__(self, answer, sent: list) -> None:
        self._answer = answer
        self._sent = sent

    async def post(self, url, data, headers):
        self._sent.append((url, data))
        result = self._answer(data)
        if isinstance(result, Exception):
            raise result
        return result

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def client_answering(answer, sent=None):
    sent = [] if sent is None else sent
    return local.LocalClient(
        app_id="a" * 32, session_factory=lambda **kwargs: FakeSession(answer, sent)
    ), sent


def connector_error() -> aiohttp.ClientConnectorError:
    return aiohttp.ClientConnectorError(MagicMock(), OSError(111, "Connection refused"))


async def test_read_returns_the_payload_of_a_verified_reply():
    client, sent = client_answering(
        lambda body: FakeResponse(200, reply_bytes(body, payload=system_all("open")))
    )
    payload = await client.read(record())
    assert protocol.parse_system_all(payload).door == "open"
    url, body = sent[0]
    assert url == f"http://{FAKE_IP}/config"
    header = json.loads(body)["header"]
    assert header["method"] == "GET"
    assert header["namespace"] == protocol.SYSTEM_ALL


async def test_set_door_sends_exactly_the_librarys_payload():
    client, sent = client_answering(lambda body: FakeResponse(200, reply_bytes(body)))
    await client.set_door(record(), target_open=False)
    message = json.loads(sent[0][1])
    assert message["header"]["method"] == "SET"
    assert message["header"]["namespace"] == protocol.GARAGE_DOOR_STATE
    assert message["payload"] == {"state": {"channel": 0, "open": 0, "uuid": FAKE_UUID}}


@pytest.mark.parametrize(
    "failure", [connector_error(), aiohttp.ConnectionTimeoutError()], ids=["refused", "timeout"]
)
async def test_connect_failures_are_not_reached(failure):
    client, _ = client_answering(lambda body: failure)
    with pytest.raises(NotSent):
        await client.set_door(record(), target_open=True)


@pytest.mark.parametrize(
    "answer",
    [
        lambda body: aiohttp.SocketTimeoutError(),
        lambda body: aiohttp.ServerDisconnectedError(),
        lambda body: TimeoutError(),
        lambda body: FakeResponse(200, aiohttp.ClientPayloadError("cut")),
        lambda body: FakeResponse(500, b""),
        lambda body: FakeResponse(200, b"not json"),
        lambda body: FakeResponse(200, reply_bytes(body, key="f" * 32)),
        lambda body: FakeResponse(200, reply_bytes(body, uuid="2" * 32)),
        lambda body: FakeResponse(200, reply_bytes(body, message_id="0" * 32)),
        lambda body: RuntimeError("anything else"),
    ],
    ids=[
        "read-timeout",
        "disconnected",
        "timeout",
        "body-cut",
        "http-500",
        "garbage",
        "bad-signature",
        "other-device",
        "other-message",
        "unexpected",
    ],
)
async def test_failures_after_sending_are_maybe_reached(answer):
    client, sent = client_answering(answer)
    with pytest.raises(MaybeSent):
        await client.set_door(record(), target_open=True)
    assert len(sent) == 1


async def test_an_error_reply_is_rejected():
    client, _ = client_answering(
        lambda body: FakeResponse(200, reply_bytes(body, method_suffix="ERROR"))
    )
    with pytest.raises(Rejected):
        await client.set_door(record(), target_open=True)


async def test_no_lan_address_means_nothing_is_sent():
    client, sent = client_answering(lambda body: FakeResponse(200, reply_bytes(body)))
    with pytest.raises(NotSent):
        await client.read(record(lan_ip=None))
    assert sent == []


async def test_encrypted_firmware_gets_encrypted_requests():
    cipher_key = protocol.encryption_key(FAKE_UUID, FAKE_KEY, FAKE_MAC)

    def answer(body):
        plain = protocol.decrypt(body, cipher_key)
        reply = reply_bytes(plain, payload=system_all("closed"))
        return FakeResponse(200, protocol.encrypt(reply, cipher_key).encode())

    client, sent = client_answering(answer)
    payload = await client.read(record(encrypted=True))
    assert protocol.parse_system_all(payload).door == "closed"
    assert not sent[0][1].startswith(b"{")  # not plain JSON on the wire


async def test_encryption_without_a_mac_is_not_attempted():
    client, sent = client_answering(lambda body: FakeResponse(200, b""))
    with pytest.raises(NotSent):
        await client.read(record(encrypted=True, mac=None))
    assert sent == []


async def test_error_messages_carry_no_device_data():
    client, _ = client_answering(lambda body: FakeResponse(200, reply_bytes(body, key="f" * 32)))
    with pytest.raises(SendError) as caught:
        await client.read(record())
    for value in (FAKE_UUID, FAKE_KEY, FAKE_IP, FAKE_MAC):
        assert value not in str(caught.value)
