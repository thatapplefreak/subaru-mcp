"""Settings, secrets and the persisted device ID.

Secrets (MySubaru username, password, PIN) are read once at connect time:

1. From the process environment, normally injected by ``op run``.
2. Otherwise from an env file outside any git repo, mode 0600
   (``$SUBARU_MCP_ENV_FILE`` or ``~/.config/subaru-mcp/secrets.env``).

In either place a value may be a 1Password reference (``op://vault/item/field``),
which is resolved with ``op read``. For unattended use ``op`` authenticates with a
service account token, ``OP_SERVICE_ACCOUNT_TOKEN``, taken from the environment or
from the same env file and passed to ``op`` through its environment only.
Secrets never travel through argv.
"""

from __future__ import annotations

import logging
import os
import secrets
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.redact import redact, register_secret

_LOGGER = logging.getLogger(__name__)

APP_NAME = "subaru-mcp"
ENV_USERNAME = "SUBARU_USERNAME"
ENV_PASSWORD = "SUBARU_PASSWORD"  # noqa: S105 (variable name, not a secret)
ENV_PIN = "SUBARU_PIN"
ENV_FILE = "SUBARU_MCP_ENV_FILE"
ENV_OP_TOKEN = "OP_SERVICE_ACCOUNT_TOKEN"  # noqa: S105 (variable name, not a secret)
SECRET_KEYS = (ENV_USERNAME, ENV_PASSWORD, ENV_PIN)
ENV_GITHUB_CLIENT_ID = "SUBARU_MCP_GITHUB_CLIENT_ID"
ENV_GITHUB_CLIENT_SECRET = "SUBARU_MCP_GITHUB_CLIENT_SECRET"  # noqa: S105 (variable name)
OAUTH_KEYS = (ENV_GITHUB_CLIENT_ID, ENV_GITHUB_CLIENT_SECRET)

HTTP_HOST = "127.0.0.1"  # never configurable: only the tunnel faces the internet
DEFAULT_HTTP_PORT = 8765

MIN_WAKE_COOLDOWN = timedelta(minutes=5)  # subarulink's own floor for update()
DEFAULT_WAKE_COOLDOWN = timedelta(hours=2)  # subarulink's default poll interval
DEFAULT_WAKE_DAILY_CAP = 3
DEFAULT_COMMAND_COOLDOWN = timedelta(seconds=30)
DEFAULT_COMMAND_DAILY_CAP = 20


def _flag(env: Mapping[str, str], name: str) -> bool:
    """Only the literal word "true" turns a flag on."""
    return env.get(name, "").strip().lower() == "true"


def _xdg(env: Mapping[str, str], variable: str, fallback: str) -> Path:
    base = env.get(variable)
    return (Path(base) if base else Path.home() / fallback) / APP_NAME


def _int_setting(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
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
    base_url: str | None = None  # public https URL of the tunnel, for HTTP mode
    http_port: int = DEFAULT_HTTP_PORT
    github_login: str | None = None
    github_user_id: int | None = None
    allow_grokbot: bool = False
    extra_redirect_uris: tuple[str, ...] = ()
    addons: tuple[str, ...] = ()  # optional add-on packages to load, by entry-point name

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        cooldown_minutes = _int_setting(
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
            wake_daily_cap=_int_setting(env, "SUBARU_WAKE_DAILY_CAP", DEFAULT_WAKE_DAILY_CAP, 0),
            enable_controls=_flag(env, "SUBARU_ENABLE_CONTROLS"),
            # Unlock needs both flags: it is the one control that reduces security.
            enable_unlock=_flag(env, "SUBARU_ENABLE_CONTROLS")
            and _flag(env, "SUBARU_ENABLE_UNLOCK"),
            command_cooldown=timedelta(
                seconds=_int_setting(
                    env,
                    "SUBARU_COMMAND_COOLDOWN_SECONDS",
                    int(DEFAULT_COMMAND_COOLDOWN.total_seconds()),
                    10,
                )
            ),
            command_daily_cap=_int_setting(
                env, "SUBARU_COMMAND_DAILY_CAP", DEFAULT_COMMAND_DAILY_CAP, 0
            ),
            base_url=(env.get("SUBARU_MCP_BASE_URL") or "").strip().rstrip("/") or None,
            http_port=_int_setting(env, "SUBARU_MCP_PORT", DEFAULT_HTTP_PORT, 1024),
            github_login=(env.get("SUBARU_MCP_GITHUB_LOGIN") or "").strip() or None,
            github_user_id=_int_setting(env, "SUBARU_MCP_GITHUB_USER_ID", 0, 0) or None,
            allow_grokbot=_flag(env, "SUBARU_MCP_ALLOW_GROKBOT"),
            extra_redirect_uris=tuple(
                item.strip()
                for item in env.get("SUBARU_MCP_EXTRA_REDIRECT_URIS", "").split(",")
                if item.strip()
            ),
            addons=tuple(
                dict.fromkeys(
                    item.strip()
                    for item in env.get("SUBARU_MCP_ADDONS", "").split(",")
                    if item.strip()
                )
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
    def default_env_file(self) -> Path:
        return self.config_dir / "secrets.env"


@dataclass(frozen=True)
class Credentials:
    username: str = field(repr=False)
    password: str = field(repr=False)
    pin: str | None = field(repr=False, default=None)

    def __repr__(self) -> str:  # never let a stray log or traceback print these
        return "Credentials(***)"


# --- secrets -----------------------------------------------------------------


def _inside_git_repo(path: Path) -> bool:
    return any((parent / ".git").exists() for parent in path.resolve().parents)


def read_env_file(path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines from a private env file, enforcing its safety."""
    try:
        info = path.stat()
    except OSError:
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"Cannot read secrets file {path}.") from None
    if not stat.S_ISREG(info.st_mode):
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"Secrets file {path} is not a regular file.")
    if info.st_uid != os.getuid():
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"Secrets file {path} is owned by another user.")
    if info.st_mode & 0o077:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"Secrets file {path} is readable by others. Run: chmod 600 {path}",
        )
    if _inside_git_repo(path):
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"Secrets file {path} is inside a git repository. Move it outside.",
        )
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").lstrip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _op_read(reference: str, token: str | None = None) -> str:
    """Resolve a 1Password secret reference. The reference itself is not secret.

    A service account *token* goes to ``op`` in its environment, never in argv.
    """
    child_env = dict(os.environ)
    if token:
        child_env[ENV_OP_TOKEN] = token
    try:
        result = subprocess.run(
            ["op", "read", "--no-newline", reference],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=child_env,
        )
    except FileNotFoundError:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            "A secret is a 1Password reference but the `op` CLI is not installed.",
        ) from None
    except subprocess.TimeoutExpired:
        raise CarError(errors.AUTH_NOT_CONFIGURED, "The 1Password CLI timed out.") from None
    if result.returncode != 0 or not result.stdout:
        # op's own explanation (wrong vault, item or field name, bad token) goes to
        # the local log only. Clients get the fixed message raised by the caller.
        detail = (result.stderr or "").strip().splitlines()
        _LOGGER.warning("op read failed: %s", redact(detail[-1]) if detail else "no output")
        raise CarError(errors.AUTH_NOT_CONFIGURED, "The 1Password CLI could not read a secret.")
    return result.stdout


def _resolve_secrets(
    settings: Settings,
    keys: tuple[str, ...],
    required: tuple[str, ...],
    env: Mapping[str, str] | None,
    op_reader: Callable[[str, str | None], str],
) -> dict[str, str]:
    """Collect *keys* from the environment, then the env file; resolve op:// references."""
    env = os.environ if env is None else env
    values = {key: env[key] for key in keys if env.get(key)}
    op_token = env.get(ENV_OP_TOKEN) or None

    if any(key not in values for key in required):
        explicit = env.get(ENV_FILE)
        path = Path(explicit) if explicit else settings.default_env_file
        if explicit or path.exists():
            file_values = read_env_file(path)
            for key, value in file_values.items():
                if key in keys and value:
                    values.setdefault(key, value)
            op_token = op_token or file_values.get(ENV_OP_TOKEN) or None
    register_secret(op_token)

    missing = [key for key in required if key not in values]
    if missing:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"Missing {' and '.join(missing)}. Start the server with `op run`, or put "
            f"them in {settings.default_env_file} (mode 0600).",
        )

    resolved: dict[str, str] = {}
    for key, value in values.items():
        if not value.startswith("op://"):
            resolved[key] = value
            continue
        try:
            resolved[key] = op_reader(value, op_token)
        except CarError as exc:
            hint = (
                ""
                if op_token
                else f" No {ENV_OP_TOKEN} is set, so `op` has no service account to use."
            )
            raise CarError(
                exc.code,
                f"{exc.message} It was resolving {key}. Check the op:// reference and "
                f"that the service account can read that vault.{hint}",
            ) from None
    return resolved


def load_credentials(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = _op_read,
) -> Credentials:
    resolved = _resolve_secrets(settings, SECRET_KEYS, (ENV_USERNAME, ENV_PASSWORD), env, op_reader)
    pin = resolved.get(ENV_PIN)
    if pin is not None and not (pin.isdecimal() and len(pin) == 4):
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"{ENV_PIN} must be exactly 4 digits.")

    register_secret(resolved[ENV_USERNAME])
    register_secret(resolved[ENV_PASSWORD])
    return Credentials(resolved[ENV_USERNAME], resolved[ENV_PASSWORD], pin)


def load_secrets(
    settings: Settings,
    keys: tuple[str, ...],
    required: tuple[str, ...],
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = _op_read,
) -> dict[str, str]:
    """Secrets for an add-on, from the same places as the MySubaru login.

    Every value is registered for log scrubbing before it is returned.
    """
    resolved = _resolve_secrets(settings, keys, required, env, op_reader)
    for value in resolved.values():
        register_secret(value)
    return resolved


@dataclass(frozen=True)
class OAuthSecrets:
    """The GitHub OAuth app this server signs users in with."""

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)

    def __repr__(self) -> str:
        return "OAuthSecrets(***)"


def load_oauth_secrets(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = _op_read,
) -> OAuthSecrets:
    resolved = _resolve_secrets(settings, OAUTH_KEYS, OAUTH_KEYS, env, op_reader)
    register_secret(resolved[ENV_GITHUB_CLIENT_SECRET])
    return OAuthSecrets(resolved[ENV_GITHUB_CLIENT_ID], resolved[ENV_GITHUB_CLIENT_SECRET])


def load_or_create_signing_key(settings: Settings) -> str:
    """Key that signs the tokens this server issues and encrypts its OAuth state.

    It only matters on this machine, so it is generated here on first use rather
    than kept in 1Password. Deleting it signs every client out.
    """
    path = settings.signing_key_path
    if path.exists():
        if path.stat().st_mode & 0o077:
            raise CarError(
                errors.AUTH_NOT_CONFIGURED,
                f"Signing key file {path} is readable by others. Run: chmod 600 {path}",
            )
        key = path.read_text(encoding="utf-8").strip()
        if len(key) < 32:
            raise CarError(errors.AUTH_NOT_CONFIGURED, f"Signing key file {path} is corrupt.")
    else:
        key = secrets.token_urlsafe(48)
        write_private_file(path, key + "\n")
    register_secret(key)
    return key


# --- device ID ---------------------------------------------------------------


def ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def write_private_file(path: Path, content: str) -> None:
    """Atomically write *content* to *path* with mode 0600."""
    ensure_private_dir(path.parent)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.replace(temporary, path)


def load_device_id(settings: Settings) -> int | None:
    """Return the persisted device ID, or None if the login script has not run."""
    path = settings.device_id_path
    if not path.exists():
        return None
    if path.stat().st_mode & 0o077:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"Device ID file {path} is readable by others. Run: chmod 600 {path}",
        )
    text = path.read_text(encoding="utf-8").strip()
    if not text.isdecimal():
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"Device ID file {path} is corrupt.")
    return int(text)


def create_device_id(settings: Settings) -> int:
    """Generate and persist a device ID. Only the login script calls this.

    MySubaru ties 2FA registration to this number, so it must stay stable: a new
    one forces 2FA again and leaves a duplicate entry in the account's devices.
    """
    device_id = int(time.time())
    write_private_file(settings.device_id_path, f"{device_id}\n")
    return device_id
