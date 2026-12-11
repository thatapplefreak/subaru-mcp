"""Read-only MySubaru data that ``subarulink`` has no method for.

Every path here was checked by hand against a 2026 Outback (g4, Companion+) on
2026-12-03: a plain GET that reads data stored on Subaru's servers. None sends
a command, changes a setting, or wakes the car. See ``docs/mysubaru-api.md``.

Each ``Read`` below names the paths one tool needs and how to shape the replies
into what it returns. Replies whose populated shape has not been seen yet (alerts,
valet, activity entries) are passed through after ``scrub`` removes identifiers.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from subaru_mcp.redact import scrub
from subaru_mcp.times import from_epoch_ms

MAINTENANCE_SCHEDULE = "/maintenanceSchedule.json"
SERVICE_HISTORY = "/serviceHistory.json"
OTA_CAMPAIGNS = "/otaCampaigns.json"
USAGE_REPORT = "/usageReport.json"
VALET_STATUS = "/vehicle/valet/status.json"
VALET_SETTINGS = "/service/g2/getValetCustomSettings/fetch.json"
BOUNDARY_ALERT = "/service/g2/geoFence/fetch.json"
SPEED_ALERT = "/service/g2/speedFence/fetch.json"
CURFEW_ALERT = "/service/g2/curfew/fetch.json"

# The only paths Vehicle.get() will request. Nothing a tool caller sends can add to it.
READ_ENDPOINTS = frozenset(
    {
        MAINTENANCE_SCHEDULE,
        SERVICE_HISTORY,
        OTA_CAMPAIGNS,
        USAGE_REPORT,
        VALET_STATUS,
        VALET_SETTINGS,
        BOUNDARY_ALERT,
        SPEED_ALERT,
        CURFEW_ALERT,
    }
)
NEEDS_VIN = frozenset(
    {MAINTENANCE_SCHEDULE, SERVICE_HISTORY, OTA_CAMPAIGNS, USAGE_REPORT, VALET_STATUS}
)
UNAVAILABLE = "UNAVAILABLE"

# Feature codes whose meaning is established by subarulink or by a live reply.
_FEATURES = {
    "remote_engine_start": ("RES",),
    "remote_climate_control": ("RCC", "RESCC"),
    "heated_front_seats_on_remote_start": ("RHSF",),
    "ventilated_front_seats_on_remote_start": ("RVFS",),
    "send_destination_to_navigation": ("RPOI",),
    "valet_mode": ("VALET",),
    "window_status": ("WDWSTAT", "PWAAADWWAP"),
    "moonroof_status": ("MOONSTAT",),
    "tire_pressure": ("TPMS_MIL",),
}


def _date(milliseconds: Any) -> str | None:
    """Epoch milliseconds to a local calendar date."""
    moment = from_epoch_ms(milliseconds)
    return moment.date().isoformat() if moment else None


def _miles(value: Any) -> int | None:
    try:
        return int(str(value).replace(",", "").strip())
    except TypeError, ValueError:
        return None


def shape_capabilities(vehicle: dict, plan: dict) -> dict:
    """What this car and its plan support, from the data returned at login."""
    features = set(vehicle.get("features") or [])
    return {
        "vehicle": {
            "model_year": vehicle.get("modelYear"),
            "model": vehicle.get("modelName"),
            "engine_liters": vehicle.get("engineSize"),
            "transmission": vehicle.get("transCode"),
            "telematics_generation": plan.get("telematics_generation"),
        },
        "plan": {
            "subscription_active": plan.get("subscription_active"),
            "packages": sorted(scrub(vehicle.get("subscriptionFeatures") or [])),
            "remote_services": plan.get("remote_services"),
        },
        "supported": {
            "door_lock_status": plan.get("lock_status"),
            **{name: any(code in features for code in codes) for name, codes in _FEATURES.items()},
        },
        "feature_codes": sorted(features),
    }


def shape_maintenance(schedule: dict | None, history: list | None) -> dict:
    schedule = schedule or {}
    odometer = _miles(schedule.get("mileage"))
    upcoming = []
    for entry in sorted(
        schedule.get("maintenaceScheduleList") or [],  # Subaru's spelling
        key=lambda item: item.get("mileage") or 0,
    ):
        due = entry.get("mileage")
        if due is None or entry.get("serviceCompletedDate"):
            continue
        if odometer is not None and due <= odometer:
            continue
        upcoming.append(
            {
                "service": entry.get("serviceDescription"),
                "due_at_miles": due,
                "miles_remaining": due - odometer if odometer is not None else None,
                "work": entry.get("recommendedMaintenance") or [],
            }
        )
        if len(upcoming) == 2:
            break
    schedule_type = {"N": "normal", "S": "severe"}.get(schedule.get("currentScheduleType"))
    return {
        "odometer_miles": odometer,
        "schedule": schedule_type or schedule.get("currentScheduleType"),
        "next_services": upcoming,
        "note": "Intervals are miles or months, whichever comes first. Low-mileage cars "
        "usually hit the month limit first.",
        "service_history": [
            {
                "date": _date(record.get("serviceDate")),
                "odometer_miles": record.get("mileage"),
                "provider": record.get("serviceProvider"),
                "work": scrub(record.get("notes") or []),
            }
            for record in history or []
        ],
    }


def shape_software_updates(data: dict | None) -> dict:
    campaigns = (data or {}).get("data") or []
    return {
        "updates": [
            {
                "name": item.get("customerFacingName") or item.get("campaignName"),
                "component": item.get("ecuType"),
                "status": item.get("harmanStatus"),
                "started": item.get("startDate"),
                "completed": item.get("completedOnHarman"),
                "description": scrub(item.get("customerFacingCampaignDescription")),
            }
            for item in campaigns
        ]
    }


def shape_remote_activity(data: dict | None) -> dict:
    report = scrub((data or {}).get("usageReport") or {})
    periods = (data or {}).get("reportTimePeriods") or []
    current = next((p for p in periods if p.get("monthsAgo") == (data or {}).get("month")), {})
    return {
        "period": {"from": _date(current.get("startDate")), "to": _date(current.get("endDate"))},
        "total_events": sum(len(events) for events in report.values() if isinstance(events, list)),
        "by_service": report,
    }


def _configured(value: Any) -> Any:
    if value in (None, "", "NO_RECORDS"):
        return None
    return scrub(value)


def shape_valet_and_alerts(replies: dict[str, Any]) -> dict:
    return {
        "valet_mode": {
            "status": _configured(replies.get(VALET_STATUS)) or "no valet session on record",
            "settings": _configured(replies.get(VALET_SETTINGS)),
        },
        "boundary_alert": _configured(replies.get(BOUNDARY_ALERT)),
        "speed_alert": _configured(replies.get(SPEED_ALERT)),
        "curfew_alert": _configured(replies.get(CURFEW_ALERT)),
        "note": "null means nothing is configured.",
    }


# --- what each tool reads -------------------------------------------------------------


@dataclass(frozen=True)
class Read:
    """The allowlisted paths one tool reads, and how their replies become its result.

    With *optional*, a path that fails reads as ``UNAVAILABLE`` instead of failing all.
    """

    paths: tuple[str, ...]
    shape: Callable[[dict[str, Any]], dict]
    optional: bool = False


MAINTENANCE = Read(
    (MAINTENANCE_SCHEDULE, SERVICE_HISTORY),
    lambda r: shape_maintenance(r[MAINTENANCE_SCHEDULE], r[SERVICE_HISTORY]),
)
SOFTWARE_UPDATES = Read((OTA_CAMPAIGNS,), lambda r: shape_software_updates(r[OTA_CAMPAIGNS]))
REMOTE_ACTIVITY = Read((USAGE_REPORT,), lambda r: shape_remote_activity(r[USAGE_REPORT]))
VALET_AND_ALERTS = Read(
    (VALET_STATUS, VALET_SETTINGS, BOUNDARY_ALERT, SPEED_ALERT, CURFEW_ALERT),
    shape_valet_and_alerts,
    optional=True,
)
