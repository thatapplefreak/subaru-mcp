"""The garage safety warning: when a remote start or a garage close could leave a
running engine in a closed garage, the result says so. Nothing is ever blocked."""

import asyncio

import pytest

from subaru_mcp import errors, garage_safety
from subaru_mcp.errors import CarError
from subaru_mcp.garage_safety import GarageSafety

from .conftest import NOW, Clock
from .safety_fakes import AWAY, HOME, FakeCar, FakeDoor, snapshot


def safety(car=None, door=None, clock=None) -> GarageSafety:
    return GarageSafety(
        HOME, car or FakeCar(), door or FakeDoor(), clock=clock or Clock(NOW.timestamp())
    )


async def started() -> dict:
    return {"command": "remote_start", "confirmed": True}


async def test_remote_start_at_home_with_the_door_closed_warns():
    result = await safety().remote_start(started)
    assert result["confirmed"] is True
    assert "closed" in result["safety_warning"]


async def test_remote_start_away_from_home_does_not_warn():
    result = await safety(car=FakeCar(snapshot(position=AWAY))).remote_start(started)
    assert "safety_warning" not in result


async def test_remote_start_with_the_door_open_does_not_warn():
    result = await safety(door=FakeDoor("open")).remote_start(started)
    assert "safety_warning" not in result


@pytest.mark.parametrize("door", ["unknown", RuntimeError("opener unreachable")])
async def test_remote_start_at_home_with_the_door_unknown_warns(door):
    result = await safety(door=FakeDoor(door)).remote_start(started)
    assert "could not be read" in result["safety_warning"]


@pytest.mark.parametrize(
    "status",
    [snapshot(valid=False), snapshot(position=None), RuntimeError("MySubaru down")],
)
async def test_remote_start_with_the_car_position_unknown_warns(status):
    result = await safety(car=FakeCar(status)).remote_start(started)
    assert "location is unknown" in result["safety_warning"]


def failing(code: str):
    async def send() -> dict:
        raise CarError(code, "The car did not confirm `remote_start`.")

    return send


async def test_an_unconfirmed_start_carries_the_warning_in_its_error():
    with pytest.raises(CarError) as raised:
        await safety().remote_start(failing(errors.UNCONFIRMED))
    assert raised.value.code == errors.UNCONFIRMED
    assert raised.value.message.startswith("The car did not confirm")
    assert "garage door is closed" in raised.value.message


async def test_an_error_before_sending_is_passed_on_unchanged():
    with pytest.raises(CarError) as raised:
        await safety().remote_start(failing(errors.INVALID_PRESET))
    assert raised.value.message == "The car did not confirm `remote_start`."


async def test_a_slow_read_is_cut_off_and_counts_as_unknown(monkeypatch):
    monkeypatch.setattr(garage_safety, "CHECK_TIMEOUT", 0.01)

    class SlowDoor(FakeDoor):
        async def status(self) -> dict:
            await asyncio.sleep(5)
            return {"door": "open"}

    result = await safety(door=SlowDoor()).remote_start(started)
    assert "could not be read" in result["safety_warning"]


async def closed() -> dict:
    return {"command": "garage_close", "confirmed": True}


async def stopped() -> dict:
    return {"command": "remote_stop", "confirmed": True}


async def test_closing_with_nothing_running_does_not_warn():
    result = await safety().garage_close(closed)
    assert "safety_warning" not in result


async def test_closing_after_a_remote_start_through_this_server_warns(clock):
    guard = safety(clock=clock)
    await guard.remote_start(started)
    clock.advance(minutes=14)
    result = await guard.garage_close(closed)
    assert "engine may be running" in result["safety_warning"]


async def test_an_unconfirmed_start_also_counts(clock):
    guard = safety(clock=clock)
    with pytest.raises(CarError):
        await guard.remote_start(failing(errors.UNCONFIRMED))
    assert "safety_warning" in await guard.garage_close(closed)


async def test_a_start_that_was_never_sent_does_not_count(clock):
    guard = safety(clock=clock)
    with pytest.raises(CarError):
        await guard.remote_start(failing(errors.INVALID_PRESET))
    assert "safety_warning" not in await guard.garage_close(closed)


async def test_a_start_older_than_15_minutes_no_longer_counts(clock):
    guard = safety(clock=clock)
    await guard.remote_start(started)
    clock.advance(minutes=16)
    assert "safety_warning" not in await guard.garage_close(closed)


async def test_a_confirmed_remote_stop_ends_it(clock):
    guard = safety(clock=clock)
    await guard.remote_start(started)
    clock.advance(minutes=2)
    await guard.remote_stop(stopped)
    assert "safety_warning" not in await guard.garage_close(closed)


async def test_an_unconfirmed_remote_stop_does_not_end_it(clock):
    guard = safety(clock=clock)
    await guard.remote_start(started)
    with pytest.raises(CarError):
        await guard.remote_stop(failing(errors.UNCONFIRMED))
    assert "safety_warning" in await guard.garage_close(closed)


async def test_closing_away_from_home_does_not_warn(clock):
    guard = safety(car=FakeCar(snapshot(position=AWAY)), clock=clock)
    await guard.remote_start(started)
    assert "safety_warning" not in await guard.garage_close(closed)


def logged_start(minutes_ago: float, clock: Clock, status: str = "Failed") -> dict:
    """A Subaru activity-log entry, as `remote_activity` returns it after scrubbing."""
    when = int((clock() - minutes_ago * 60) * 1000)
    return {"startTime": when, "eventCreatedTime": when, "status": status}


async def test_a_recent_start_in_subarus_activity_log_warns(clock):
    car = FakeCar()
    car.activity_reply = {"by_service": {"Remote Engine Start": [logged_start(5, clock)]}}
    result = await safety(car=car, clock=clock).garage_close(closed)
    assert "activity log shows a remote start" in result["safety_warning"]


async def test_an_old_start_in_subarus_activity_log_does_not_warn(clock):
    car = FakeCar()
    car.activity_reply = {
        "by_service": {
            "Remote Engine Start": [logged_start(20, clock)],
            "Remote Door Lock": [logged_start(1, clock)],
        }
    }
    assert "safety_warning" not in await safety(car=car, clock=clock).garage_close(closed)


async def test_a_logged_start_before_a_confirmed_stop_does_not_warn(clock):
    car = FakeCar()
    car.activity_reply = {"by_service": {"Remote Engine Start": [logged_start(5, clock)]}}
    guard = safety(car=car, clock=clock)
    await guard.remote_stop(stopped)
    assert "safety_warning" not in await guard.garage_close(closed)


async def test_an_unreadable_activity_log_warns():
    car = FakeCar()
    car.activity_reply = RuntimeError("MySubaru down")
    result = await safety(car=car).garage_close(closed)
    assert "activity log could not be read" in result["safety_warning"]


@pytest.mark.parametrize("ignition", ["IGN-ON", "ENGINE_ON_REMOTE_START", "UNKNOWN"])
async def test_an_ignition_that_is_not_off_warns(ignition):
    result = await safety(car=FakeCar(snapshot(ignition=ignition))).garage_close(closed)
    assert f"ignition as {ignition}" in result["safety_warning"]


async def test_an_unreadable_car_warns_as_unknown_location_and_engine():
    result = await safety(car=FakeCar(RuntimeError("down"))).garage_close(closed)
    assert "location is unknown" in result["safety_warning"]
    assert "ignition state could not be read" in result["safety_warning"]


async def test_closing_when_the_door_was_already_closed_still_warns(clock):
    guard = safety(clock=clock)
    await guard.remote_start(started)

    async def already() -> dict:
        return {"command": "garage_close", "already": True, "sent": False}

    assert "safety_warning" in await guard.garage_close(already)


async def test_an_unconfirmed_close_carries_the_warning_in_its_error(clock):
    guard = safety(clock=clock)
    await guard.remote_start(started)
    with pytest.raises(CarError) as raised:
        await guard.garage_close(failing(errors.UNCONFIRMED))
    assert "engine may be running" in raised.value.message


# --- home.json -----------------------------------------------------------------------


def test_home_is_saved_privately_and_read_back(settings):
    garage_safety.save_home(settings.home_path, HOME)
    assert settings.home_path.stat().st_mode & 0o777 == 0o600
    assert garage_safety.load_home(settings.home_path) == HOME


def test_no_home_file_means_no_home(settings):
    assert garage_safety.load_home(settings.home_path) is None


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"latitude": 40.0, "longitude": -75.0}',
        '{"latitude": 91, "longitude": -75.0, "radius_m": 50}',
        '{"latitude": 40.0, "longitude": "west", "radius_m": 50}',
        '{"latitude": 40.0, "longitude": -75.0, "radius_m": 0}',
    ],
)
def test_a_broken_home_file_is_refused(settings, content):
    from subaru_mcp.private_files import write_private_file

    write_private_file(settings.home_path, content)
    with pytest.raises(CarError) as raised:
        garage_safety.load_home(settings.home_path)
    assert "subaru-mcp-set-home" in raised.value.message


def test_a_home_file_others_can_read_is_refused(settings):
    garage_safety.save_home(settings.home_path, HOME)
    settings.home_path.chmod(0o644)
    with pytest.raises(CarError):
        garage_safety.load_home(settings.home_path)


# --- the check never gets in the way ---------------------------------------------------


async def test_an_unexpected_activity_log_shape_still_closes_and_warns():
    car = FakeCar()
    car.activity_reply = {"by_service": ["not", "a", "dict"]}
    result = await safety(car=car).garage_close(closed)
    assert result["confirmed"] is True
    assert "could not be completed" in result["safety_warning"]


async def test_a_cancelled_start_counts_as_possibly_started(clock):
    guard = safety(clock=clock)

    async def cancelled() -> dict:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await guard.remote_start(cancelled)
    assert "this server sent a remote start" in (await guard.garage_close(closed))["safety_warning"]


async def test_a_slow_car_is_cut_off_as_a_whole(monkeypatch):
    monkeypatch.setattr(garage_safety, "CHECK_TIMEOUT", 0.01)

    class SlowCar(FakeCar):
        async def status(self) -> dict:
            await asyncio.sleep(5)
            return snapshot(position=AWAY)

    result = await safety(car=SlowCar()).garage_close(closed)
    assert "location is unknown" in result["safety_warning"]
    assert "activity log could not be read" in result["safety_warning"]
