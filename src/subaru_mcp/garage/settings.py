"""Garage settings, Meross credentials and the cached device record."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path

from subaru_mcp import errors
from subaru_mcp.config import (
    Settings,
    _flag,
    _int_setting,
    _op_read,
    _resolve_secrets,
    write_private_file,
)
from subaru_mcp.errors import CarError
from subaru_mcp.redact import register_secret

ENV_EMAIL = "MEROSS_EMAIL"
ENV_PASSWORD = "MEROSS_PASSWORD"  # noqa: S105 (variable name, not a secret)
SECRET_KEYS = (ENV_EMAIL, ENV_PASSWORD)

DEFAULT_API_BASE_URL = "https://iotx-us.meross.com"
DEFAULT_COMMAND_COOLDOWN = timedelta(seconds=20)
MIN_COMMAND_COOLDOWN_SECONDS = 10
DEFAULT_COMMAND_DAILY_CAP = 30
DEFAULT_ACTIVITY_RETENTION_DAYS = 90


@dataclass(frozen=True)
class GarageSettings:
    state_dir: Path
    enable_controls: bool = False
    command_cooldown: timedelta = DEFAULT_COMMAND_COOLDOWN
    command_daily_cap: int = DEFAULT_COMMAND_DAILY_CAP
    activity_retention: timedelta = timedelta(days=DEFAULT_ACTIVITY_RETENTION_DAYS)
    api_base_url: str = DEFAULT_API_BASE_URL

    @classmethod
    def from_env(
        cls, base: Settings, env: Mapping[str, str] | None = None
    ) -> GarageSettings | None:
        """The garage settings, or None when ``MEROSS_ENABLE`` is not "true"."""
        env = os.environ if env is None else env
        if not _flag(env, "MEROSS_ENABLE"):
            return None
        api_base_url = (env.get("MEROSS_API_BASE_URL") or DEFAULT_API_BASE_URL).strip().rstrip("/")
        if not api_base_url.startswith("https://"):
            raise CarError(errors.AUTH_NOT_CONFIGURED, "MEROSS_API_BASE_URL must be https.")
        return cls(
            state_dir=base.state_dir,
            enable_controls=_flag(env, "MEROSS_ENABLE_CONTROLS"),
            command_cooldown=timedelta(
                seconds=_int_setting(
                    env,
                    "MEROSS_COMMAND_COOLDOWN_SECONDS",
                    int(DEFAULT_COMMAND_COOLDOWN.total_seconds()),
                    MIN_COMMAND_COOLDOWN_SECONDS,
                )
            ),
            command_daily_cap=_int_setting(
                env, "MEROSS_COMMAND_DAILY_CAP", DEFAULT_COMMAND_DAILY_CAP, 0
            ),
            activity_retention=timedelta(
                days=_int_setting(
                    env, "MEROSS_ACTIVITY_RETENTION_DAYS", DEFAULT_ACTIVITY_RETENTION_DAYS, 1
                )
            ),
            api_base_url=api_base_url,
        )

    @property
    def device_path(self) -> Path:
        return self.state_dir / "meross_device.json"

    @property
    def command_log_path(self) -> Path:
        return self.state_dir / "garage_command_log.json"

    @property
    def activity_path(self) -> Path:
        return self.state_dir / "garage_activity.jsonl"


@dataclass(frozen=True)
class MerossCredentials:
    email: str = field(repr=False)
    password: str = field(repr=False)

    def __repr__(self) -> str:
        return "MerossCredentials(***)"


def load_meross_credentials(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = _op_read,
) -> MerossCredentials:
    """Meross login from the environment or the private env file, like MySubaru's."""
    resolved = _resolve_secrets(settings, SECRET_KEYS, SECRET_KEYS, env, op_reader)
    register_secret(resolved[ENV_EMAIL])
    register_secret(resolved[ENV_PASSWORD])
    return MerossCredentials(resolved[ENV_EMAIL], resolved[ENV_PASSWORD])


# --- device record -------------------------------------------------------------------


@dataclass(frozen=True)
class DeviceRecord:
    """What local control needs, learned from the cloud and cached at mode 0600.

    ``key`` is the account's signing key; ``uuid``, ``mac`` and ``lan_ip`` identify
    the opener. None of these may reach a tool result or a log line.
    """

    uuid: str = field(repr=False)
    key: str = field(repr=False)
    user_id: str = field(repr=False)
    mac: str | None = field(repr=False)
    lan_ip: str | None = field(repr=False)
    encrypted: bool
    channel: int
    mqtt_host: str = field(repr=False)
    mqtt_port: int
    model: str
    hardware_version: str
    firmware_version: str

    def __repr__(self) -> str:
        return f"DeviceRecord({self.model}, HW {self.hardware_version}, ***)"

    def register_secrets(self) -> None:
        for value in (self.uuid, self.key, self.mac, self.lan_ip):
            register_secret(value)


def load_device_record(path: Path) -> DeviceRecord | None:
    """The cached record, or None if setup has not run."""
    if not path.exists():
        return None
    if path.stat().st_mode & 0o077:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"Garage device file {path} is readable by others. Run: chmod 600 {path}",
        )
    try:
        record = DeviceRecord(**json.loads(path.read_text(encoding="utf-8")))
    except OSError, ValueError, TypeError:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"Garage device file {path} is corrupt. Run `uv run subaru-mcp-garage-setup`.",
        ) from None
    record.register_secrets()
    return record


def save_device_record(path: Path, record: DeviceRecord) -> None:
    record.register_secrets()
    write_private_file(path, json.dumps(asdict(record), indent=2) + "\n")
