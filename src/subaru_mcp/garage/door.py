"""The garage door: status, open, close and activity.

Rules every command follows (see ``docs/meross-garage.md``):

* Read the door first. If it cannot be read, or the opener is offline, nothing is
  sent. If the door is already where it was asked to go, nothing is sent.
* Charge the command budget, then send the command once: over the LAN when the
  pre-check read worked there, else through the Meross cloud. The cloud is used
  after a LAN attempt only when that attempt provably never reached the opener.
* Success only when the door sensor reports the target state within
  ``CONFIRM_TIMEOUT``. Otherwise ``UNCONFIRMED``. Nothing is ever resent.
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
from subaru_mcp.errors import CarError
from subaru_mcp.garage import cloud as cloud_link
from subaru_mcp.garage import local, protocol
from subaru_mcp.garage.activity import (
    COMMAND,
    DOOR_MOVED,
    MONITORING_STARTED,
    MONITORING_STOPPED,
    ActivityLog,
    local_iso,
)
from subaru_mcp.garage.cloud import CloudLink
from subaru_mcp.garage.protocol import DoorState
from subaru_mcp.garage.settings import (
    DeviceRecord,
    GarageSettings,
    MerossCredentials,
    load_device_record,
    save_device_record,
)
from subaru_mcp.wake import WakeBudget

_LOGGER = logging.getLogger(__name__)

CONFIRM_TIMEOUT = 60.0
POLL_INTERVAL = 2.0
# Seconds between cloud connection attempts after a failure, ending at the last.
RETRY_DELAYS = (60, 120, 300, 600, 900)

Target = Literal["open", "closed"]

GAP_NOTE = (
    "Door movements are only recorded while monitoring. Between a monitoring_stopped "
    "entry and the next monitoring_started, the door may have moved without being "
    "recorded; monitoring_started says whether the door changed during the gap."
)


@dataclass(frozen=True)
class Reading:
    door: DoorState
    online: bool
    source: Literal["local", "cloud"]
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


class Garage:
    def __init__(
        self,
        settings: GarageSettings,
        load_credentials: Callable[[], MerossCredentials],
        *,
        cloud_factory: Callable[[MerossCredentials, str], CloudLink] = CloudLink,
        local_client: local.LocalClient | None = None,
        activity: ActivityLog | None = None,
        budget: WakeBudget | None = None,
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
        self._budget = budget or WakeBudget(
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
        self._cloud_problem: str | None = None  # why the cloud is unavailable, for clients
        self._monitor_task: asyncio.Task | None = None
        self._resync_task: asyncio.Task | None = None
        self._watching = False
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
                link = self._cloud_factory(credentials, self._settings.api_base_url)
                record = await link.connect(self._on_push)
            except CarError as exc:
                self._cloud_problem = f"Meross is not configured: {exc.message}"
                _LOGGER.error("Garage: %s", exc.message)
                return
            except cloud_link.LoginRejected as exc:
                self._cloud_problem = (
                    "Meross refused the login, so the cloud is off until the server is "
                    "restarted (retrying could lock the account)."
                )
                _LOGGER.error("Garage: Meross login refused (%s). Not retrying.", exc)
                await link.close()
                return
            except Exception as exc:
                detail = str(exc) if isinstance(exc, cloud_link.CloudError) else type(exc).__name__
                delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                attempt += 1
                self._cloud_problem = "The Meross cloud is not reachable right now."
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
                    self._observe(snapshot.door, "sync")
            elif namespace == protocol.GARAGE_DOOR_STATE and self._device is not None:
                self._observe(protocol.parse_door_push(data, self._device.channel), "push")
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
            except cloud_link.CloudError as exc:
                _LOGGER.info("Garage: resync failed (%s)", exc)
                return
            self._learn_lan_ip(snapshot.lan_ip)
            self._observe(snapshot.door, "sync")

        if self._resync_task is None or self._resync_task.done():
            self._resync_task = asyncio.create_task(resync(), name="garage-resync")

    def _observe(self, door: DoorState, via: str) -> None:
        """Record a door state seen from Meross while connected."""
        if door == "unknown":
            return
        if not self._watching:
            self._watching = True
            changed = None if self._last_door is None else self._last_door != door
            self._activity.append(MONITORING_STARTED, door=door, changed_during_gap=changed)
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
        if device is not None:
            try:
                snapshot = protocol.parse_system_all(await self._local.read(device))
            except local.LocalError as exc:
                _LOGGER.info("Garage: LAN read failed (%s); trying the cloud", exc)
            else:
                return Reading(
                    snapshot.door, True, "local", self._clock(), snapshot.last_changed
                ), True
        return await self._cloud_read(), False

    async def _cloud_read(self) -> Reading:
        cloud = self._cloud
        if cloud is None or not cloud.connected:
            reason = self._cloud_problem or "Not connected to the Meross cloud yet."
            if self._device is None:
                reason += " Run `uv run subaru-mcp-garage-setup` to enable the LAN path."
            raise CarError(
                errors.SERVICE_UNAVAILABLE, f"The opener did not answer on the LAN. {reason}"
            )
        try:
            payload = await cloud.read()
        except cloud_link.Offline:
            return Reading("unknown", False, "cloud", self._clock())
        except cloud_link.CloudError as exc:
            _LOGGER.info("Garage: cloud read failed (%s)", exc)
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "Neither the LAN nor the Meross cloud answered. Try again shortly.",
            ) from None
        snapshot = protocol.parse_system_all(payload)
        self._learn_lan_ip(snapshot.lan_ip)
        return Reading(snapshot.door, True, "cloud", self._clock(), snapshot.last_changed)

    async def status(self) -> dict:
        reading, _ = await self._read()
        return reading.as_result()

    def activity(self, limit: int) -> dict:
        return {
            "entries": self._activity.recent(limit),
            "monitoring_now": self._watching,
            "retention_days": round(self._settings.activity_retention.total_seconds() / 86400),
            "note": GAP_NOTE,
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
            record: dict[str, object] = {"tool": tool, "pre_state": None, "sent": False}
            try:
                result = await self._send_and_confirm(tool, target, record)
            except CarError as exc:
                record["outcome"] = exc.code.lower()
                raise
            except Exception:
                record["outcome"] = "internal_error"
                raise
            else:
                record["outcome"] = result["outcome"]
            finally:
                self._activity.append(COMMAND, **record)
                _LOGGER.info(
                    "Garage command %s: door was %s, sent %s via %s, %s",
                    tool,
                    record["pre_state"],
                    "yes" if record["sent"] else "no",
                    record.get("path", "-"),
                    record.get("outcome"),
                )
            result["command_budget"] = self._budget.summary()
            return result

    async def _send_and_confirm(self, tool: str, target: Target, record: dict) -> dict:
        try:
            reading, lan_works = await self._read()
        except CarError as exc:
            raise CarError(
                exc.code, f"Could not read the door first, so nothing was sent. {exc.message}"
            ) from None
        record["pre_state"] = reading.door
        if not reading.online:
            raise CarError(errors.DEVICE_OFFLINE, "The opener is offline. Nothing was sent.")
        if reading.door == "unknown":
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "The opener did not report the door state, so nothing was sent.",
            )
        if reading.door == target:
            return {
                "command": tool,
                "door": target,
                "already": True,
                "sent": False,
                "outcome": "already",
                "note": f"The door was already {target}. Nothing was sent.",
            }

        self._budget.reserve()
        acknowledged = await self._send_once(target == "open", lan_works, record)
        door, confirmed_at = await self._watch_sensor(target)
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
            "command": tool,
            "door": target,
            "confirmed": True,
            "confirmed_at": local_iso(confirmed_at),
            "outcome": "confirmed",
            "path": record["path"],
        }
        if target == "open":
            result["note"] = "The sensor reports the door is no longer closed."
        if not acknowledged:
            result["note"] = (
                "The opener did not acknowledge the command, but its sensor reports "
                f"the door {target}."
            )
        return result

    async def _send_once(self, target_open: bool, lan_works: bool, record: dict) -> bool:
        """Send the command once. Returns whether the opener acknowledged it."""
        device = self._device
        if lan_works and device is not None:
            record["path"] = "local"
            try:
                await self._local.set_door(device, target_open)
            except local.NotReached as exc:
                _LOGGER.warning("Garage: LAN command never left (%s); using the cloud", exc)
            except local.Rejected:
                record["sent"] = True
                raise CarError(
                    errors.UNCONFIRMED,
                    "The opener answered the command with an error, so the door should not "
                    "have moved. Check `garage_status`.",
                ) from None
            except local.LocalError as exc:
                record["sent"] = True
                _LOGGER.warning("Garage: LAN command not acknowledged (%s)", exc)
                return False
            else:
                record["sent"] = True
                return True
        return await self._send_cloud(target_open, record)

    async def _send_cloud(self, target_open: bool, record: dict) -> bool:
        record["path"] = "cloud"
        cloud, device = self._cloud, self._device
        if cloud is None or not cloud.connected or device is None:
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "The opener cannot be reached on the LAN or through the Meross cloud. "
                "Nothing was sent.",
            )
        try:
            await cloud.set_door(device.channel, target_open)
        except (cloud_link.NotSent, cloud_link.Offline) as exc:
            _LOGGER.warning("Garage: cloud command not sent (%s)", exc)
            raise CarError(
                errors.SERVICE_UNAVAILABLE,
                "The opener cannot be reached on the LAN or through the Meross cloud. "
                "Nothing was sent.",
            ) from None
        except cloud_link.Rejected:
            record["sent"] = True
            raise CarError(
                errors.UNCONFIRMED,
                "The opener answered the command with an error, so the door should not "
                "have moved. Check `garage_status`.",
            ) from None
        except cloud_link.CloudError as exc:
            record["sent"] = True
            _LOGGER.warning("Garage: cloud command not acknowledged (%s)", exc)
            return False
        record["sent"] = True
        return True

    async def _watch_sensor(self, target: Target) -> tuple[DoorState | None, float | None]:
        """Poll until the sensor reports *target*. Returns (last door, time confirmed)."""
        deadline = self._clock() + CONFIRM_TIMEOUT
        last: DoorState | None = None
        while True:
            await self._sleep(POLL_INTERVAL)
            try:
                reading, _ = await self._read()
            except CarError:
                pass
            else:
                last = reading.door
                if last == target:
                    return last, reading.checked_at
            if self._clock() >= deadline:
                return last, None
