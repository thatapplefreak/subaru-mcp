"""Budgets: how often the car may be woken and how often commands may be sent.

Every wake draws on the 12V battery, which a car that sits for long stretches
cannot spare, and a command acts on the real car or door. A budget is a cooldown
plus a cap per rolling 24 hours, persisted so a restart does not reset it.

``charge()`` is the only way to use one. It charges before the request is sent,
because a request that later fails may still have reached the car or door, and
refunds the charge only when the request provably never left this server: the
caller names which exceptions prove that, and nothing else refunds.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.private_files import read_private_file, write_private_file
from subaru_mcp.times import local_iso

_DAY = 24 * 60 * 60


class CommandLimits(Protocol):
    """Where a command budget is kept and how generous it is (car or garage settings)."""

    @property
    def command_log_path(self) -> Path: ...

    @property
    def command_cooldown(self) -> timedelta: ...

    @property
    def command_daily_cap(self) -> int: ...


class Budget:
    @classmethod
    def for_commands(
        cls, limits: CommandLimits, clock: Callable[[], float] = time.time, *, reason: str
    ) -> Budget:
        return cls(
            limits.command_log_path,
            limits.command_cooldown,
            limits.command_daily_cap,
            clock,
            noun="command",
            code=errors.COMMAND_BUDGET,
            reason=reason,
        )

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
        """Charges in the last 24 hours, oldest first."""
        # Fail closed: an unreadable log must not turn into unlimited requests.
        try:
            text = read_private_file(self._path, f"The {self._noun} log")
            charges = [float(item) for item in json.loads(text)] if text is not None else []
        except CarError as exc:
            raise CarError(self._code, f"{exc.message} Until then this is blocked.") from None
        except ValueError, TypeError:
            raise CarError(
                self._code,
                f"The {self._noun} log {self._path} is unreadable, so this is blocked. "
                "Inspect or delete that file.",
            ) from None
        cutoff = self._clock() - _DAY
        return sorted(stamp for stamp in charges if stamp > cutoff)

    def _next_allowed(self, charges: list[float]) -> float | None:
        """Timestamp when the next charge is allowed, or None if allowed now."""
        now = self._clock()
        candidates: list[float] = []
        if charges and now - charges[-1] < self._cooldown:
            candidates.append(charges[-1] + self._cooldown)
        if self._daily_cap > 0 and len(charges) >= self._daily_cap:
            candidates.append(charges[-self._daily_cap] + _DAY)
        return max(candidates) if candidates else None

    @contextmanager
    def charge(self, *, refund_on: tuple[type[BaseException], ...] = ()) -> Iterator[None]:
        """Charge one request, then send it inside the ``with`` block.

        Raises the budget's code, before anything is sent, if none is left. The
        charge is refunded only when one of *refund_on* escapes the block: name only
        exceptions that prove the request never left this server.
        """
        stamp = self._add()
        try:
            yield
        except refund_on:
            self._refund(stamp)
            raise

    def _add(self) -> float:
        if self._daily_cap <= 0:
            raise CarError(self._code, f"The {self._noun} daily cap is 0, so this is disabled.")
        charges = self._load()
        next_allowed = self._next_allowed(charges)
        if next_allowed is not None:
            raise CarError(
                self._code,
                f"The {self._noun} budget is spent, {self._reason}. "
                f"Next {self._noun} allowed at {local_iso(next_allowed)}.",
            )
        stamp = self._clock()
        charges.append(stamp)
        write_private_file(self._path, json.dumps(charges))
        return stamp

    def _refund(self, stamp: float) -> None:
        charges = self._load()
        if stamp in charges:
            charges.remove(stamp)
            write_private_file(self._path, json.dumps(charges))

    def summary(self) -> dict:
        charges = self._load()
        next_allowed = self._next_allowed(charges)
        return {
            f"{self._noun}s_in_last_24h": len(charges),
            "daily_cap": self._daily_cap,
            "cooldown_minutes": round(self._cooldown / 60, 1),
            f"last_{self._noun}_at": local_iso(charges[-1]) if charges else None,
            f"next_{self._noun}_allowed_at": local_iso(next_allowed) if next_allowed else "now",
        }
