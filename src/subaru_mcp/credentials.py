"""MySubaru credentials and the device ID: what this server logs in to MySubaru with.

Where secrets come from (environment, env file, 1Password) is ``secret_sources.py``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from subaru_mcp import errors
from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError
from subaru_mcp.private_files import read_private_file, write_private_file
from subaru_mcp.redact import register_secret
from subaru_mcp.secret_sources import op_read, resolve_secrets

_LOGGER = logging.getLogger(__name__)

ENV_USERNAME = "SUBARU_USERNAME"
ENV_PASSWORD = "SUBARU_PASSWORD"  # noqa: S105 (variable name, not a secret)
ENV_PIN = "SUBARU_PIN"
SECRET_KEYS = (ENV_USERNAME, ENV_PASSWORD, ENV_PIN)


@dataclass(frozen=True)
class Credentials:
    username: str = field(repr=False)
    password: str = field(repr=False)
    pin: str | None = field(repr=False, default=None)

    def __repr__(self) -> str:  # never let a stray log or traceback print these
        return "Credentials(***)"


def load_credentials(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = op_read,
) -> Credentials:
    resolved = resolve_secrets(settings, SECRET_KEYS, (ENV_USERNAME, ENV_PASSWORD), env, op_reader)
    pin = resolved.get(ENV_PIN)
    if pin is not None and not (pin.isdecimal() and len(pin) == 4):
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"{ENV_PIN} must be exactly 4 digits.")

    register_secret(resolved[ENV_USERNAME])
    register_secret(resolved[ENV_PASSWORD])
    return Credentials(resolved[ENV_USERNAME], resolved[ENV_PASSWORD], pin)


# --- device ID ---------------------------------------------------------------


def load_device_id(settings: Settings) -> int | None:
    """Return the persisted device ID, or None if the login script has not run."""
    path = settings.device_id_path
    text = read_private_file(path, "Device ID file")
    if text is None:
        return None
    text = text.strip()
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
