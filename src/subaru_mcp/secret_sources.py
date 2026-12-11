"""Where secrets come from, for every login: MySubaru, Meross and GitHub.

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
import stat
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from subaru_mcp import errors
from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError
from subaru_mcp.private_files import refuse_if_shared
from subaru_mcp.redact import redact, register_secret

_LOGGER = logging.getLogger(__name__)

ENV_FILE = "SUBARU_MCP_ENV_FILE"
ENV_OP_TOKEN = "OP_SERVICE_ACCOUNT_TOKEN"  # noqa: S105 (variable name, not a secret)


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
    refuse_if_shared(info.st_mode, path, "Secrets file")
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


def op_read(reference: str, token: str | None = None) -> str:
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


def resolve_secrets(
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
