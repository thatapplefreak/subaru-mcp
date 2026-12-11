import json

import pytest
import subarulink
import subarulink.const as sc

from subaru_mcp import errors
from subaru_mcp.car import Car
from subaru_mcp.errors import CarError
from subaru_mcp.session import MySubaruSession
from subaru_mcp.snapshot import humanize_age

from .conftest import FAKE_PASSWORD, FAKE_PIN, FAKE_USERNAME, FAKE_VIN


def leaks(value) -> list[str]:
    text = json.dumps(value, default=str)
    return [s for s in (FAKE_VIN, FAKE_PASSWORD, FAKE_USERNAME, FAKE_PIN) if s in text]


async def test_status_reads_cached_data_without_waking(car, controller):
    snapshot = await car.status()
    assert controller.calls == ["connect", "fetch:force=False"]
    assert snapshot["vehicle"] == {
        "model_year": "2026",
        "model": "Outback",
        "telematics_generation": "g4",
    }
    assert snapshot["odometer_miles"] == 4321
    assert snapshot["fuel"] == {
        "remaining_percent": 62.0,
        "range_miles": 310.0,
        "average_mpg": 27.4,
    }
    assert snapshot["locks"]["all_locked"] is True
    assert snapshot["location"]["latitude"] == 39.9440
    assert snapshot["location"]["valid"] is True
    assert snapshot["location"]["reported_at"].startswith("2026-12-0")
    assert snapshot["warning_lights"] == {
        "any_active": True,
        "active": [{"code": "TPMS_MIL", "name": "Tire pressure"}],
        "systems_monitored": 3,
    }


async def test_fuel_level_prefers_vehicle_status_over_the_stale_condition_reply(car, controller):
    assert (await car.status())["fuel"]["remaining_percent"] == 62.0  # as parsed by subarulink
    controller.raw["vehicleStatus"] = {"data": {"remainingFuelPercent": 58}}
    assert (await car.status())["fuel"]["remaining_percent"] == 58.0
    controller.raw["vehicleStatus"] = {"data": {"remainingFuelPercent": None}}
    assert (await car.status())["fuel"]["remaining_percent"] == 62.0


async def test_closed_windows_read_closed(car):
    windows = (await car.status())["windows"]
    assert windows == {"front_left": "CLOSED", "front_right": "CLOSED"}


async def test_status_says_how_old_the_data_is(car):
    freshness = (await car.status())["data_freshness"]
    assert freshness["age"] == "3 days ago"
    assert freshness["car_last_reported_at"] is not None
    assert "not woken" in freshness["source"]
    assert freshness["car_last_woken_by_this_server_at"] is None


async def test_unknown_tire_reading_is_none_not_zero(car):
    tires = (await car.status())["tire_pressure_psi"]
    assert tires["front_left"] == 35.1
    assert tires["rear_right"] is None
    assert tires["recommended_front"] == 35


async def test_results_never_contain_vin_or_secrets(car):
    assert leaks(await car.status()) == []
    assert leaks(await car.climate_presets()) == []
    assert leaks(await car.refresh()) == []


async def test_controller_gets_credentials_positionally_and_one_session(car, controller, session):
    await car.status()
    await car.status()
    assert controller.calls.count("connect") == 1
    assert controller.init_args[1:5] == (FAKE_USERNAME, FAKE_PASSWORD, 1700000000, FAKE_PIN)
    await car.close()
    assert session.closed


async def test_unlocked_door_and_unknown_lock(car, controller):
    controller.info[sc.VEHICLE_STATUS][sc.LOCK_REAR_LEFT_STATUS] = sc.LOCK_UNLOCKED
    assert (await car.status())["locks"]["all_locked"] is False
    controller.info[sc.VEHICLE_STATUS][sc.LOCK_REAR_LEFT_STATUS] = sc.LOCK_UNKNOWN
    assert (await car.status())["locks"]["all_locked"] is None


async def test_capabilities_missing_from_the_vehicle_become_none(car, controller):
    controller.tpms = False
    controller.locks = False
    snapshot = await car.status()
    assert snapshot["tire_pressure_psi"] is None
    assert snapshot["locks"] is None


async def test_climate_presets_lists_exact_names(car):
    presets = await car.climate_presets()
    assert [preset["name"] for preset in presets] == ["Full Heat", "Winter Morning"]
    assert presets[1]["type"] == "userPreset"


async def test_climate_presets_unsupported_without_remote_start(car, controller):
    controller.res = False
    with pytest.raises(CarError) as raised:
        await car.climate_presets()
    assert raised.value.code == errors.UNSUPPORTED


# --- connection failures -------------------------------------------------------


async def test_no_device_id_means_run_the_login_script(settings, credentials, controller, session):
    car = Car(
        MySubaruSession(
            settings,  # no device ID file
            credentials_loader=lambda _: credentials,
            controller_factory=lambda *a, **k: controller,
            http_factory=lambda: session,
        ),
        settings,
    )
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.DEVICE_2FA_REQUIRED
    assert "subaru-mcp-login" in raised.value.message
    assert controller.calls == []  # never contacted Subaru


async def test_unregistered_device_is_rejected_and_session_closed(car, controller, session):
    controller.registered = False
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.DEVICE_2FA_REQUIRED
    assert session.closed
    assert "submit_auth_code" not in controller.calls  # 2FA never happens in a tool call


async def test_bad_password_is_latched_to_protect_the_account(car, controller):
    controller.connect_error = subarulink.InvalidCredentials("InvalidCredentials")
    for _ in range(3):
        with pytest.raises(CarError) as raised:
            await car.status()
        assert raised.value.code == errors.AUTH_FAILURE
    assert controller.calls.count("connect") == 1


# --- session renewal -------------------------------------------------------------
# MySubaru drops an unused session well before subarulink's four-hour re-login, and
# subarulink's own session check cannot recover an expired one. On 2026-12-08 that
# failed a scheduled remote start. So every operation starts on a recent login.


async def test_a_recent_session_is_reused(car, controller, clock):
    await car.status()
    clock.advance(minutes=4)
    await car.status()
    assert controller._connection.resets == 0


async def test_an_old_session_is_dropped_and_logged_in_again_before_a_read(car, controller, clock):
    await car.status()
    clock.advance(minutes=6)
    await car.status()
    connection = controller._connection
    assert connection.resets == 1
    assert connection.validated == [FAKE_VIN]
    assert controller.calls.count("connect") == 1  # renewed, not reconnected from scratch


async def test_each_renewal_is_good_for_a_few_minutes_only(car, controller, clock):
    await car.status()
    for _ in range(3):
        clock.advance(minutes=6)
        await car.status()
    assert controller._connection.resets == 3


async def test_a_failed_call_makes_the_next_one_log_in_again(car, controller, clock):
    await car.status()
    controller.fetch_error = subarulink.SubaruException("HTTP 500: <html>error</html>")
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.SERVICE_UNAVAILABLE
    assert controller._connection.resets == 0

    controller.fetch_error = None
    clock.advance(seconds=5)  # far too soon for the age rule alone
    await car.status()
    assert controller._connection.resets == 1


async def test_a_refused_renewal_stops_before_any_request(car, controller, clock):
    await car.status()
    fetches = controller.calls.count("fetch:force=False")
    controller._connection.valid = False
    clock.advance(minutes=6)
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.SERVICE_UNAVAILABLE
    assert "Nothing was sent" in raised.value.message
    assert controller.calls.count("fetch:force=False") == fetches


async def test_a_password_rejected_during_renewal_is_never_tried_again(car, controller, clock):
    await car.status()
    controller._connection.validate_error = subarulink.InvalidCredentials("InvalidCredentials")
    for _ in range(3):
        clock.advance(minutes=6)
        with pytest.raises(CarError) as raised:
            await car.status()
        assert raised.value.code == errors.AUTH_FAILURE
    assert len(controller._connection.validated) == 1  # one login attempt, then latched


async def test_transient_login_failure_backs_off_then_retries(car, controller, clock):
    controller.connect_error = subarulink.SubaruException("HTTP 503: " + FAKE_VIN)
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.SERVICE_UNAVAILABLE
    assert FAKE_VIN not in str(raised.value)

    controller.connect_error = None
    with pytest.raises(CarError):
        await car.status()  # still inside the back-off window
    assert controller.calls.count("connect") == 1
    clock.advance(minutes=2)
    assert (await car.status())["odometer_miles"] == 4321


async def test_more_than_one_vehicle_is_refused(car, controller):
    controller.vins = [FAKE_VIN, "JF2SKAEC5KH400002"]
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.VEHICLE_UNAVAILABLE
    assert leaks(str(raised.value)) == []


async def test_upstream_error_text_is_never_forwarded(car, controller):
    controller.fetch_error = subarulink.SubaruException(
        f"Unhandled API error: x - {{'vin': '{FAKE_VIN}', 'pin': '{FAKE_PIN}'}}"
    )
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.SERVICE_UNAVAILABLE
    assert leaks(str(raised.value)) == []
    assert raised.value.__cause__ is None


async def test_unparseable_reply_returns_what_was_parsed_and_says_so(car, controller):
    # e.g. a g4 response missing a field subarulink indexes directly
    controller.fetch_error = KeyError("remainingFuelPercent")
    snapshot = await car.status()
    assert snapshot["odometer_miles"] == 4321
    assert "partial" in snapshot["data_freshness"]


async def test_empty_status_is_no_data(car, controller):
    controller.info[sc.VEHICLE_STATUS] = {}
    with pytest.raises(CarError) as raised:
        await car.status()
    assert raised.value.code == errors.NO_DATA


# --- waking the car --------------------------------------------------------------


async def test_refresh_wakes_once_then_reads_fresh_data(car, controller):
    snapshot = await car.refresh()
    assert controller.calls == ["connect", "update:force=True", "fetch:force=True"]
    assert "woken" in snapshot["data_freshness"]["source"]
    assert snapshot["wake_budget"]["wakes_in_last_24h"] == 1


async def test_second_refresh_is_blocked_by_the_budget(car, controller):
    await car.refresh()
    with pytest.raises(CarError) as raised:
        await car.refresh()
    assert raised.value.code == errors.WAKE_BUDGET
    assert controller.calls.count("update:force=True") == 1


async def test_refresh_not_confirmed_is_reported_as_failure_and_still_charged(car, controller):
    controller.update_result = False
    with pytest.raises(CarError) as raised:
        await car.refresh()
    assert raised.value.code == errors.VEHICLE_UNAVAILABLE
    assert car.wake_budget()["wakes_in_last_24h"] == 1


async def test_refresh_unsupported_without_remote_services(car, controller):
    controller.remote = False
    with pytest.raises(CarError) as raised:
        await car.refresh()
    assert raised.value.code == errors.UNSUPPORTED
    assert "update:force=True" not in controller.calls
    assert car.wake_budget()["wakes_in_last_24h"] == 0


async def test_refresh_without_a_pin_never_contacts_the_car(registered, controller, session, clock):
    from subaru_mcp.credentials import Credentials

    car = Car(
        MySubaruSession(
            registered,
            credentials_loader=lambda _: Credentials(FAKE_USERNAME, FAKE_PASSWORD, None),
            controller_factory=lambda *a, **k: controller,
            http_factory=lambda: session,
            clock=clock,
        ),
        registered,
    )
    with pytest.raises(CarError) as raised:
        await car.refresh()
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "update:force=True" not in controller.calls
    assert (await car.status())["odometer_miles"] == 4321  # cached reads still work


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (30, "just now"),
        (60 * 5, "5 minutes ago"),
        (3600, "1 hour ago"),
        (86400 * 2.5, "2 days ago"),
    ],
)
def test_humanize_age(seconds, expected):
    assert humanize_age(seconds) == expected


# --- the session's error rule, for any operation ---------------------------------
# An operation may turn a MySubaru failure into its own CarError. The session must
# still see the cause and not reuse itself; only refusals with no cause leave it be.


async def test_an_operation_that_wraps_a_mysubaru_failure_still_drops_the_session(
    car,
    controller,
    clock,
    mysubaru,
):
    await car.status()

    async def wraps(link):
        try:
            raise subarulink.SubaruException("HTTP 500: " + FAKE_VIN)
        except subarulink.SubaruException:
            raise CarError(errors.UNCONFIRMED, "wrapped") from None

    with pytest.raises(CarError) as raised:
        await mysubaru.run(wraps)
    assert raised.value.code == errors.UNCONFIRMED
    clock.advance(seconds=5)
    await car.status()
    assert controller._connection.resets == 1


async def test_a_refusal_with_no_cause_keeps_the_session(car, controller, clock, mysubaru):
    await car.status()

    async def refuses(link):
        raise CarError(errors.INVALID_ARGUMENT, "no")

    with pytest.raises(CarError):
        await mysubaru.run(refuses)
    clock.advance(seconds=5)
    await car.status()
    assert controller._connection.resets == 0
