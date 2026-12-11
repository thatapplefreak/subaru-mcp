"""Budgets: how often the car may be woken and how often commands may be sent.

Every wake draws on the 12V battery, which a car that sits for long stretches
cannot spare, and a command acts on the real car or door. A budget is a cooldown
plus a cap per rolling 24 hours, persisted so a restart does not reset it.

``spend()`` is the only way to use one. It charges before the request is sent,
because a request that later fails may still have reached the car or door, and
refunds the charge only when the request provably never left this server: the
caller names which exceptions prove that, and nothing else refunds.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from subaru_mcp import errors
from subaru_mcp.config import write_private_file
from subaru_mcp.errors import CarError

_DAY = 24 * 60 * 60


def _local_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


class Budget:
    def __init__(
        self,
        path: Path,
        cooldown: timedelta,
        daily_cap: int,
        clock: Callable[[], float] = time.time,
        *,
        noun: str = "wake",
        code: str = errors.WAKE_BUDGET,
        reason: str = "to protect the 12V battery",
    ) -> None:
        self._noun = noun
        self._reason = reason
        self._code = code
        self._path = path
        self._cooldown = cooldown.total_seconds()
        self._daily_cap = daily_cap
        self._clock = clock

    def _load(self) -> list[float]:
        if not self._path.exists():
            return []
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            wakes = [float(item) for item in data]
        except OSError, ValueError, TypeError:
            # Fail closed: an unreadable log must not turn into unlimited wakes.
            raise CarError(
                self._code,
                f"The {self._noun} log {self._path} is unreadable, so this is blocked. "
                "Inspect or delete that file.",
            ) from None
        cutoff = self._clock() - _DAY
        return sorted(stamp for stamp in wakes if stamp > cutoff)

    def _next_allowed(self, wakes: list[float]) -> float | None:
        """Timestamp when the next wake is allowed, or None if allowed now."""
        now = self._clock()
        candidates: list[float] = []
        if wakes and now - wakes[-1] < self._cooldown:
            candidates.append(wakes[-1] + self._cooldown)
        if self._daily_cap > 0 and len(wakes) >= self._daily_cap:
            candidates.append(wakes[-self._daily_cap] + _DAY)
        return max(candidates) if candidates else None

    @contextmanager
    def spend(self, *, refund_on: tuple[type[BaseException], ...] = ()) -> Iterator[None]:
        """Charge one request, then send it inside the ``with`` block.

        Raises the budget's code, before anything is sent, if none is left. The
        charge is refunded only when one of *refund_on* escapes the block: name only
        exceptions that prove the request never left this server.
        """
        stamp = self._reserve()
        try:
            yield
        except refund_on:
            self._release(stamp)
            raise

    def _reserve(self) -> float:
        if self._daily_cap <= 0:
            raise CarError(self._code, f"The {self._noun} daily cap is 0, so this is disabled.")
        wakes = self._load()
        next_allowed = self._next_allowed(wakes)
        if next_allowed is not None:
            raise CarError(
                self._code,
                f"The {self._noun} budget is spent, {self._reason}. "
                f"Next {self._noun} allowed at {_local_iso(next_allowed)}.",
            )
        stamp = self._clock()
        wakes.append(stamp)
        write_private_file(self._path, json.dumps(wakes))
        return stamp

    def _release(self, stamp: float) -> None:
        wakes = self._load()
        if stamp in wakes:
            wakes.remove(stamp)
            write_private_file(self._path, json.dumps(wakes))

    def summary(self) -> dict:
        wakes = self._load()
        next_allowed = self._next_allowed(wakes)
        return {
            f"{self._noun}s_in_last_24h": len(wakes),
            "daily_cap": self._daily_cap,
            "cooldown_minutes": round(self._cooldown / 60, 1),
            f"last_{self._noun}_at": _local_iso(wakes[-1]) if wakes else None,
            f"next_{self._noun}_allowed_at": _local_iso(next_allowed) if next_allowed else "now",
        }
