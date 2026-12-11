"""The departure sequence: the car starts only after the garage reports open."""

from __future__ import annotations

import pytest
from conftest import PRESET, UNCONFIRMED
from subaru_mcp_garage_meross.garage import CLOSE_GUARD_SECONDS, GARAGE_NOT_OPEN

from subaru_mcp import errors
from subaru_mcp.errors import CarError


async def test_opens_waits_then_starts_once(garage, opener, car, controls):
    result = await garage.leave(PRESET, car, controls)
    assert opener.calls[:2] == ["is_open", "open"]
    assert controls.starts == [PRESET]
    assert result["garage_door"] == "open"
    assert result["confirmed"] is True


async def test_door_already_open_starts_without_moving_it(garage, opener, car, controls):
    opener.state = True
    await garage.leave(PRESET, car, controls)
    assert "open" not in opener.calls
    assert controls.starts == [PRESET]


async def test_door_never_opens_car_not_started(garage, opener, car, controls):
    opener.opens_after = None
    with pytest.raises(CarError) as raised:
        await garage.leave(PRESET, car, controls)
    assert raised.value.code == GARAGE_NOT_OPEN
    assert "NOT started" in raised.value.message
    assert controls.starts == []
    # Polled for the whole timeout, not less.
    assert opener.calls.count("is_open") == 1 + 45 // 3 + 1


async def test_unknown_door_state_counts_as_not_open(garage, opener, car, controls):
    opener.state = None
    opener.opens_after = None
    with pytest.raises(CarError, match="NOT started"):
        await garage.leave(PRESET, car, controls)
    assert controls.starts == []


@pytest.mark.parametrize("error", [RuntimeError("cloud down"), TimeoutError()])
async def test_meross_error_car_not_started(garage, opener, car, controls, error):
    opener.error = error
    with pytest.raises(CarError) as raised:
        await garage.leave(PRESET, car, controls)
    assert raised.value.code == GARAGE_NOT_OPEN
    assert "cloud down" not in str(raised.value)  # no exception text reaches clients
    assert controls.starts == []


async def test_meross_error_mid_poll_car_not_started(garage, opener, car, controls):
    real_open = opener.open

    async def open_then_fail():
        await real_open()
        opener.error = ConnectionError("dropped")

    opener.open = open_then_fail
    with pytest.raises(CarError, match="NOT started"):
        await garage.leave(PRESET, car, controls)
    assert controls.starts == []


async def test_unknown_preset_does_nothing_at_all(garage, opener, car, controls):
    with pytest.raises(CarError) as raised:
        await garage.leave("Winter", car, controls)  # near match: never substituted
    assert raised.value.code == errors.INVALID_PRESET
    assert opener.calls == []
    assert controls.starts == []


async def test_preset_match_ignores_case(garage, car, controls):
    await garage.leave(PRESET.upper(), car, controls)
    assert controls.starts == [PRESET.upper()]  # core resolves the exact name


async def test_spent_command_budget_leaves_the_door_closed(garage, opener, car, controls):
    controls.next_allowed = "2026-12-11T07:30:00-05:00"
    with pytest.raises(CarError) as raised:
        await garage.leave(PRESET, car, controls)
    assert raised.value.code == errors.COMMAND_BUDGET
    assert opener.calls == []


async def test_unconfirmed_start_is_not_retried(garage, car, controls):
    controls.error = UNCONFIRMED
    with pytest.raises(CarError) as raised:
        await garage.leave(PRESET, car, controls)
    assert raised.value.code == errors.UNCONFIRMED
    assert raised.value.message.startswith("The garage door is open.")
    assert controls.starts == [PRESET]


async def test_close_refused_soon_after_a_start(garage, opener, car, controls, clock):
    await garage.leave(PRESET, car, controls)
    with pytest.raises(CarError, match="car_is_outside"):
        await garage.close()
    assert "close" not in opener.calls
    assert (await garage.close(car_is_outside=True))["garage_door"] == "closed"


async def test_close_refused_after_an_unconfirmed_start_too(garage, opener, car, controls):
    controls.error = UNCONFIRMED
    with pytest.raises(CarError):
        await garage.leave(PRESET, car, controls)
    with pytest.raises(CarError, match="car_is_outside"):
        await garage.close()


async def test_close_allowed_once_the_guard_expires(garage, opener, car, controls, clock):
    await garage.leave(PRESET, car, controls)
    clock.now += CLOSE_GUARD_SECONDS + 1
    assert (await garage.close())["confirmed"] is True


async def test_close_allowed_when_start_was_never_sent(garage, opener, car, controls):
    controls.error = CarError(errors.COMMAND_BUDGET, "spent")
    with pytest.raises(CarError):
        await garage.leave(PRESET, car, controls)
    assert (await garage.close())["confirmed"] is True


async def test_open_reports_unconfirmed_when_the_door_never_opens(garage, opener):
    opener.opens_after = None
    with pytest.raises(CarError) as raised:
        await garage.open()
    assert raised.value.code == errors.UNCONFIRMED


async def test_status_reports_unknown(garage, opener):
    opener.state = None
    assert await garage.status() == {"garage_door": "unknown"}
