"""subaru-mcp-set-home: records home from the car's cached position, after asking."""

import pytest

from subaru_mcp import garage_safety
from subaru_mcp.garage_safety import Home
from subaru_mcp.set_home import run_set_home

from .safety_fakes import FakeCar, snapshot


def scripted(*answers: str):
    replies = iter(answers)
    return lambda _prompt: next(replies)


async def run(settings, car, *answers):
    said: list[str] = []
    code = await run_set_home(settings, car, ask=scripted(*answers), say=said.append)
    return code, "\n".join(said)


async def test_saves_the_cached_position_as_home_after_confirmation(settings):
    car = FakeCar(snapshot(position=(41.5, -72.25)))
    code, said = await run(settings, car, "y")
    assert code == 0
    assert garage_safety.load_home(settings.home_path) == Home(41.5, -72.25, 50)
    assert "41.5" in said and str(settings.home_path) in said


@pytest.mark.parametrize("answer", ["n", "", "maybe"])
async def test_saves_nothing_unless_confirmed(settings, answer):
    code, said = await run(settings, FakeCar(), answer)
    assert code == 1
    assert not settings.home_path.exists()
    assert "Nothing was saved" in said


@pytest.mark.parametrize("status", [snapshot(valid=False), snapshot(position=None)])
async def test_refuses_an_invalid_position(settings, status):
    code, said = await run(settings, FakeCar(status))
    assert code == 1
    assert not settings.home_path.exists()
    assert "no valid position" in said


async def test_shows_the_distance_from_the_old_home_and_keeps_its_radius(settings):
    garage_safety.save_home(settings.home_path, Home(40.0, -75.0, 80))
    code, said = await run(settings, FakeCar(snapshot(position=(40.001, -75.0))), "yes")
    assert code == 0
    assert "111 m from the home recorded now" in said
    assert garage_safety.load_home(settings.home_path) == Home(40.001, -75.0, 80)


async def test_a_car_read_failure_is_reported_without_saving(settings):
    code, said = await run(settings, FakeCar(RuntimeError("down")))
    assert code == 1
    assert not settings.home_path.exists()
