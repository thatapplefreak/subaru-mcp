"""The garage safety warning.

A running engine in a closed garage fills it with carbon monoxide. Nothing here
can tell the garage from the driveway, so this never blocks a command: when a
remote start or a garage close could leave the car running behind a closed door,
the result carries a ``safety_warning`` for the assistant to pass on.

Active only when the garage module is on and home has been recorded with
``subaru-mcp-set-home``. Unknown counts as the unsafe answer throughout: an
unknown car position counts as at home, an unknown door as closed, an unknown
engine as possibly running.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from typing import Literal, Protocol

import subarulink.const as sc

from subaru_mcp import errors, extras
from subaru_mcp.errors import CarError
from subaru_mcp.private_files import read_private_file, write_private_file
from subaru_mcp.times import from_epoch_ms, local_iso

_LOGGER = logging.getLogger(__name__)

# The whole check is cut off after this long; the command goes ahead anyway. MySubaru
# reads share one session and may need a fresh login first, so this is not shorter.
CHECK_TIMEOUT = 10.0

# How long after a remote start the engine may still be running: the longest
# climate preset runs 10 minutes, plus margin for slow confirmations.
RUN_WINDOW = timedelta(minutes=15)

# GPS cannot tell the garage from the driveway; this only means "on the property".
DEFAULT_RADIUS_M = 50.0

Where = Literal["home", "away", "unknown"]
Reads = dict[str, dict]  # what the check managed to read: snapshot, door, activity


@dataclass(frozen=True)
class Home:
    latitude: float
    longitude: float
    radius_m: float = DEFAULT_RADIUS_M

    def distance_to(self, position: tuple[float, float]) -> float:
        return distance_m((self.latitude, self.longitude), position)


def car_position(snapshot: dict | None) -> tuple[float, float] | None:
    """The car's last known (latitude, longitude) from a snapshot, or None if unknown."""
    location = (snapshot or {}).get("location") or {}
    latitude, longitude = location.get("latitude"), location.get("longitude")
    if not location.get("valid") or not _is_number(latitude) or not _is_number(longitude):
        return None
    return float(latitude), float(longitude)  # type: ignore[arg-type]


SET_HOME_HINT = "Run `uv run subaru-mcp-set-home` to record home again."


def save_home(path: Path, home: Home) -> None:
    write_private_file(path, json.dumps(asdict(home), indent=2) + "\n")


def load_home(path: Path) -> Home | None:
    """Home from *path*, or None if it was never recorded. A file that cannot be
    trusted is refused rather than ignored, so the warning is never silently off."""
    text = read_private_file(path, "The home file")
    if text is None:
        return None
    try:
        data = json.loads(text)
        home = Home(
            latitude=_coordinate(data["latitude"], 90),
            longitude=_coordinate(data["longitude"], 180),
            radius_m=_coordinate(data["radius_m"], 100_000),
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED, f"The home file {path} is not valid. {SET_HOME_HINT}"
        ) from exc
    if home.radius_m <= 0:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"The home file {path} has a radius that is not positive. {SET_HOME_HINT}",
        )
    return home


def _coordinate(value: object, limit: float) -> float:
    if not _is_number(value) or not -limit <= float(value) <= limit:  # type: ignore[arg-type]
        raise ValueError("out of range")
    return float(value)  # type: ignore[arg-type]


class CarReads(Protocol):
    async def status(self) -> dict: ...

    async def read(self, spec: extras.Read) -> dict: ...


class DoorReads(Protocol):
    async def status(self) -> dict: ...


EARTH_RADIUS_M = 6_371_000


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between two (latitude, longitude) points, in metres."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


class GarageSafety:
    def __init__(
        self,
        home: Home,
        car: CarReads,
        door: DoorReads,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._home = home
        self._car = car
        self._door = door
        self._clock = clock
        # This server's own remote starts and confirmed stops. Kept in memory: after a
        # restart, Subaru's activity log still shows the starts.
        self._started_at: float | None = None
        self._stopped_at: float | None = None

    # --- the wrapped commands -------------------------------------------------------

    async def remote_start(self, send: Callable[[], Awaitable[dict]]) -> dict:
        reads = await self._check(door=True)
        warning = self._warning(self._start_warning, reads)
        try:
            result = await _with_warning(send, warning)
        except CarError as exc:
            if exc.code == errors.UNCONFIRMED:  # the engine may have started anyway
                self._started_at = self._clock()
            raise
        except asyncio.CancelledError:  # the request may already have reached the car
            self._started_at = self._clock()
            raise
        self._started_at = self._clock()
        return result

    async def remote_stop(self, send: Callable[[], Awaitable[dict]]) -> dict:
        result = await send()
        self._stopped_at = self._clock()  # only a confirmed stop gets here
        return result

    async def garage_close(self, send: Callable[[], Awaitable[dict]]) -> dict:
        reads = await self._check(activity=True)
        return await _with_warning(send, self._warning(self._close_warning, reads))

    # --- checks -------------------------------------------------------------------

    async def _check(self, *, door: bool = False, activity: bool = False) -> Reads:
        """Read what the check needs within ``CHECK_TIMEOUT``. MySubaru reads run one
        after another (they share one session), the door read beside them. A read
        that fails or is not done in time is missing from the result."""
        reads: Reads = {}

        async def one(name: str, read: Callable[[], Awaitable[dict]]) -> None:
            try:
                reads[name] = await read()
            except Exception as exc:
                _LOGGER.warning("Garage safety: %s read failed (%s)", name, type(exc).__name__)

        async def car() -> None:
            await one("snapshot", self._car.status)
            if activity:
                await one("activity", lambda: self._car.read(extras.REMOTE_ACTIVITY))

        jobs = [car()] + ([one("door", self._door.status)] if door else [])
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                await asyncio.gather(*jobs)
        except TimeoutError:
            _LOGGER.warning("Garage safety: check reads not done in %ss", CHECK_TIMEOUT)
        return reads

    def _warning(self, build: Callable[[Reads], str | None], reads: Reads) -> str | None:
        """The warning, if any. A bug in the check must not stop the command."""
        try:
            return build(reads)
        except Exception as exc:
            _LOGGER.error("Garage safety: check failed (%s)", type(exc).__name__)
            return (
                "The garage safety check could not be completed, so the car may be in a "
                "closed garage with its engine running. Make sure it is not."
            )

    def _where(self, snapshot: dict | None) -> Where:
        position = car_position(snapshot)
        if position is None:
            return "unknown"
        return "home" if self._home.distance_to(position) <= self._home.radius_m else "away"

    def _car_clause(self, where: Where) -> str:
        if where == "unknown":
            return "The car's location is unknown, so it may be at home"
        return f"The car is at home (last known position within {self._home.radius_m:g} m)"

    def _start_warning(self, reads: Reads) -> str | None:
        where = self._where(reads.get("snapshot"))
        door = (reads.get("door") or {}).get("door", "unknown")
        if where == "away" or door == "open":
            return None
        door_clause = (
            "the garage door is closed"
            if door == "closed"
            else "the garage door state could not be read"
        )
        return (
            f"{self._car_clause(where)} and {door_clause}. If the car is in the garage, "
            "open the door now or stop the engine with `remote_stop`."
        )

    def _close_warning(self, reads: Reads) -> str | None:
        where = self._where(reads.get("snapshot"))
        signs = self._engine_signs(reads.get("snapshot"), reads.get("activity"))
        if where == "away" or not signs:
            return None
        return (
            f"{self._car_clause(where)} and the engine may be running ({'; '.join(signs)}). "
            "If the car is in the garage, open the door or stop the engine with `remote_stop`."
        )

    def _engine_signs(self, snapshot: dict | None, activity: dict | None) -> list[str]:
        """Every reason to think the engine may be running. Empty means none was found."""
        now = self._clock()
        since = now - RUN_WINDOW.total_seconds()
        if self._stopped_at is not None:
            since = max(since, self._stopped_at)  # a confirmed stop ends earlier starts
        signs = []
        if self._started_at is not None and self._started_at > since:
            signs.append(f"this server sent a remote start at {local_iso(self._started_at)}")
        if activity is None:
            signs.append("Subaru's activity log could not be read")
        else:
            starts = [t for t in _logged_starts(activity) if t > since]
            if starts:
                signs.append(
                    f"Subaru's activity log shows a remote start at {local_iso(max(starts))}"
                )
        if snapshot is None:
            signs.append("the car's ignition state could not be read")
        else:
            ignition = snapshot.get("ignition")
            if ignition != sc.IGNITION_OFF:
                signs.append(f"the car last reported its ignition as {ignition or 'unknown'}")
        return signs


def _logged_starts(activity: dict) -> list[float]:
    """Times of the remote engine starts in Subaru's activity log, as Unix timestamps.
    A failed start counts: on 2026 Outbacks the engine can start anyway."""
    times: list[float] = []
    by_service = activity.get("by_service")
    if not isinstance(by_service, dict):
        raise ValueError("unexpected activity log shape")  # counts as a failed check
    for service, entries in by_service.items():
        if "engine start" not in str(service).lower() or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            moment = from_epoch_ms(entry.get("startTime") or entry.get("eventCreatedTime"))
            if moment is not None:
                times.append(moment.timestamp())
    return times


async def _with_warning(send: Callable[[], Awaitable[dict]], warning: str | None) -> dict:
    """Run the command and attach *warning* to its result. A command that may have
    acted without confirmation (``UNCONFIRMED``) carries it in its error message;
    any other error means nothing happened and passes through unchanged."""
    try:
        result = await send()
    except CarError as exc:
        if warning and exc.code == errors.UNCONFIRMED:
            raise CarError(exc.code, f"{exc.message} Safety warning: {warning}") from None
        raise
    if warning:
        result["safety_warning"] = warning
    return result


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
