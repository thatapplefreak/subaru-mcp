"""How times appear in tool results: local time, ISO 8601, to the second."""

from __future__ import annotations

from datetime import UTC, datetime


def local_iso(moment: float | datetime) -> str:
    """A Unix timestamp or a datetime as local ISO time. A naive datetime is UTC."""
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
    else:
        moment = datetime.fromtimestamp(moment, UTC)
    return moment.astimezone().isoformat(timespec="seconds")


def from_epoch_ms(milliseconds: object) -> datetime | None:
    """Subaru's epoch milliseconds as a local datetime, or None if not a time."""
    try:
        return datetime.fromtimestamp(int(milliseconds) / 1000).astimezone()  # type: ignore[call-overload]
    except TypeError, ValueError, OverflowError, OSError:
        return None
