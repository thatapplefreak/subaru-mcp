import stat
from datetime import timedelta

import pytest

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.wake import WakeBudget


def make(tmp_path, clock, cooldown_hours=2, cap=3) -> WakeBudget:
    return WakeBudget(
        tmp_path / "state" / "wake_log.json", timedelta(hours=cooldown_hours), cap, clock
    )


def test_first_wake_is_allowed_and_logged_privately(tmp_path, clock):
    budget = make(tmp_path, clock)
    budget.reserve()
    path = tmp_path / "state" / "wake_log.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert budget.summary()["wakes_in_last_24h"] == 1


def test_cooldown_blocks_then_releases(tmp_path, clock):
    budget = make(tmp_path, clock)
    budget.reserve()
    clock.advance(minutes=119)
    with pytest.raises(CarError) as raised:
        budget.reserve()
    assert raised.value.code == errors.WAKE_BUDGET
    assert "Next wake allowed at" in raised.value.message
    clock.advance(minutes=2)
    budget.reserve()


def test_daily_cap_uses_a_rolling_24_hours(tmp_path, clock):
    budget = make(tmp_path, clock, cooldown_hours=1, cap=2)
    budget.reserve()
    clock.advance(hours=2)
    budget.reserve()
    clock.advance(hours=2)
    with pytest.raises(CarError):
        budget.reserve()  # 2 wakes in the last 4 hours, cooldown already passed
    clock.advance(hours=20, minutes=1)  # the first wake is now over 24 hours old
    budget.reserve()


def test_budget_survives_a_restart(tmp_path, clock):
    make(tmp_path, clock).reserve()
    with pytest.raises(CarError):
        make(tmp_path, clock).reserve()


def test_blocked_attempts_are_not_charged(tmp_path, clock):
    budget = make(tmp_path, clock)
    budget.reserve()
    for _ in range(5):
        with pytest.raises(CarError):
            budget.reserve()
    assert budget.summary()["wakes_in_last_24h"] == 1


def test_cap_of_zero_disables_waking(tmp_path, clock):
    with pytest.raises(CarError) as raised:
        make(tmp_path, clock, cap=0).reserve()
    assert "disabled" in raised.value.message


def test_corrupt_log_fails_closed(tmp_path, clock):
    budget = make(tmp_path, clock)
    budget.reserve()
    (tmp_path / "state" / "wake_log.json").write_text("{not json")
    clock.advance(days=2)
    with pytest.raises(CarError) as raised:
        budget.reserve()
    assert raised.value.code == errors.WAKE_BUDGET
