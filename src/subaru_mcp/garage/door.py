"""The garage door: status, open, close and activity.

Rules every command follows (see ``docs/meross-garage.md``):

* Read the door first. If it cannot be read, or the opener is offline, nothing is
  sent. If the door is already where it was asked to go, nothing is sent.
* Charge the command budget, then send the command once: over the LAN when the
  pre-check read worked there, else through the Meross cloud. The cloud is used
  after a LAN attempt only when that attempt provably never left this machine.
  A command that was never sent gets its budget charge back.
* Success only when the door sensor reports the target state within
  ``CONFIRM_TIMEOUT`` of sending. Otherwise ``UNCONFIRMED``. Nothing is resent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from meross_iot.utilities.mqtt import generate_client_and_app_id

from subaru_mcp import errors
from subaru_mcp.budget import Budget
from subaru_mcp.errors import CarError
from subaru_mcp.garage import cloud as cloud_link
from subaru_mcp.garage import local, protocol
from subaru_mcp.garage.activity import (
    COMMAND,
    DOOR_EVENTS_VERIFIED,
    DOOR_MOVED,
    MONITORING_STARTED,
    MONITORING_STOPPED,
    ActivityLog,
)
from subaru_mcp.garage.cloud import CloudLink
from subaru_mcp.garage.protocol import (
    DoorPath,
    DoorState,
    MaybeSent,
    NotSent,
    Offline,
    Rejected,
    SendError,
)
from subaru_mcp.garage.settings import (
    DeviceRecord,
    GarageSettings,
    MerossCredentials,
    load_device_record,
    save_device_record,
)
from subaru_mcp.times import local_iso

_LOGGER = logging.getLogger(__name__)

CONFIRM_TIMEOUT = 60.0
POLL_INTERVAL = 2.0
# After the LAN fails, reads go straight to the cloud for this long.
LAN_RETRY_AFTER = 60.0
# Seconds between cloud connection attempts after a failure, ending at the last.
RETRY_DELAYS = (60, 120, 300, 600, 900)

Target = Literal["open", "closed"]
Path = Literal["local", "cloud"]

GAP_NOTE = (
    "Door movements are only recorded while monitoring. Between a monitoring_stopped "
    "entry and the next monitoring_started, the door may have moved without being "
    "recorded; monitoring_started says whether the door changed during the gap."
)
UNVERIFIED_NOTE = (
    " The opener has not yet been seen sending a door event, so even while "
    "monitoring a movement is only recorded if something read the door afterwards. "
    "Do not conclude the door did not move."
)


@dataclass(frozen=True)
class Reading:
    door: DoorState
    online: bool
    source: Path
    checked_at: float
    last_changed: datetime | None = None

    def as_result(self) -> dict:
        result: dict[str, object] = {
            "door": self.door,
            "online": self.online,
            "checked_at": local_iso(self.checked_at),
        }
        if self.last_changed is not None:
            result["last_changed"] = self.last_changed.isoformat(timespec="seconds")
        result["source"] = self.source
        return result


@dataclass
class CommandAttempt:
    """One ``garage_open`` or ``garage_close`` call, as the audit trail records it."""

    tool: str
    target: Target
    pre_state: DoorState | None = None
    sent: bool = False
    path: Path | None = None
    outcome: str = "internal_error"

    def entry(self) -> dict:
        return {
            "tool": self.tool,
            "pre_state": self.pre_state,
            "sent": self.sent,
            "path": self.path,
            "outcome": self.outcome,
        }


class Garage:
    def __init__(
        self,
        settings: GarageSettings,
        load_credentials: Callable[[], MerossCredentials],
        *,
        cloud_factory: Callable[[MerossCredentials], CloudLink] = CloudLink,
        local_client: local.LocalClient | None = None,
        activity: ActivityLog | None = None,
        budget: Budget | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self.controls_enabled = settings.enable_controls
        self._load_credentials = load_credentials
        self._cloud_factory = cloud_factory
        self._local = local_client or local.LocalClient(app_id=generate_client_and_app_id()[0])
        self._activity = activity or ActivityLog(
            settings.activity_path, settings.activity_retention, clock
        )
        self._budget = budget or Budget(
            settings.command_log_path,
            settings.command_cooldown,
            settings.command_daily_cap,
            clock,
            noun="command",
            code=errors.COMMAND_BUDGET,
            reason="so the door cannot be cycled over and over",
        )
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()

        self._device: DeviceRecord | None = None
        self._cloud: CloudLink | None = None
        self._cloud_problem: CarError | None = None  # why the cloud is unavailable
        self._lan_retry_at = 0.0
        self._monitor_task: asyncio.Task | None = None
        self._resync_task: asyncio.Task | None = None
        self._watching = False
        self._door_events_verified = False
        self._last_door: DoorState | None = None

    # --- lifecycle --------------------------------------------------------------------

    async def start(self) -> None:
        """Load the cached device, close any gap left by a crash, start monitoring."""
        try:
            self._device = load_device_record(self._settings.device_path)
        except CarError as exc:
            _LOGGER.error("Garage: %s", exc.message)
        self._activity.prune()
        self._recover_log()
        self._monitor_task = asyncio.create_task(self._monitor(), name="garage-monitor")

    async def shutdown(self) -> None:
        self._stop_watching("server stopped")
        for task in (self._monitor_task, self._resync_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self._cloud is not None:
            await self._cloud.close()
            self._cloud = None

    def _recover_log(self) -> None:
        entries = self._activity.entries()
        doors = [e["door"] for e in entries if e.get("door") in ("open", "closed")]
        self._last_door = doors[-1] if doors else None
        self._door_events_verified = any(
            e.get("event") == DOOR_EVENTS_VERIFIED or e.get("door_events_verified") is True
            for e in entries
        )
        markers = [e for e in entries if e.get("event") in (MONITORING_STARTED, MONITORING_STOPPED)]
        if markers and markers[-1]["event"] == MONITORING_STARTED:
            self._activity.append(
                MONITORING_STOPPED,
                reason="server stopped unexpectedly",
                coverage_lost_after=local_iso(entries[-1]["t"]),
            )

    async def _monitor(self) -> None:
        """Connect to Meross, retrying with backoff. meross-iot reconnects after that."""
        attempt = 0
        while True:
            link = None
            try:
                credentials = await asyncio.to_thread(self._load_credentials)
                link = self._cloud_factory(credentials)
                record = await link.connect(self._on_push)
            except CarError as exc:
                self._cloud_problem = CarError(exc.code, f"Meross is not configured: {exc.message}")
                _LOGGER.error("Garage: %s", exc.message)
                return
            except cloud_link.LoginRejected as exc:
                self._cloud_problem = CarError(
                    errors.AUTH_FAILURE,
                    "Meross refused the login, so the cloud is off until the server is "
                    "restarted (retrying could lock the account).",
                )
                _LOGGER.error("Garage: Meross login refused (%s). Not retrying.", exc)
                await link.close()
                return
            except Exception as exc:
                detail = str(exc) if isinstance(exc, cloud_link.CloudError) else type(exc).__name__
                delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                attempt += 1
                self._cloud_problem = CarError(
                    errors.SERVICE_UNAVAILABLE, "The Meross cloud is not reachable right now."
                )
                _LOGGER.warning(
                    "Garage: Meross connection failed (%s). Retry in %ss", detail, delay
                )
                if link is not None:
                    await link.close()
                await self._sleep(delay)
                continue
            self._cloud = link
            self._cloud_problem = None
            self._adopt(record)
            _LOGGER.info(
                "Garage: connected to Meross. Opener %s, hardware %s, firmware %s, %s",
                record.model,
                record.hardware_version,
                record.firmware_version,
                "encrypted LAN" if record.encrypted else "plain LAN",
            )
            return

    def _adopt(self, record: DeviceRecord) -> None:
        if record == self._device:
            return
        if self._device is not None and record.lan_ip != self._device.lan_ip:
            _LOGGER.info("Garage: the opener's LAN address changed; using the new one")
            self._lan_retry_at = 0.0
        self._device = record
        try:
            save_device_record(self._settings.device_path, record)
        except OSError as exc:  # keep working from memory; the next start relearns it
            _LOGGER.error("Garage: device record not saved (%s)", type(exc).__name__)

    def _learn_lan_ip(self, lan_ip: str | None) -> None:
        if lan_ip and self._device is not None and lan_ip != self._device.lan_ip:
            self._adopt(replace(self._device, lan_ip=lan_ip))

    # --- monitoring -------------------------------------------------------------------

    async def _on_push(self, namespace: str, data: dict) -> None:
        try:
            if namespace == protocol.SYSTEM_ONLINE:
                status = (data.get("online") or {}).get("status")
                if status == 1:
                    self._schedule_resync()
                else:
                    reason = "Meross connection lost" if status == -1 else "opener offline"
                    self._stop_watching(reason)
            elif namespace == protocol.SYSTEM_ALL:
                snapshot = protocol.parse_system_all(data)
                self._learn_lan_ip(snapshot.lan_ip)
                if snapshot.online is False:
                    self._stop_watching("opener offline")
                else:
                    self._observe(snapshot.door, "sync", start=True)
            elif namespace == protocol.GARAGE_DOOR_STATE and self._device is not None:
                door = protocol.parse_door_push(data, self._device.channel)
                if door != "unknown" and not self._door_events_verified:
                    self._door_events_verified = True
                    self._activity.append(DOOR_EVENTS_VERIFIED)
                    _LOGGER.info("Garage: the opener sends door events")
                self._observe(door, "push", start=True)
        except Exception as exc:  # a bad push must not break the library's dispatcher
            _LOGGER.error("Garage: push not handled (%s)", type(exc).__name__)

    def _schedule_resync(self) -> None:
        """The opener came back online: read it to restart monitoring."""

        async def resync() -> None:
            cloud = self._cloud
            if cloud is None:
                return
            try:
                snapshot = protocol.parse_system_all(await cloud.read())
            except SendError as exc:
                _LOGGER.info("Garage: resync failed (%s)", exc)
                return
            self._learn_lan_ip(snapshot.lan_ip)
            self._observe(snapshot.door, "sync", start=True)

        if self._resync_task is None or self._resync_task.done():
            self._resync_task = asyncio.create_task(resync(), name="garage-resync")

    def _observe(self, door: DoorState, via: str, *, start: bool = False) -> None:
        """Record a door state. Only Meross events (*start*) begin a monitoring window;
        reads only add to a window that is already open."""
        if door == "unknown":
            return
        if not self._watching:
            if not start:
                return
            self._watching = True
            changed = None if self._last_door is None else self._last_door != door
            self._activity.append(
                MONITORING_STARTED,
                door=door,
                changed_during_gap=changed,
                door_events_verified=self._door_events_verified,
            )
            _LOGGER.info("Garage: monitoring started, door %s", door)
        elif door != self._last_door:
            self._activity.append(DOOR_MOVED, door=door, previous=self._last_door, via=via)
            _LOGGER.info("Garage: door now %s (%s)", door, via)
        self._last_door = door

    def _stop_watching(self, reason: str) -> None:
        if self._watching:
            self._watching = False
            self._activity.append(MONITORING_STOPPED, reason=reason)
            _LOGGER.info("Garage: monitoring stopped (%s)", reason)

    # --- reads ------------------------------------------------------------------------

    async def _read(self) -> tuple[Reading, bool]:
        """Read the opener, LAN first. Returns the reading and whether the LAN worked."""
        device = self._device
        if device is not None and self._clock() >= self._lan_retry_at:
            try:
                snapshot = protocol.parse_system_all(
                    await local.LanPath(self._local, device).read()
                )
            except SendError as exc:
                self._lan_retry_at = self._clock() + LAN_RETRY_AFTER
                _LOGGER.info("Garage: LAN read failed (%s); using the cloud", exc)
            else:
                self._lan_retry_at = 0.0
                reading = Reading(
                    snapshot.door, True, "local", self._clock(), snapshot.last_changed
                )
                self._observe(reading.door, "read")
                return reading, True
        return await self._cloud_read(), False

    async def _cloud_read(self) -> Reading:
        cloud = self._cloud
        if cloud is None or not cloud.connected:
            problem = self._cloud_problem or CarError(
                errors.SERVICE_UNAVAILABLE, "Not connected to the Meross cloud yet."
            )
            message = f"The opener did not answer on the LAN. {problem.message}"
            if self._device is None:
                message += " Run `uv run subaru-mcp-garage-setup` to enable the LAN path."
            raise CarError(problem.code, message)
        try:
            payload = await cloud.read()
        except Offline:
            return Reading("unknown", False, "cloud", self._clock())
        except SendError as exc:
            _LOGGER.info("Garage: cloud read failed (%s)", exc)
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "Neither the LAN nor the Meross cloud answered. Try again shortly.",
            ) from None
        snapshot = protocol.parse_system_all(payload)
        self._learn_lan_ip(snapshot.lan_ip)
        reading = Reading(snapshot.door, True, "cloud", self._clock(), snapshot.last_changed)
        self._observe(reading.door, "read")
        return reading

    async def status(self) -> dict:
        reading, _ = await self._read()
        return reading.as_result()

    def activity(self, limit: int) -> dict:
        return {
            "entries": self._activity.recent(limit),
            "monitoring_now": self._watching,
            "door_events_verified": self._door_events_verified,
            "retention_days": round(self._settings.activity_retention.total_seconds() / 86400),
            "note": GAP_NOTE + ("" if self._door_events_verified else UNVERIFIED_NOTE),
        }

    # --- commands ---------------------------------------------------------------------

    async def open(self) -> dict:
        return await self._operate("garage_open", "open")

    async def close(self) -> dict:
        return await self._operate("garage_close", "closed")

    async def _operate(self, tool: str, target: Target) -> dict:
        if not self.controls_enabled:
            raise CarError(
                errors.UNSUPPORTED,
                "Garage controls are disabled. Set MEROSS_ENABLE_CONTROLS=true to allow them.",
            )
        async with self._lock:  # one door command at a time
            attempt = CommandAttempt(tool, target)
            try:
                result = await self._send_and_confirm(attempt)
                attempt.outcome = result["outcome"]
            except CarError as exc:
                attempt.outcome = exc.code.lower()
                raise
            finally:
                self._activity.append(COMMAND, **attempt.entry())
                _LOGGER.info(
                    "Garage command %s: door was %s, sent %s via %s, %s",
                    tool,
                    attempt.pre_state,
                    "yes" if attempt.sent else "no",
                    attempt.path or "-",
                    attempt.outcome,
                )
            result["command_budget"] = self._budget.summary()
            return result

    async def _send_and_confirm(self, attempt: CommandAttempt) -> dict:
        target = attempt.target
        try:
            reading, lan_works = await self._read()
        except CarError as exc:
            raise CarError(
                exc.code, f"Could not read the door first, so nothing was sent. {exc.message}"
            ) from None
        attempt.pre_state = reading.door
        if not reading.online:
            raise CarError(errors.DEVICE_OFFLINE, "The opener is offline. Nothing was sent.")
        if reading.door == "unknown":
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "The opener did not report the door state, so nothing was sent.",
            )
        if reading.door == target:
            return {
                "command": attempt.tool,
                "door": target,
                "already": True,
                "sent": False,
                "outcome": "already",
                "note": f"The door was already {target}. Nothing was sent.",
            }

        try:
            with self._budget.spend(refund_on=(NotSent,)):
                deadline = self._clock() + CONFIRM_TIMEOUT
                acknowledged = await self._send_once(attempt, lan_works)
        except NotSent as exc:
            _LOGGER.warning("Garage: command not sent (%s)", exc)
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "The opener cannot be reached on the LAN or through the Meross cloud. "
                "Nothing was sent.",
            ) from None
        except Rejected:
            last = await self._door_now()
            raise CarError(
                errors.UNCONFIRMED,
                "The opener answered the command with an error, so the door should not "
                f"have moved (last reading: {last}). Check `garage_status`.",
            ) from None

        door, confirmed_at = await self._watch_sensor(target, deadline)
        if confirmed_at is None:
            hint = (
                " It may have stopped or reversed for an obstruction." if target == "closed" else ""
            )
            raise CarError(
                errors.UNCONFIRMED,
                f"The door sensor did not report {target} within {CONFIRM_TIMEOUT:.0f} seconds "
                f"(last reading: {door or 'none'}).{hint} The command was sent once and will "
                "not be resent. Check `garage_status`.",
            )
        result = {
            "command": attempt.tool,
            "door": target,
            "confirmed": True,
            "confirmed_at": local_iso(confirmed_at),
            "outcome": "confirmed",
            "path": attempt.path,
        }
        if target == "open":
            result["note"] = "The sensor reports the door is no longer closed."
        if not acknowledged:
            result["note"] = (
                "The opener did not acknowledge the command, but its sensor reports "
                f"the door {target}."
            )
        return result

    def _command_paths(self, lan_works: bool) -> list[DoorPath]:
        """The paths to try, in order: the LAN only if the pre-check read worked there."""
        paths: list[DoorPath] = []
        if lan_works and self._device is not None:
            paths.append(local.LanPath(self._local, self._device))
        if self._cloud is not None and self._cloud.connected:
            paths.append(self._cloud)
        return paths

    async def _send_once(self, attempt: CommandAttempt, lan_works: bool) -> bool:
        """Send the command once. Returns whether the opener acknowledged it.

        The next path is tried only when the last one provably never sent it.
        Raises ``NotSent`` when no path delivered it, ``Rejected`` when the opener
        answered with an error.
        """
        for path in self._command_paths(lan_works):
            try:
                return await self._send_via(attempt, path)
            except NotSent as exc:
                _LOGGER.warning("Garage: %s command never left (%s)", path.name, exc)
        raise NotSent("no path to the opener")

    async def _send_via(self, attempt: CommandAttempt, path: DoorPath) -> bool:
        attempt.path = path.name
        try:
            await path.set_door(attempt.target == "open")
        except NotSent:
            attempt.path = None
            raise
        except Rejected:
            attempt.sent = True
            raise
        except MaybeSent as exc:
            attempt.sent = True
            _LOGGER.warning("Garage: %s command not acknowledged (%s)", path.name, exc)
            return False
        attempt.sent = True
        return True

    async def _door_now(self) -> DoorState:
        try:
            reading, _ = await self._read()
        except CarError:
            return "unknown"
        return reading.door

    async def _watch_sensor(
        self, target: Target, deadline: float
    ) -> tuple[DoorState | None, float | None]:
        """Poll until the sensor reports *target* or *deadline* passes.

        Returns (last door seen, time confirmed or None). Each read is cut off at
        the deadline, so a slow LAN or cloud cannot stretch the wait.
        """
        last: DoorState | None = None
        while (remaining := deadline - self._clock()) > 0:
            await self._sleep(min(POLL_INTERVAL, remaining))
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    reading, _ = await self._read()
            except CarError, TimeoutError:
                continue
            last = reading.door
            if last == target:
                return last, reading.checked_at
        return last, None
