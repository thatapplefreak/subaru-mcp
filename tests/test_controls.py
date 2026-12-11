"""Controls, against a fake controller only. Nothing here can reach a real car."""

from datetime import timedelta

import pytest
import subarulink
import subarulink.const as sc
from fastmcp import Client

from subaru_mcp import errors
from subaru_mcp.budget import Budget
from subaru_mcp.config import Settings
from subaru_mcp.controls import Controls
from subaru_mcp.credentials import Credentials
from subaru_mcp.errors import CarError
from subaru_mcp.redact import redact
from subaru_mcp.server import build_server
from subaru_mcp.session import MySubaruSession

from .conftest import FAKE_PASSWORD, FAKE_PIN, FAKE_USERNAME, FAKE_VIN

CONTROL_TOOLS = {
    "lock",
    "remote_start",
    "remote_stop",
    "horn",
    "lights",
    "save_climate_preset",
    "delete_climate_preset",
}


def make_controls(session, settings, clock, *, unlock=False, cooldown=30, cap=20) -> Controls:
    flagged = Settings(
        config_dir=settings.config_dir,
        state_dir=settings.state_dir,
        enable_controls=True,
        enable_unlock=unlock,
    )
    budget = Budget(
        flagged.command_log_path,
        timedelta(seconds=cooldown),
        cap,
        clock,
        noun="command",
        code=errors.COMMAND_BUDGET,
    )
    return Controls(session, flagged, budget, clock)


@pytest.fixture
def controls(car, registered, controller, clock, mysubaru) -> Controls:
    controller.controls_allowed = True
    return make_controls(mysubaru, registered, clock, unlock=True)


def sent(controller) -> list[str]:
    return [c for c in controller.calls if not c.startswith(("connect", "fetch", "list_"))]


# --- flags ---------------------------------------------------------------------------


def test_flags_default_off_and_need_the_literal_word_true():
    assert Settings.from_env({}).enable_controls is False
    for value in ("1", "yes", "on", "TRUE ", "enabled"):
        enabled = Settings.from_env({"SUBARU_ENABLE_CONTROLS": value}).enable_controls
        assert enabled is (value.strip().lower() == "true"), value
    assert Settings.from_env({"SUBARU_ENABLE_CONTROLS": "true"}).enable_unlock is False


def test_unlock_flag_alone_does_nothing():
    alone = Settings.from_env({"SUBARU_ENABLE_UNLOCK": "true"})
    assert alone.enable_controls is False and alone.enable_unlock is False
    both = Settings.from_env({"SUBARU_ENABLE_CONTROLS": "true", "SUBARU_ENABLE_UNLOCK": "true"})
    assert both.enable_controls is True and both.enable_unlock is True


async def test_default_server_has_no_control_tools(car):
    async with Client(build_server(car)) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names.isdisjoint(CONTROL_TOOLS | {"unlock"})


async def test_enabled_server_adds_controls_marked_destructive(car, registered, clock, mysubaru):
    server = build_server(car, make_controls(mysubaru, registered, clock))
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert CONTROL_TOOLS <= set(tools)
    assert "unlock" not in tools  # needs its own flag
    for name in CONTROL_TOOLS:
        assert tools[name].annotations.destructive_hint is True, name
        assert tools[name].annotations.read_only_hint is False, name
    assert not any(word in name for name in tools for word in ("execute", "raw", "request"))


async def test_unlock_tool_appears_only_with_its_flag(car, registered, clock, mysubaru):
    server = build_server(car, make_controls(mysubaru, registered, clock, unlock=True))
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert tools["unlock"].annotations.destructive_hint is True
    assert tools["unlock"].input_schema["properties"]["door"]["enum"] == [
        "all",
        "driver",
        "tailgate",
    ]


async def test_unlock_refuses_even_if_called_directly_without_the_flag(
    car,
    registered,
    controller,
    clock,
    mysubaru,
):
    controller.controls_allowed = True
    locked_down = make_controls(mysubaru, registered, clock, unlock=False)
    with pytest.raises(CarError) as raised:
        await locked_down.unlock()
    assert raised.value.code == errors.UNSUPPORTED
    assert sent(controller) == []


# --- commands ------------------------------------------------------------------------


async def test_lock_reports_success_only_when_confirmed(controls, controller):
    result = await controls.lock()
    assert result["confirmed"] is True and result["command"] == "lock"
    assert sent(controller) == ["lock"]
    assert result["command_budget"]["commands_in_last_24h"] == 1


@pytest.mark.parametrize(
    ("door", "constant"),
    [("all", sc.ALL_DOORS), ("driver", sc.DRIVERS_DOOR), ("tailgate", sc.TAILGATE_DOOR)],
)
async def test_unlock_maps_the_door(controls, controller, door, constant):
    await controls.unlock(door)
    assert sent(controller) == [f"unlock:{constant}"]


async def test_unlock_rejects_an_unknown_door_without_sending(controls, controller):
    with pytest.raises(CarError) as raised:
        await controls.unlock("hood")
    assert raised.value.code == errors.INVALID_ARGUMENT
    assert sent(controller) == []


async def test_horn_and_lights_start_and_stop(controls, controller, clock):
    for action in (
        controls.horn(),
        controls.horn(stop=True),
        controls.lights(),
        controls.lights(stop=True),
    ):
        await action
        clock.advance(seconds=31)
    assert sent(controller) == ["horn", "horn_stop", "lights", "lights_stop"]


async def test_unconfirmed_is_not_reported_as_success_and_is_not_retried(controls, controller):
    controller.command_result = False
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.UNCONFIRMED
    assert sent(controller) == ["lock"]  # exactly one attempt


async def test_rejection_reason_is_passed_on_without_the_vin(controls, controller, clock):
    controller.command_error = subarulink.RemoteServiceFailure(
        "Remote service request completed but failed: NegativeAcknowledge:ignitionIsOn"
    )
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert "NegativeAcknowledge:ignitionIsOn" in raised.value.message

    clock.advance(seconds=31)
    request_id = f"{FAKE_VIN}_1770841492414_22_@NGTP"
    controller.command_error = subarulink.RemoteServiceFailure(
        f"Remote service request completion message never received: {request_id}"
    )
    with pytest.raises(CarError) as raised:
        await controls.remote_stop()
    assert raised.value.code == errors.UNCONFIRMED
    assert FAKE_VIN not in str(raised.value)
    assert "Subaru's reason" not in raised.value.message


def test_vin_inside_a_service_request_id_is_scrubbed_from_logs():
    line = f"Remote service request failed: {FAKE_VIN}_1770841492414_22_@NGTP Error: x"
    assert FAKE_VIN not in redact(line)


async def test_commands_need_remote_services_a_pin_and_no_pin_lockout(
    car,
    registered,
    controller,
    session,
    clock,
    mysubaru,
):
    controller.controls_allowed = True
    controls = make_controls(mysubaru, registered, clock)

    controller.remote = False
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.UNSUPPORTED
    controller.remote = True

    controller.invalid_pin_entered = lambda: True
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.PIN_INVALID
    assert sent(controller) == []
    assert controls.budget()["commands_in_last_24h"] == 0


async def test_commands_without_a_pin_are_refused(registered, controller, session, clock):
    controller.controls_allowed = True
    no_pin = MySubaruSession(
        registered,
        credentials_loader=lambda _: Credentials(FAKE_USERNAME, FAKE_PASSWORD, None),
        controller_factory=lambda *a, **k: controller,
        http_factory=lambda: session,
        clock=clock,
    )
    with pytest.raises(CarError) as raised:
        await make_controls(no_pin, registered, clock).lock()
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert sent(controller) == []


async def test_wrong_pin_from_subaru_becomes_pin_invalid(controls, controller):
    controller.command_error = subarulink.InvalidPIN(f"Invalid PIN! {{'pin': '{FAKE_PIN}'}}")
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.PIN_INVALID
    assert FAKE_PIN not in str(raised.value)


async def test_command_budget_has_a_cooldown_and_a_daily_cap(
    car, registered, controller, clock, mysubaru
):
    controller.controls_allowed = True
    controls = make_controls(mysubaru, registered, clock, cooldown=30, cap=2)
    await controls.lock()
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.COMMAND_BUDGET
    clock.advance(seconds=31)
    await controls.lock()
    clock.advance(hours=1)
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.COMMAND_BUDGET
    assert sent(controller) == ["lock", "lock"]


async def test_commands_do_not_spend_the_wake_budget(controls, car):
    await controls.lock()
    assert car.wake_budget()["wakes_in_last_24h"] == 0


# --- remote start ----------------------------------------------------------------------


async def test_remote_start_matches_the_preset_name_ignoring_case(controls, controller):
    result = await controls.remote_start("  winter MORNING ")
    assert result["preset"] == "Winter Morning"
    assert sent(controller) == ["remote_start:Winter Morning"]  # the real name is what is sent


@pytest.mark.parametrize("name", ["Winter", "Winter Mornin", "Full Heat ECO", "", "heat"])
async def test_remote_start_never_substitutes_a_near_match(controls, controller, name):
    with pytest.raises(CarError) as raised:
        await controls.remote_start(name)
    assert raised.value.code == errors.INVALID_PRESET
    assert '"Full Heat"' in raised.value.message and '"Winter Morning"' in raised.value.message
    assert "Nothing was sent" in raised.value.message
    assert sent(controller) == []
    assert controls.budget()["commands_in_last_24h"] == 0


async def test_remote_start_failure_says_it_may_have_started(controls, controller):
    controller.command_error = subarulink.RemoteServiceFailure(
        "Remote service request completed but failed: TimeframePassed:null"
    )
    with pytest.raises(CarError) as raised:
        await controls.remote_start("Full Heat")
    assert raised.value.code == errors.UNCONFIRMED
    assert "the engine starts even when" in raised.value.message
    assert "Do not send it again" in raised.value.message
    assert sent(controller) == ["remote_start:Full Heat"]


async def test_remote_start_after_hours_idle_logs_in_again_first(controls, controller, clock):
    """The 2026-12-08 failure: the session was 289 minutes old and remote start's
    first request went out on it unchecked."""
    await controls.remote_start("Full Heat")
    clock.advance(minutes=289)
    result = await controls.remote_start("Full Heat")
    assert result["confirmed"] is True
    assert controller._connection.resets == 1
    assert sent(controller) == ["remote_start:Full Heat", "remote_start:Full Heat"]


async def test_a_refused_login_sends_no_command_and_spends_no_budget(controls, controller, clock):
    await controls.lock()
    controller._connection.valid = False
    clock.advance(minutes=289)
    with pytest.raises(CarError) as raised:
        await controls.remote_start("Full Heat")
    assert raised.value.code == errors.SERVICE_UNAVAILABLE
    assert sent(controller) == ["lock"]
    assert controls.budget()["commands_in_last_24h"] == 1


@pytest.mark.parametrize("command", ["lock", "remote_start", "remote_stop"])
async def test_a_mysubaru_error_part_way_through_a_command_is_unconfirmed(
    controls, controller, command
):
    """Whether the car acted is unknown, so it must not look like a failure to retry."""
    controller.command_error = subarulink.SubaruException(
        f"HTTP 500: {{'vin': '{FAKE_VIN}', 'pin': '{FAKE_PIN}'}}"
    )
    with pytest.raises(CarError) as raised:
        if command == "remote_start":
            await controls.remote_start("Full Heat")
        else:
            await getattr(controls, command)()
    assert raised.value.code == errors.UNCONFIRMED
    assert "MySubaru returned an error" in raised.value.message
    assert FAKE_VIN not in raised.value.message and FAKE_PIN not in raised.value.message
    assert controls.budget()["commands_in_last_24h"] == 1  # charged: it may have gone out


async def test_a_command_after_a_mysubaru_error_starts_on_a_new_login(controls, controller, clock):
    controller.command_error = subarulink.SubaruException("HTTP 500: error")
    with pytest.raises(CarError):
        await controls.lock()
    controller.command_error = None
    clock.advance(seconds=31)  # past the command cooldown, well inside the session age
    await controls.lock()
    assert controller._connection.resets == 1


async def test_remote_start_unsupported_without_the_feature(controls, controller):
    controller.res = False
    with pytest.raises(CarError) as raised:
        await controls.remote_start("Full Heat")
    assert raised.value.code == errors.UNSUPPORTED
    assert sent(controller) == []


# --- climate presets -------------------------------------------------------------------


async def test_save_preset_appends_to_the_existing_user_presets(controls, controller):
    result = await controls.save_climate_preset(
        "Summer", 68, fan_speed="high", air_conditioning=True, driver_seat_heat="low"
    )
    assert result == {"saved": "Summer", "replaced_existing": False}
    names = [p[sc.PRESET_NAME] for p in controller.saved_presets]
    assert names == ["Winter Morning", "Summer"]
    new = controller.saved_presets[-1]
    assert new[sc.TEMP_F] == "68" and new[sc.RUNTIME] == "10"
    assert new[sc.FAN_SPEED] == sc.FAN_SPEED_HI and new[sc.REAR_AC] == "true"
    assert new[sc.HEAT_SEAT_LEFT] == sc.HEAT_SEAT_LOW
    # every value must be one subarulink's own validator accepts
    for key, value in new.items():
        assert key == sc.PRESET_NAME or value in sc.VALID_CLIMATE_OPTIONS[key], key


async def test_save_preset_replaces_one_with_the_same_name(controls, controller):
    result = await controls.save_climate_preset("winter morning", 75)
    assert result["replaced_existing"] is True
    assert [p[sc.PRESET_NAME] for p in controller.saved_presets] == ["winter morning"]


async def test_save_preset_validates_before_sending(controls, controller):
    with pytest.raises(CarError) as raised:
        await controls.save_climate_preset("x" * 31, 90, run_time_minutes=15, air_mode="turbo")
    assert raised.value.code == errors.INVALID_ARGUMENT
    for expected in ("name", "temperature_f", "run_time_minutes", "air_mode"):
        assert expected in raised.value.message
    assert sent(controller) == []


async def test_save_preset_cannot_shadow_a_built_in_or_exceed_four(controls, controller):
    with pytest.raises(CarError) as raised:
        await controls.save_climate_preset("full heat", 80)
    assert "built-in" in raised.value.message

    for index in range(3):
        controller.info[sc.VEHICLE_CLIMATE].append(
            {sc.PRESET_NAME: f"Extra {index}", sc.PRESET_TYPE: sc.PRESET_TYPE_USER}
        )
    with pytest.raises(CarError) as raised:
        await controls.save_climate_preset("Fifth", 70)
    assert "4 user presets" in raised.value.message
    assert sent(controller) == []


async def test_presets_subarulink_cannot_revalidate_give_a_clear_error(controls, controller):
    controller.command_error = subarulink.SubaruException(
        "Invalid value for heatedSeatFrontLeft: high_cool"
    )
    with pytest.raises(CarError) as raised:
        await controls.save_climate_preset("Summer", 68)
    assert raised.value.code == errors.UNSUPPORTED
    assert "MySubaru app" in raised.value.message


async def test_delete_preset_needs_an_exact_user_preset_name(controls, controller):
    controller.info[sc.VEHICLE_CLIMATE].append(
        {sc.PRESET_NAME: "Summer", sc.PRESET_TYPE: sc.PRESET_TYPE_USER}
    )
    for name in ("Full Heat", "Summ", "nope"):  # built-in, partial, missing
        with pytest.raises(CarError) as raised:
            await controls.delete_climate_preset(name)
        assert raised.value.code == errors.INVALID_PRESET
    assert sent(controller) == []
    assert await controls.delete_climate_preset("summer") == {"deleted": "Summer"}
    assert sent(controller) == ["delete_climate_preset_by_name:Summer"]


async def test_deleting_the_last_user_preset_is_refused(controls, controller):
    with pytest.raises(CarError) as raised:
        await controls.delete_climate_preset("Winter Morning")
    assert raised.value.code == errors.UNSUPPORTED
    assert sent(controller) == []


async def test_preset_edits_do_not_spend_the_command_budget(controls):
    await controls.save_climate_preset("Summer", 68)
    assert controls.budget()["commands_in_last_24h"] == 0


# --- through the MCP server ----------------------------------------------------------------


async def test_control_tools_end_to_end_with_clean_errors(
    car, registered, controller, clock, mysubaru
):
    controller.controls_allowed = True
    server = build_server(car, make_controls(mysubaru, registered, clock, unlock=True))
    async with Client(server) as client:
        ok = await client.call_tool("lock", {}, raise_on_error=False)
        assert not ok.is_error and ok.data["confirmed"] is True

        clock.advance(seconds=31)
        bad = await client.call_tool(
            "remote_start", {"preset_name": "Toasty"}, raise_on_error=False
        )
        assert bad.is_error and bad.content[0].text.startswith("[INVALID_PRESET]")

        invalid = await client.call_tool("unlock", {"door": "sunroof"}, raise_on_error=False)
        assert invalid.is_error  # rejected by the schema before reaching the car

        hot = await client.call_tool(
            "save_climate_preset", {"name": "Hot", "temperature_f": 99}, raise_on_error=False
        )
        assert hot.is_error
    assert sent(controller) == ["lock"]
    for result in (ok, bad):
        assert FAKE_VIN not in str(result.content) + str(result.structured_content)


async def test_a_command_subaru_refuses_before_sending_gets_its_budget_back(controls, controller):
    controller.command_error = subarulink.VehicleNotSupported("no plan for it")
    with pytest.raises(CarError) as raised:
        await controls.lock()
    assert raised.value.code == errors.UNSUPPORTED
    assert controls.budget()["commands_in_last_24h"] == 0


@pytest.mark.parametrize(
    "error",
    [
        subarulink.InvalidPIN("Invalid PIN! during polling"),
        subarulink.InvalidCredentials("2FA authentication required: DEVICE_NOT_AUTHENTICATED"),
    ],
)
async def test_errors_subarulink_can_raise_after_sending_keep_the_charge(
    controls, controller, error
):
    """subarulink raises these while polling a command MySubaru already accepted."""
    controller.command_error = error
    with pytest.raises(CarError):
        await controls.lock()
    assert controls.budget()["commands_in_last_24h"] == 1
