"""The garage activity log: commands, observed movements and coverage gaps.

One JSON object per line, mode 0600, pruned to the retention period. Entries hold
only times, door states, tool names and outcomes: never an IP, MAC, device ID,
key or account detail.

Movements are only seen while the server is connected to Meross and the opener
is online. ``monitoring_started`` and ``monitoring_stopped`` entries bracket
those windows, so a reader can tell "the door did not move" from "nobody was
watching". Inside a window, a movement is only certain to be seen once the
opener has been shown to push door events (``door_events_verified``); until then
movements are caught only when something reads the door.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from subaru_mcp.config import ensure_private_dir, write_private_file

_LOGGER = logging.getLogger(__name__)

MONITORING_STARTED = "monitoring_started"
MONITORING_STOPPED = "monitoring_stopped"
DOOR_MOVED = "door_moved"
DOOR_EVENTS_VERIFIED = "door_events_verified"
COMMAND = "command"


def _line(entry: dict) -> str:
    return json.dumps(entry, separators=(",", ":")) + "\n"


def local_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


class ActivityLog:
    def __init__(
        self, path: Path, retention: timedelta, clock: Callable[[], float] = time.time
    ) -> None:
        self._path = path
        self._retention = retention.total_seconds()
        self._clock = clock

    def append(self, event: str, **fields: object) -> None:
        line = _line({"t": round(self._clock(), 3), "event": event, **fields})
        try:
            ensure_private_dir(self._path.parent)
            descriptor = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as exc:
            # The journald line for the same event still exists.
            _LOGGER.error("Garage activity log not written (%s)", type(exc).__name__)

    def entries(self) -> list[dict]:
        """Every entry, oldest first."""
        if not self._path.exists():
            return []
        entries = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a torn last line after a crash
            if isinstance(entry, dict) and isinstance(entry.get("t"), (int, float)):
                entries.append(entry)
        return entries

    def prune(self) -> None:
        """Drop entries older than the retention period."""
        cutoff = self._clock() - self._retention
        entries = self.entries()
        kept = [entry for entry in entries if entry["t"] >= cutoff]
        if len(kept) != len(entries):
            write_private_file(self._path, "".join(_line(entry) for entry in kept))

    def recent(self, limit: int) -> list[dict]:
        """Up to *limit* entries in the retention period, newest first, times localized."""
        cutoff = self._clock() - self._retention
        entries = [entry for entry in self.entries() if entry["t"] >= cutoff]
        result = []
        for entry in reversed(entries[-limit:]):
            shown = {"at": local_iso(entry["t"])}
            shown.update({k: v for k, v in entry.items() if k != "t"})
            result.append(shown)
        return result
