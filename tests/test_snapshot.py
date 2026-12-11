"""The snapshot's focused views, without MySubaru."""

import pytest

from subaru_mcp import errors, snapshot
from subaru_mcp.errors import CarError

FULL = {
    "fuel": {"remaining_percent": 50.0},
    "odometer_miles": 1000,
    "tire_pressure_psi": None,
    "locks": None,
    "doors": {"hood": "CLOSED"},
    "location": {"valid": True},
    "data_freshness": {"age": "3 days ago"},
}


def test_a_view_carries_freshness():
    assert snapshot.view(FULL, "fuel") == {
        "fuel": {"remaining_percent": 50.0},
        "data_freshness": {"age": "3 days ago"},
    }


@pytest.mark.parametrize("name", ["tire_pressure", "lock_status"])
def test_a_view_of_something_the_car_does_not_report_is_unsupported(name):
    with pytest.raises(CarError) as raised:
        snapshot.view(FULL, name)
    assert raised.value.code == errors.UNSUPPORTED


def test_a_view_of_a_woken_snapshot_carries_the_wake_budget():
    woken = {**FULL, "wake_budget": {"wakes_in_last_24h": 1}}
    assert snapshot.view(woken, "location")["wake_budget"] == {"wakes_in_last_24h": 1}
