import stat
from datetime import timedelta

import pytest

from subaru_mcp import errors
from subaru_mcp.budget import Budget
from subaru_mcp.errors import CarError


def charge(budget: Budget) -> None:
    with budget.charge():
        pass


def make(tmp_path, clock, cooldown_hours=2, cap=3) -> Budget:
    return Budget(tmp_path / "state" / "wake_log.json", timedelta(hours=cooldown_hours), cap, clock)


def test_first_wake_is_allowed_and_logged_privately(tmp_path, clock):
    budget = make(tmp_path, clock)
    charge(budget)
    path = tmp_path / "state" / "wake_log.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert budget.summary()["wakes_in_last_24h"] == 1


def test_cooldown_blocks_then_releases(tmp_path, clock):
    budget = make(tmp_path, clock)
    charge(budget)
    clock.advance(minutes=119)
    with pytest.raises(CarError) as raised:
        charge(budget)
    assert raised.value.code == errors.WAKE_BUDGET
    assert "Next wake allowed at" in raised.value.message
    clock.advance(minutes=2)
    charge(budget)


def test_daily_cap_uses_a_rolling_24_hours(tmp_path, clock):
    budget = make(tmp_path, clock, cooldown_hours=1, cap=2)
    charge(budget)
    clock.advance(hours=2)
    charge(budget)
    clock.advance(hours=2)
    with pytest.raises(CarError):
        charge(budget)  # 2 wakes in the last 4 hours, cooldown already passed
    clock.advance(hours=20, minutes=1)  # the first wake is now over 24 hours old
    charge(budget)


def test_budget_survives_a_restart(tmp_path, clock):
    charge(make(tmp_path, clock))
    with pytest.raises(CarError):
        charge(make(tmp_path, clock))


def test_blocked_attempts_are_not_charged(tmp_path, clock):
    budget = make(tmp_path, clock)
    charge(budget)
    for _ in range(5):
        with pytest.raises(CarError):
            charge(budget)
    assert budget.summary()["wakes_in_last_24h"] == 1


def test_cap_of_zero_disables_waking(tmp_path, clock):
    with pytest.raises(CarError) as raised:
        charge(make(tmp_path, clock, cap=0))
    assert "disabled" in raised.value.message


def test_corrupt_log_fails_closed(tmp_path, clock):
    budget = make(tmp_path, clock)
    charge(budget)
    (tmp_path / "state" / "wake_log.json").write_text("{not json")
    clock.advance(days=2)
    with pytest.raises(CarError) as raised:
        charge(budget)
    assert raised.value.code == errors.WAKE_BUDGET


class NeverLeft(Exception):
    pass


def test_a_request_that_provably_never_left_is_refunded(tmp_path, clock):
    budget = make(tmp_path, clock)
    with pytest.raises(NeverLeft), budget.charge(refund_on=(NeverLeft,)):
        raise NeverLeft
    assert budget.summary()["wakes_in_last_24h"] == 0
    charge(budget)  # the cooldown did not start either


def test_any_other_failure_keeps_the_charge(tmp_path, clock):
    budget = make(tmp_path, clock)
    with pytest.raises(TimeoutError), budget.charge(refund_on=(NeverLeft,)):
        raise TimeoutError
    assert budget.summary()["wakes_in_last_24h"] == 1


def test_a_spent_budget_refuses_before_the_block_runs(tmp_path, clock):
    budget = make(tmp_path, clock)
    charge(budget)
    ran = False
    with pytest.raises(CarError):
        with budget.charge():
            ran = True
    assert ran is False


def test_a_log_others_can_read_blocks_the_budget(tmp_path, clock):
    budget = make(tmp_path, clock)
    charge(budget)
    (tmp_path / "state" / "wake_log.json").chmod(0o644)
    with pytest.raises(CarError) as raised:
        budget.summary()
    assert raised.value.code == errors.WAKE_BUDGET
    assert "chmod 600" in raised.value.message
