import json
from datetime import datetime, timedelta

import pytest

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.garage.activity import ActivityLog
from subaru_mcp.garage.settings import (
    GarageSettings,
    load_device_record,
    load_meross_credentials,
    save_device_record,
)

from .garage_fakes import FAKE_EMAIL, FAKE_KEY, FAKE_MEROSS_PASSWORD, FAKE_UUID, Clock, record


def test_off_unless_the_literal_word_true(settings):
    assert GarageSettings.from_env(settings, {}) is None
    assert GarageSettings.from_env(settings, {"MEROSS_ENABLE": "yes"}) is None


def test_defaults(settings):
    garage = GarageSettings.from_env(settings, {"MEROSS_ENABLE": "true"})
    assert garage.enable_controls is False
    assert garage.command_cooldown == timedelta(seconds=20)
    assert garage.command_daily_cap == 30
    assert garage.activity_retention == timedelta(days=90)
    assert garage.state_dir == settings.state_dir


def test_controls_and_budgets_are_configurable(settings):
    garage = GarageSettings.from_env(
        settings,
        {
            "MEROSS_ENABLE": "true",
            "MEROSS_ENABLE_CONTROLS": "true",
            "MEROSS_COMMAND_COOLDOWN_SECONDS": "45",
            "MEROSS_COMMAND_DAILY_CAP": "5",
            "MEROSS_ACTIVITY_RETENTION_DAYS": "30",
        },
    )
    assert garage.enable_controls is True
    assert garage.command_cooldown == timedelta(seconds=45)
    assert garage.command_daily_cap == 5
    assert garage.activity_retention == timedelta(days=30)


def test_controls_flag_is_independent_of_subarus(settings):
    garage = GarageSettings.from_env(
        settings, {"MEROSS_ENABLE": "true", "SUBARU_ENABLE_CONTROLS": "true"}
    )
    assert garage.enable_controls is False


def test_cooldown_has_a_floor(settings):
    garage = GarageSettings.from_env(
        settings, {"MEROSS_ENABLE": "true", "MEROSS_COMMAND_COOLDOWN_SECONDS": "1"}
    )
    assert garage.command_cooldown == timedelta(seconds=10)


def test_credentials_resolve_1password_references(settings):
    vault = {
        "op://Automation/Meross/username": FAKE_EMAIL,
        "op://Automation/Meross/password": FAKE_MEROSS_PASSWORD,
    }
    env = {
        "MEROSS_EMAIL": "op://Automation/Meross/username",
        "MEROSS_PASSWORD": "op://Automation/Meross/password",
    }
    creds = load_meross_credentials(settings, env, lambda ref, token: vault[ref])
    assert (creds.email, creds.password) == (FAKE_EMAIL, FAKE_MEROSS_PASSWORD)
    assert FAKE_MEROSS_PASSWORD not in repr(creds)


def test_missing_credentials_are_auth_not_configured(settings):
    with pytest.raises(CarError) as caught:
        load_meross_credentials(settings, {"MEROSS_EMAIL": FAKE_EMAIL})
    assert caught.value.code == errors.AUTH_NOT_CONFIGURED
    assert "MEROSS_PASSWORD" in caught.value.message


def test_device_record_round_trip_is_private(settings):
    path = settings.state_dir / "meross_device.json"
    save_device_record(path, record())
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_device_record(path) == record()


def test_device_record_readable_by_others_is_refused(settings):
    path = settings.state_dir / "meross_device.json"
    save_device_record(path, record())
    path.chmod(0o644)
    with pytest.raises(CarError) as caught:
        load_device_record(path)
    assert "chmod 600" in caught.value.message


def test_corrupt_device_record_is_refused(settings):
    path = settings.state_dir / "meross_device.json"
    save_device_record(path, record())
    path.write_text(json.dumps({"uuid": FAKE_UUID}))
    with pytest.raises(CarError) as caught:
        load_device_record(path)
    assert "subaru-mcp-garage-setup" in caught.value.message
    assert FAKE_UUID not in caught.value.message


def test_missing_device_record_is_none(settings):
    assert load_device_record(settings.state_dir / "nothing.json") is None


def test_device_record_repr_hides_identifiers():
    text = repr(record())
    assert FAKE_UUID not in text and FAKE_KEY not in text


# --- activity log --------------------------------------------------------------------


def test_activity_is_newest_first_with_local_times(tmp_path):
    clock = Clock()
    log = ActivityLog(tmp_path / "a.jsonl", timedelta(days=90), clock)
    log.append("door_moved", door="open")
    clock.now += 10
    log.append("door_moved", door="closed")
    recent = log.recent(10)
    assert [e["door"] for e in recent] == ["closed", "open"]
    assert datetime.fromisoformat(recent[0]["at"]).tzinfo is not None
    assert "t" not in recent[0]
    assert log.recent(1)[0]["door"] == "closed"


def test_activity_prunes_past_retention(tmp_path):
    clock = Clock()
    log = ActivityLog(tmp_path / "a.jsonl", timedelta(days=1), clock)
    log.append("door_moved", door="open")
    clock.now += 2 * 86400
    log.append("door_moved", door="closed")
    assert [e["door"] for e in log.recent(10)] == ["closed"]
    log.prune()
    assert len(log.entries()) == 1
    assert (tmp_path / "a.jsonl").stat().st_mode & 0o777 == 0o600


def test_a_torn_line_is_skipped(tmp_path):
    log = ActivityLog(tmp_path / "a.jsonl", timedelta(days=1), Clock())
    log.append("door_moved", door="open")
    with (tmp_path / "a.jsonl").open("a") as handle:
        handle.write('{"t": 1, "event"')
    assert len(log.entries()) == 1


def test_saving_the_record_registers_every_identifier_for_scrubbing(settings):
    from subaru_mcp.redact import redact

    from .garage_fakes import FAKE_IP, FAKE_MAC, FAKE_USER_ID

    save_device_record(settings.state_dir / "meross_device.json", record())
    line = f"from /app/{FAKE_USER_ID}-x via mqtt-us.example.com {FAKE_IP} {FAKE_MAC} {FAKE_UUID}"
    scrubbed = redact(line)
    for value in (FAKE_USER_ID, "mqtt-us.example.com", FAKE_IP, FAKE_MAC, FAKE_UUID):
        assert value not in scrubbed
