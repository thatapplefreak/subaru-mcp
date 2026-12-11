"""The garage service, with the LAN client and the Meross cloud replaced by fakes.

A small simulated garage (``World``) backs both fakes, so a command that reaches
the opener moves the simulated door and the sensor then reports it.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pytest

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.garage import cloud as cloud_link
from subaru_mcp.garage import door as door_module
from subaru_mcp.garage.activity import ActivityLog
from subaru_mcp.garage.door import CONFIRM_TIMEOUT, RETRY_DELAYS, Garage
from subaru_mcp.garage.protocol import MaybeSent, NotSent, Offline, Rejected
from subaru_mcp.garage.settings import (
    GarageSettings,
    MerossCredentials,
    load_device_record,
    save_device_record,
)

from .garage_fakes import (
    FAKE_EMAIL,
    FAKE_MEROSS_PASSWORD,
    SENSITIVE,
    Clock,
    record,
    system_all,
)


class World:
    """One simulated garage door and the two ways of reaching its opener."""

    def __init__(self, door: str = "closed") -> None:
        self.door = door
        self.online = True
        self.ip = record().lan_ip
        self.local_read_error: Exception | None = None
        self.local_set_error: Exception | None = None
        self.cloud_read_error: Exception | None = None
        self.cloud_set_error: Exception | None = None
        self.door_moves = True  # False: the opener acts but the door never arrives
        self.move_on_ambiguous = False  # a lost acknowledgement after the door did move
        self.sends: list[tuple[str, bool]] = []

    def move(self, target_open: bool) -> None:
        if self.door_moves:
            self.door = "open" if target_open else "closed"


class FakeLocal:
    def __init__(self, world: World) -> None:
        self.world = world

    async def read(self, device):
        if self.world.local_read_error:
            raise self.world.local_read_error
        return system_all(self.world.door)

    async def set_door(self, device, target_open):
        error = self.world.local_set_error
        if isinstance(error, NotSent):
            raise error
        self.world.sends.append(("local", target_open))
        if error is None or self.world.move_on_ambiguous:
            self.world.move(target_open)
        if error:
            raise error


class FakeCloud:
    name = "cloud"

    def __init__(self, world: World) -> None:
        self.world = world
        self.connected = False
        self.closed = False
        self.on_push = None
        self.connect_error: Exception | None = None

    @property
    def online(self):
        return self.world.online

    async def connect(self, on_push):
        if self.connect_error:
            raise self.connect_error
        self.connected = True
        self.on_push = on_push
        await on_push("Appliance.System.All", system_all(self.world.door))
        return record(lan_ip=self.world.ip)

    async def read(self):
        if not self.world.online:
            raise Offline("offline")
        if self.world.cloud_read_error:
            raise self.world.cloud_read_error
        return system_all(self.world.door, ip=self.world.ip)

    async def set_door(self, target_open):
        error = self.world.cloud_set_error
        if isinstance(error, (NotSent, Offline)):
            raise error
        self.world.sends.append(("cloud", target_open))
        if error is None or self.world.move_on_ambiguous:
            self.world.move(target_open)
        if error:
            raise error

    async def close(self):
        self.closed = True
        self.connected = False


@pytest.fixture
def world():
    return World()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def settings(tmp_path):
    return GarageSettings(state_dir=tmp_path / "state", enable_controls=True)


@pytest.fixture
def fake_cloud(world):
    return FakeCloud(world)


def credentials() -> MerossCredentials:
    return MerossCredentials(FAKE_EMAIL, FAKE_MEROSS_PASSWORD)


def make_garage(settings, world, clock, fake_cloud, **kwargs) -> Garage:
    return Garage(
        settings,
        credentials,
        cloud_factory=lambda creds: fake_cloud,
        local_client=FakeLocal(world),
        clock=clock,
        sleep=clock.sleep,
        **kwargs,
    )


async def started(garage: Garage) -> Garage:
    await garage.start()
    await garage._monitor_task  # the fake cloud connects at once
    return garage


@pytest.fixture
async def garage(settings, world, clock, fake_cloud):
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    yield garage
    await garage.shutdown()


def activity_entries(settings) -> list[dict]:
    return ActivityLog(settings.activity_path, timedelta(days=90)).entries()


def commands(settings) -> list[dict]:
    return [e for e in activity_entries(settings) if e["event"] == "command"]


# --- status ----------------------------------------------------------------------------


async def test_status_reads_the_lan_first(garage, world):
    world.door = "open"
    result = await garage.status()
    assert result["door"] == "open"
    assert result["online"] is True
    assert result["source"] == "local"
    assert "checked_at" in result
    assert "last_changed" not in result  # this fake opener does not report one


async def test_status_falls_back_to_the_cloud_on_any_lan_failure(garage, world):
    world.local_read_error = MaybeSent("no reply")
    result = await garage.status()
    assert result["source"] == "cloud"
    assert result["door"] == "closed"


async def test_status_with_neither_path_is_service_unavailable(garage, world):
    world.local_read_error = NotSent("refused")
    world.cloud_read_error = MaybeSent("no ack")
    with pytest.raises(CarError) as caught:
        await garage.status()
    assert caught.value.code == errors.SERVICE_UNAVAILABLE


async def test_status_reports_an_offline_opener(garage, world):
    world.local_read_error = NotSent("refused")
    world.online = False
    result = await garage.status()
    assert result == {**result, "door": "unknown", "online": False, "source": "cloud"}


async def test_a_new_lan_address_from_the_cloud_is_cached(garage, world, settings):
    world.local_read_error = NotSent("refused")
    world.ip = "10.20.30.99"
    await garage.status()
    assert load_device_record(settings.device_path).lan_ip == "10.20.30.99"


async def test_cloud_connection_caches_the_device_record_privately(garage, settings):
    assert settings.device_path.stat().st_mode & 0o777 == 0o600
    assert load_device_record(settings.device_path) == record()


# --- commands: what is sent ------------------------------------------------------------


async def test_close_over_the_lan_is_confirmed_by_the_sensor(garage, world, settings):
    world.door = "open"
    result = await garage.close()
    assert world.sends == [("local", False)]
    assert result["confirmed"] is True
    assert result["door"] == "closed"
    assert result["path"] == "local"
    assert result["command_budget"]["commands_in_last_24h"] == 1
    entry = commands(settings)[-1]
    assert entry["tool"] == "garage_close"
    assert entry["pre_state"] == "open"
    assert entry["sent"] is True
    assert entry["path"] == "local"
    assert entry["outcome"] == "confirmed"


async def test_open_reports_not_closed(garage, world):
    result = await garage.open()
    assert world.sends == [("local", True)]
    assert result["door"] == "open"
    assert "no longer closed" in result["note"]


async def test_a_door_already_there_gets_no_command_and_no_budget(garage, world, settings):
    result = await garage.close()
    assert world.sends == []
    assert result["already"] is True
    assert result["sent"] is False
    assert result["command_budget"]["commands_in_last_24h"] == 0
    assert commands(settings)[-1]["outcome"] == "already"


async def test_lan_never_reached_falls_back_to_the_cloud_once(garage, world):
    world.door = "open"
    world.local_set_error = NotSent("refused")
    result = await garage.close()
    assert world.sends == [("cloud", False)]
    assert result["path"] == "cloud"
    assert result["confirmed"] is True


@pytest.mark.parametrize("error", [MaybeSent("no reply"), MaybeSent("unverifiable reply")])
async def test_lan_maybe_reached_is_never_resent_by_any_path(garage, world, clock, error):
    world.door = "open"
    world.local_set_error = error
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.UNCONFIRMED
    assert world.sends == [("local", False)]
    assert "will not be resent" in caught.value.message
    assert clock.now - 1_800_000_000 >= CONFIRM_TIMEOUT


async def test_lost_acknowledgement_but_sensor_confirms(garage, world):
    world.door = "open"
    world.local_set_error = MaybeSent("no reply")
    world.move_on_ambiguous = True
    result = await garage.close()
    assert result["confirmed"] is True
    assert "did not acknowledge" in result["note"]
    assert world.sends == [("local", False)]


async def test_lan_unusable_at_the_pre_check_sends_through_the_cloud(garage, world):
    world.door = "open"
    world.local_read_error = MaybeSent("unverifiable reply")
    result = await garage.close()
    assert world.sends == [("cloud", False)]
    assert result["path"] == "cloud"


async def test_cloud_not_sent_says_nothing_was_sent(garage, world):
    world.door = "open"
    world.local_read_error = NotSent("refused")
    world.cloud_set_error = NotSent("broker down")
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.SERVICE_UNAVAILABLE
    assert "Nothing was sent" in caught.value.message
    assert world.sends == []


async def test_cloud_maybe_sent_is_not_resent(garage, world):
    world.door = "open"
    world.local_read_error = NotSent("refused")
    world.cloud_set_error = MaybeSent("no ack")
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.UNCONFIRMED
    assert world.sends == [("cloud", False)]


@pytest.mark.parametrize(
    ("local_error", "cloud_error"),
    [(Rejected("error"), None), (NotSent("x"), Rejected("error"))],
)
async def test_an_error_reply_is_unconfirmed_without_waiting(
    garage, world, clock, local_error, cloud_error
):
    world.door = "open"
    world.local_set_error = local_error
    world.cloud_set_error = cloud_error
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.UNCONFIRMED
    assert "should not have moved" in caught.value.message
    assert clock.sleeps == []


async def test_a_door_that_never_arrives_is_unconfirmed(garage, world, settings):
    world.door = "open"
    world.door_moves = False
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.UNCONFIRMED
    assert "obstruction" in caught.value.message
    assert "last reading: open" in caught.value.message
    assert world.sends == [("local", False)]
    entry = commands(settings)[-1]
    assert entry["sent"] is True
    assert entry["outcome"] == "unconfirmed"


async def test_an_offline_opener_gets_nothing(garage, world, settings):
    world.local_read_error = NotSent("refused")
    world.online = False
    with pytest.raises(CarError) as caught:
        await garage.open()
    assert caught.value.code == errors.DEVICE_OFFLINE
    assert world.sends == []
    assert commands(settings)[-1]["outcome"] == "device_offline"


async def test_an_unreadable_door_gets_nothing(garage, world):
    world.local_read_error = NotSent("refused")
    world.cloud_read_error = MaybeSent("no ack")
    with pytest.raises(CarError) as caught:
        await garage.open()
    assert caught.value.code == errors.SERVICE_UNAVAILABLE
    assert "nothing was sent" in caught.value.message
    assert world.sends == []


async def test_cooldown_blocks_a_quick_second_command(garage, world, clock):
    await garage.open()
    clock.now += 5  # well inside the 20 second cooldown, counted from the first send
    world.door = "open"
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.COMMAND_BUDGET
    assert "12V" not in caught.value.message
    assert world.sends == [("local", True)]


async def test_daily_cap(settings, world, clock, fake_cloud):
    garage = await started(
        make_garage(
            GarageSettings(state_dir=settings.state_dir, enable_controls=True, command_daily_cap=2),
            world,
            clock,
            fake_cloud,
        )
    )
    await garage.open()
    clock.now += 60
    await garage.close()
    clock.now += 60
    with pytest.raises(CarError) as caught:
        await garage.open()
    assert caught.value.code == errors.COMMAND_BUDGET
    assert len(world.sends) == 2
    await garage.shutdown()


async def test_controls_disabled(settings, world, clock, fake_cloud):
    garage = await started(
        make_garage(GarageSettings(state_dir=settings.state_dir), world, clock, fake_cloud)
    )
    with pytest.raises(CarError) as caught:
        await garage.open()
    assert caught.value.code == errors.UNSUPPORTED
    assert world.sends == []
    await garage.shutdown()


async def test_commands_run_one_at_a_time(garage, world):
    world.door = "open"
    first, second = await asyncio.gather(garage.close(), garage.close(), return_exceptions=True)
    # The second waits for the first, then sees the door already closed.
    assert world.sends == [("local", False)]
    assert first["confirmed"] is True
    assert second["already"] is True


# --- monitoring ------------------------------------------------------------------------


async def test_pushes_record_movements_and_gaps(garage, fake_cloud, settings):
    push = fake_cloud.on_push
    await push("Appliance.GarageDoor.State", {"state": [{"channel": 0, "open": 1}]})
    await push("Appliance.GarageDoor.State", {"state": [{"channel": 0, "open": 1}]})  # no change
    await push("Appliance.System.Online", {"online": {"status": -1}})
    await push("Appliance.GarageDoor.State", {"state": [{"channel": 0, "open": 0}]})
    events = [(e["event"], e.get("door"), e.get("reason")) for e in activity_entries(settings)]
    assert events == [
        ("monitoring_started", "closed", None),
        ("door_events_verified", None, None),
        ("door_moved", "open", None),
        ("monitoring_stopped", None, "Meross connection lost"),
        ("monitoring_started", "closed", None),
    ]
    restart = activity_entries(settings)[-1]
    assert restart["changed_during_gap"] is True


async def test_the_opener_coming_back_online_is_read_again(garage, fake_cloud, world, settings):
    await fake_cloud.on_push("Appliance.System.Online", {"online": {"status": 2}})
    assert garage.activity(5)["monitoring_now"] is False
    world.door = "open"
    await fake_cloud.on_push("Appliance.System.Online", {"online": {"status": 1}})
    await garage._resync_task
    latest = garage.activity(1)["entries"][0]
    assert latest["event"] == "monitoring_started"
    assert latest["door"] == "open"
    assert latest["changed_during_gap"] is True


async def test_a_malformed_push_is_ignored(garage, fake_cloud):
    await fake_cloud.on_push("Appliance.GarageDoor.State", {"state": "garbage"})
    await fake_cloud.on_push("Appliance.System.All", {"all": 5})
    assert garage.activity(5)["monitoring_now"] is True


async def test_shutdown_closes_the_gap(settings, world, clock, fake_cloud):
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    await garage.shutdown()
    assert activity_entries(settings)[-1]["reason"] == "server stopped"
    assert fake_cloud.closed


async def test_a_crash_is_marked_as_a_gap_on_the_next_start(settings, world, clock, fake_cloud):
    log = ActivityLog(settings.activity_path, timedelta(days=90), clock)
    log.append("monitoring_started", door="closed", changed_during_gap=None)
    world.door = "open"
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    entries = activity_entries(settings)
    assert entries[1]["event"] == "monitoring_stopped"
    assert entries[1]["reason"] == "server stopped unexpectedly"
    assert "coverage_lost_after" in entries[1]
    assert entries[2]["event"] == "monitoring_started"
    assert entries[2]["changed_during_gap"] is True
    await garage.shutdown()


async def test_activity_explains_gaps(garage):
    result = garage.activity(10)
    assert result["monitoring_now"] is True
    assert result["retention_days"] == 90
    assert "may have moved" in result["note"]


# --- cloud connection ------------------------------------------------------------------


async def test_cloud_failures_are_retried_with_backoff(settings, world, clock):
    links = []

    class FlakyCloud(FakeCloud):
        def __init__(self):
            super().__init__(world)
            if len(links) < 2:
                self.connect_error = cloud_link.CloudError("broker down")
            links.append(self)

    garage = Garage(
        settings,
        credentials,
        cloud_factory=lambda creds: FlakyCloud(),
        local_client=FakeLocal(world),
        clock=clock,
        sleep=clock.sleep,
    )
    await started(garage)
    assert clock.sleeps == list(RETRY_DELAYS[:2])
    assert links[0].closed and links[1].closed
    assert links[2].connected
    await garage.shutdown()


async def test_a_refused_login_is_not_retried(settings, world, clock, fake_cloud):
    fake_cloud.connect_error = cloud_link.LoginRejected("BadLoginException")
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    assert clock.sleeps == []
    world.local_read_error = NotSent("refused")
    with pytest.raises(CarError) as caught:
        await garage.status()
    assert "refused the login" in caught.value.message
    await garage.shutdown()


async def test_the_lan_works_from_the_cache_while_the_cloud_is_down(
    settings, world, clock, fake_cloud
):
    save_device_record(settings.device_path, record())
    fake_cloud.connect_error = cloud_link.LoginRejected("BadLoginException")
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    world.door = "open"
    assert (await garage.status())["source"] == "local"
    assert (await garage.close())["confirmed"] is True
    await garage.shutdown()


async def test_missing_credentials_disable_the_cloud_with_a_reason(settings, world, clock):
    def no_credentials():
        raise CarError(errors.AUTH_NOT_CONFIGURED, "Missing MEROSS_EMAIL.")

    garage = Garage(
        settings,
        no_credentials,
        cloud_factory=lambda creds: pytest.fail("no cloud without credentials"),
        local_client=FakeLocal(world),
        clock=clock,
        sleep=clock.sleep,
    )
    await started(garage)
    with pytest.raises(CarError) as caught:
        await garage.status()
    assert "MEROSS_EMAIL" in caught.value.message
    assert "subaru-mcp-garage-setup" in caught.value.message
    await garage.shutdown()


# --- secrets ---------------------------------------------------------------------------


async def test_no_identifier_reaches_results_or_the_activity_log(
    garage, world, settings, fake_cloud, clock
):
    world.door = "open"
    results = [await garage.status(), await garage.close(), garage.activity(50)]
    world.local_set_error = MaybeSent("x")
    clock.now += 60  # past the cooldown
    with pytest.raises(CarError) as caught:
        await garage.open()
    results.append(str(caught.value))
    await fake_cloud.on_push("Appliance.System.All", system_all("closed"))
    text = json.dumps(results, default=str) + settings.activity_path.read_text()
    for value in SENSITIVE:
        assert value not in text


async def test_the_activity_log_is_private(garage, settings):
    await garage.status()
    assert settings.activity_path.stat().st_mode & 0o777 == 0o600


async def test_no_identifier_reaches_the_log(garage, world, clock, caplog):
    caplog.set_level("DEBUG")
    world.door = "open"
    world.local_set_error = NotSent("refused")
    await garage.close()
    world.local_read_error = MaybeSent("unverifiable reply")
    await garage.status()
    for value in SENSITIVE:
        assert value not in caplog.text


# --- review fixes ----------------------------------------------------------------------


async def test_a_command_never_sent_gets_its_budget_back(garage, world, clock):
    world.door = "open"
    world.local_read_error = NotSent("refused")
    world.cloud_set_error = NotSent("broker down")
    with pytest.raises(CarError):
        await garage.close()
    world.cloud_set_error = None
    result = await garage.close()  # no cooldown: the first one never went out
    assert result["confirmed"] is True
    assert result["command_budget"]["commands_in_last_24h"] == 1


async def test_a_refused_login_is_auth_failure(settings, world, clock, fake_cloud):
    fake_cloud.connect_error = cloud_link.LoginRejected("BadLoginException")
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    world.local_read_error = NotSent("refused")
    with pytest.raises(CarError) as caught:
        await garage.status()
    assert caught.value.code == errors.AUTH_FAILURE
    await garage.shutdown()


async def test_an_error_reply_reports_the_last_reading(garage, world):
    world.door = "open"
    world.local_set_error = Rejected("error")
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert "last reading: open" in caught.value.message


async def test_a_failed_lan_is_skipped_for_a_while(garage, world, clock):
    reads = []
    original = FakeLocal.read

    async def counting(self, device):
        reads.append(clock.now)
        return await original(self, device)

    garage._local.read = counting.__get__(garage._local)
    world.local_read_error = MaybeSent("no reply")
    for _ in range(3):
        assert (await garage.status())["source"] == "cloud"
        clock.now += 10
    assert len(reads) == 1  # later reads went straight to the cloud
    world.local_read_error = None
    clock.now += door_module.LAN_RETRY_AFTER
    assert (await garage.status())["source"] == "local"


async def test_the_sensor_wait_is_bounded_even_when_reads_hang(
    settings, world, fake_cloud, monkeypatch
):
    monkeypatch.setattr(door_module, "CONFIRM_TIMEOUT", 0.3)
    monkeypatch.setattr(door_module, "POLL_INTERVAL", 0.05)
    garage = await started(
        Garage(
            settings,
            credentials,
            cloud_factory=lambda creds: fake_cloud,
            local_client=FakeLocal(world),
        )
    )
    world.door = "open"
    world.door_moves = False
    reads = 0
    original = FakeLocal.read

    async def hang_after_first(self, device):
        nonlocal reads
        reads += 1
        if reads > 1:
            await asyncio.Event().wait()  # never answers
        return await original(self, device)

    garage._local.read = hang_after_first.__get__(garage._local)
    fake_cloud.read = hang_after_first.__get__(garage._local)
    started_at = time.monotonic()
    with pytest.raises(CarError) as caught:
        await garage.close()
    assert caught.value.code == errors.UNCONFIRMED
    assert time.monotonic() - started_at < 1.0
    await garage.shutdown()


async def test_reads_record_movements_pushes_missed(garage, world, settings):
    assert garage.activity(5)["door_events_verified"] is False
    assert "Do not conclude" in garage.activity(5)["note"]
    world.door = "open"  # moved, and the opener sent no event
    await garage.status()
    moved = activity_entries(settings)[-1]
    assert (moved["event"], moved["door"], moved["via"]) == ("door_moved", "open", "read")


async def test_reads_never_start_monitoring(garage, fake_cloud, world, settings):
    await fake_cloud.on_push("Appliance.System.Online", {"online": {"status": -1}})
    world.door = "open"
    await garage.status()
    assert garage.activity(5)["monitoring_now"] is False
    assert activity_entries(settings)[-1]["event"] == "monitoring_stopped"


async def test_door_events_verified_survives_a_restart(settings, world, clock, fake_cloud):
    garage = await started(make_garage(settings, world, clock, fake_cloud))
    await fake_cloud.on_push("Appliance.GarageDoor.State", {"state": [{"channel": 0, "open": 1}]})
    assert garage.activity(5)["door_events_verified"] is True
    await garage.shutdown()
    again = await started(make_garage(settings, world, clock, FakeCloud(world)))
    result = again.activity(5)
    assert result["door_events_verified"] is True
    assert "Do not conclude" not in result["note"]
    await again.shutdown()
