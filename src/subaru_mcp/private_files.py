"""Files only this user may read: mode 0600 in a mode 0700 directory.

State (budgets, the activity log, the device ID and record, the signing key) lives
in such files outside the repo. Writes are atomic. A file another user could read
is refused rather than trusted, because it may already have leaked.
"""

from __future__ import annotations

import os
from pathlib import Path

from subaru_mcp import errors
from subaru_mcp.errors import CarError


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


def read_private_file(path: Path, what: str) -> str | None:
    """The text of *path*, or None if it does not exist.

    Raises ``AUTH_NOT_CONFIGURED`` if anyone but its owner can read it. *what* names
    the file in that message, as in "Device ID file".
    """
    if not path.exists():
        return None
    refuse_if_shared(path.stat().st_mode, path, what)
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        raise CarError(errors.AUTH_NOT_CONFIGURED, f"{what} {path} cannot be read.") from None


def refuse_if_shared(mode: int, path: Path, what: str) -> None:
    """Raise ``AUTH_NOT_CONFIGURED`` if *mode* lets anyone but the owner read *path*."""
    if mode & 0o077:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"{what} {path} is readable by others. Run: chmod 600 {path}",
        )
