import stat
from datetime import timedelta

import pytest

from subaru_mcp import errors
from subaru_mcp.config import (
    Credentials,
    Settings,
    create_device_id,
    load_credentials,
    load_device_id,
)
from subaru_mcp.errors import CarError

from .conftest import FAKE_PASSWORD, FAKE_PIN, FAKE_USERNAME


def write_env_file(settings: Settings, body: str, mode: int = 0o600):
    settings.config_dir.mkdir(parents=True)
    path = settings.default_env_file
    path.write_text(body)
    path.chmod(mode)
    return path


def no_op(reference: str, token: str | None = None) -> str:
    raise AssertionError("op must not be called")


FAKE_OP_TOKEN = "ops_" + "x" * 40

VAULT = {
    "op://Automation/MySubaru/username": FAKE_USERNAME,
    "op://Automation/MySubaru/password": FAKE_PASSWORD,
    "op://Automation/MySubaru/pin": FAKE_PIN,
}
REFERENCES = (
    "SUBARU_USERNAME=op://Automation/MySubaru/username\n"
    "SUBARU_PASSWORD=op://Automation/MySubaru/password\n"
    "SUBARU_PIN=op://Automation/MySubaru/pin\n"
)


class FakeOp:
    """Stands in for `op read`, recording the token each call was given."""

    def __init__(self, vault=VAULT) -> None:
        self.vault = vault
        self.tokens: list[str | None] = []

    def __call__(self, reference: str, token: str | None = None) -> str:
        self.tokens.append(token)
        if reference not in self.vault:
            raise CarError(errors.AUTH_NOT_CONFIGURED, "The 1Password CLI could not read a secret.")
        return self.vault[reference]


def test_credentials_from_environment(settings):
    env = {
        "SUBARU_USERNAME": FAKE_USERNAME,
        "SUBARU_PASSWORD": FAKE_PASSWORD,
        "SUBARU_PIN": FAKE_PIN,
    }
    creds = load_credentials(settings, env, no_op)
    assert (creds.username, creds.password, creds.pin) == (FAKE_USERNAME, FAKE_PASSWORD, FAKE_PIN)


def test_credentials_never_appear_in_repr(credentials):
    assert repr(credentials) == "Credentials(***)"
    assert FAKE_PASSWORD not in str(credentials)


def test_op_references_are_resolved_with_op_read(settings):
    env = dict(line.split("=", 1) for line in REFERENCES.splitlines())
    creds = load_credentials(settings, env, FakeOp())
    assert creds == Credentials(FAKE_USERNAME, FAKE_PASSWORD, FAKE_PIN)


def test_service_account_token_and_references_from_the_env_file(settings):
    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN={FAKE_OP_TOKEN}\n{REFERENCES}")
    op = FakeOp()
    creds = load_credentials(settings, {}, op)
    assert creds == Credentials(FAKE_USERNAME, FAKE_PASSWORD, FAKE_PIN)
    assert op.tokens == [FAKE_OP_TOKEN] * 3


def test_service_account_token_in_the_environment_wins(settings):
    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN=ops_from_the_file_xxxxxxxx\n{REFERENCES}")
    op = FakeOp()
    load_credentials(settings, {"OP_SERVICE_ACCOUNT_TOKEN": FAKE_OP_TOKEN}, op)
    assert set(op.tokens) == {FAKE_OP_TOKEN}


def test_service_account_token_is_scrubbed_from_logs(settings):
    from subaru_mcp.redact import redact

    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN={FAKE_OP_TOKEN}\n{REFERENCES}")
    load_credentials(settings, {}, FakeOp())
    assert FAKE_OP_TOKEN not in redact(f"op failed while using {FAKE_OP_TOKEN}")


def test_unreadable_reference_names_the_variable_not_the_secret(settings):
    write_env_file(settings, f"OP_SERVICE_ACCOUNT_TOKEN={FAKE_OP_TOKEN}\n{REFERENCES}")
    vault = {key: value for key, value in VAULT.items() if not key.endswith("/pin")}
    with pytest.raises(CarError) as raised:
        load_credentials(settings, {}, FakeOp(vault))
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "SUBARU_PIN" in raised.value.message
    assert FAKE_OP_TOKEN not in str(raised.value)
    assert "No OP_SERVICE_ACCOUNT_TOKEN" not in raised.value.message


def test_missing_token_is_pointed_out(settings):
    write_env_file(settings, REFERENCES)
    with pytest.raises(CarError) as raised:
        load_credentials(settings, {}, FakeOp({}))
    assert "No OP_SERVICE_ACCOUNT_TOKEN is set" in raised.value.message


def test_op_gets_the_token_in_its_environment_not_argv(monkeypatch):
    from subaru_mcp import config

    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs["env"]
        return type("Done", (), {"returncode": 0, "stdout": "value", "stderr": ""})()

    monkeypatch.setattr(config.subprocess, "run", fake_run)
    assert config._op_read("op://Automation/MySubaru/pin", FAKE_OP_TOKEN) == "value"
    assert seen["argv"] == ["op", "read", "--no-newline", "op://Automation/MySubaru/pin"]
    assert seen["env"]["OP_SERVICE_ACCOUNT_TOKEN"] == FAKE_OP_TOKEN
    assert FAKE_OP_TOKEN not in " ".join(seen["argv"])


def test_env_file_fallback(settings):
    write_env_file(
        settings,
        f"# MySubaru\nSUBARU_USERNAME={FAKE_USERNAME}\n"
        f'export SUBARU_PASSWORD="{FAKE_PASSWORD}"\nSUBARU_PIN={FAKE_PIN}\nOTHER=ignored\n',
    )
    creds = load_credentials(settings, {}, no_op)
    assert creds == Credentials(FAKE_USERNAME, FAKE_PASSWORD, FAKE_PIN)


def test_environment_wins_over_env_file(settings):
    write_env_file(settings, "SUBARU_USERNAME=file@example.com\nSUBARU_PASSWORD=from-the-file\n")
    env = {"SUBARU_USERNAME": FAKE_USERNAME, "SUBARU_PASSWORD": FAKE_PASSWORD}
    assert load_credentials(settings, env, no_op).username == FAKE_USERNAME


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_env_file_readable_by_others_is_refused(settings, mode):
    write_env_file(
        settings, f"SUBARU_USERNAME={FAKE_USERNAME}\nSUBARU_PASSWORD={FAKE_PASSWORD}\n", mode
    )
    with pytest.raises(CarError) as raised:
        load_credentials(settings, {}, no_op)
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "chmod 600" in raised.value.message
    assert FAKE_PASSWORD not in str(raised.value)


def test_env_file_inside_a_git_repo_is_refused(settings, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    path = repo / "secrets.env"
    path.write_text(f"SUBARU_USERNAME={FAKE_USERNAME}\nSUBARU_PASSWORD={FAKE_PASSWORD}\n")
    path.chmod(0o600)
    with pytest.raises(CarError) as raised:
        load_credentials(settings, {"SUBARU_MCP_ENV_FILE": str(path)}, no_op)
    assert "git repository" in raised.value.message


def test_missing_credentials_is_a_clean_error(settings):
    with pytest.raises(CarError) as raised:
        load_credentials(settings, {}, no_op)
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert "SUBARU_USERNAME" in raised.value.message


def test_pin_is_optional_but_must_be_four_digits(settings):
    env = {"SUBARU_USERNAME": FAKE_USERNAME, "SUBARU_PASSWORD": FAKE_PASSWORD}
    assert load_credentials(settings, env, no_op).pin is None
    with pytest.raises(CarError) as raised:
        load_credentials(settings, {**env, "SUBARU_PIN": "98765"}, no_op)
    assert "98765" not in str(raised.value)


def test_device_id_is_created_private_and_stable(settings):
    assert load_device_id(settings) is None
    device_id = create_device_id(settings)
    assert load_device_id(settings) == device_id
    assert stat.S_IMODE(settings.device_id_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(settings.state_dir.stat().st_mode) == 0o700


def test_device_id_readable_by_others_is_refused(settings):
    create_device_id(settings)
    settings.device_id_path.chmod(0o644)
    with pytest.raises(CarError):
        load_device_id(settings)


def test_settings_from_env_applies_defaults_and_floors():
    defaults = Settings.from_env({})
    assert defaults.wake_cooldown == timedelta(hours=2)
    assert defaults.wake_daily_cap == 3
    assert defaults.country == "USA"

    tuned = Settings.from_env(
        {
            "SUBARU_WAKE_COOLDOWN_MINUTES": "1",
            "SUBARU_WAKE_DAILY_CAP": "-4",
            "XDG_STATE_HOME": "/var/lib/x",
        }
    )
    assert tuned.wake_cooldown == timedelta(minutes=5)  # floored
    assert tuned.wake_daily_cap == 0
    assert str(tuned.device_id_path) == "/var/lib/x/subaru-mcp/device_id"
