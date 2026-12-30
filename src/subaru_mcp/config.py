"""Settings from the environment, and where this server keeps its files.

Secrets are not here: see ``secret_sources.py`` and ``credentials.py``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from subaru_mcp import errors
from subaru_mcp.errors import CarError

APP_NAME = "subaru-mcp"

HTTP_HOST = "127.0.0.1"  # default: only the tunnel faces the internet
# A container publishes this port on the host's loopback, or a proxy on the same
# Docker network reaches it. Binding every interface is refused unless asked for.
CONTAINER_HTTP_HOST = "0.0.0.0"  # noqa: S104 (container bind, published on host loopback)
ALLOWED_HTTP_BINDS = frozenset({HTTP_HOST, CONTAINER_HTTP_HOST})
DEFAULT_HTTP_PORT = 8765

MIN_WAKE_COOLDOWN = timedelta(minutes=5)  # subarulink's own floor for update()
DEFAULT_WAKE_COOLDOWN = timedelta(hours=2)  # subarulink's default poll interval
DEFAULT_WAKE_DAILY_CAP = 3
DEFAULT_COMMAND_COOLDOWN = timedelta(seconds=30)
DEFAULT_COMMAND_DAILY_CAP = 20


def flag(env: Mapping[str, str], name: str) -> bool:
    """Only the literal word "true" turns a flag on."""
    return env.get(name, "").strip().lower() == "true"


def _xdg(env: Mapping[str, str], variable: str, fallback: str) -> Path:
    base = env.get(variable)
    return (Path(base) if base else Path.home() / fallback) / APP_NAME


def bind_setting(env: Mapping[str, str]) -> str:
    """The address HTTP listens on. Loopback unless a container asks for every interface."""
    raw = (env.get("SUBARU_MCP_BIND") or HTTP_HOST).strip() or HTTP_HOST
    if raw not in ALLOWED_HTTP_BINDS:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            "SUBARU_MCP_BIND must be 127.0.0.1 (default) or 0.0.0.0 (container).",
        )
    return raw


def int_setting(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"{name} must be a whole number.") from None
    return max(value, minimum)


@dataclass(frozen=True)
class Settings:
    config_dir: Path
    state_dir: Path
    country: str = "USA"
    device_name: str = APP_NAME
    wake_cooldown: timedelta = DEFAULT_WAKE_COOLDOWN
    wake_daily_cap: int = DEFAULT_WAKE_DAILY_CAP
    enable_controls: bool = False
    enable_unlock: bool = False
    command_cooldown: timedelta = DEFAULT_COMMAND_COOLDOWN
    command_daily_cap: int = DEFAULT_COMMAND_DAILY_CAP
    base_url: str | None = None  # public https URL, without the final /mcp, for HTTP mode
    http_bind: str = HTTP_HOST
    http_port: int = DEFAULT_HTTP_PORT
    github_login: str | None = None
    github_user_id: int | None = None
    extra_redirect_uris: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        cooldown_minutes = int_setting(
            env,
            "SUBARU_WAKE_COOLDOWN_MINUTES",
            int(DEFAULT_WAKE_COOLDOWN.total_seconds() // 60),
            int(MIN_WAKE_COOLDOWN.total_seconds() // 60),
        )
        return cls(
            config_dir=_xdg(env, "XDG_CONFIG_HOME", ".config"),
            state_dir=_xdg(env, "XDG_STATE_HOME", ".local/state"),
            country=env.get("SUBARU_COUNTRY", "USA").upper(),
            device_name=env.get("SUBARU_DEVICE_NAME", APP_NAME),
            wake_cooldown=timedelta(minutes=cooldown_minutes),
            wake_daily_cap=int_setting(env, "SUBARU_WAKE_DAILY_CAP", DEFAULT_WAKE_DAILY_CAP, 0),
            enable_controls=flag(env, "SUBARU_ENABLE_CONTROLS"),
            # Unlock needs both flags: it is the one control that reduces security.
            enable_unlock=flag(env, "SUBARU_ENABLE_CONTROLS") and flag(env, "SUBARU_ENABLE_UNLOCK"),
            command_cooldown=timedelta(
                seconds=int_setting(
                    env,
                    "SUBARU_COMMAND_COOLDOWN_SECONDS",
                    int(DEFAULT_COMMAND_COOLDOWN.total_seconds()),
                    10,
                )
            ),
            command_daily_cap=int_setting(
                env, "SUBARU_COMMAND_DAILY_CAP", DEFAULT_COMMAND_DAILY_CAP, 0
            ),
            base_url=(env.get("SUBARU_MCP_BASE_URL") or "").strip().rstrip("/") or None,
            http_bind=bind_setting(env),
            http_port=int_setting(env, "SUBARU_MCP_PORT", DEFAULT_HTTP_PORT, 1024),
            github_login=(env.get("SUBARU_MCP_GITHUB_LOGIN") or "").strip() or None,
            github_user_id=int_setting(env, "SUBARU_MCP_GITHUB_USER_ID", 0, 0) or None,
            extra_redirect_uris=tuple(
                item.strip()
                for item in env.get("SUBARU_MCP_EXTRA_REDIRECT_URIS", "").split(",")
                if item.strip()
            ),
        )

    @property
    def device_id_path(self) -> Path:
        return self.state_dir / "device_id"

    @property
    def wake_log_path(self) -> Path:
        return self.state_dir / "wake_log.json"

    @property
    def signing_key_path(self) -> Path:
        return self.state_dir / "oauth_signing_key"

    @property
    def oauth_state_dir(self) -> Path:
        return self.state_dir / "oauth"

    @property
    def command_log_path(self) -> Path:
        return self.state_dir / "command_log.json"

    @property
    def home_path(self) -> Path:
        return self.config_dir / "home.json"

    @property
    def default_env_file(self) -> Path:
        return self.config_dir / "secrets.env"
