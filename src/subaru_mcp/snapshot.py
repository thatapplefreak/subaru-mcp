"""The snapshot: the car's state as Subaru's servers last cached it.

``build`` turns what subarulink returns, plus Subaru's raw replies, into the
dict the tools return. ``view`` cuts out the part one focused tool returns,
always with ``data_freshness``, and says ``UNSUPPORTED`` when the car does not
report that part. Nothing here talks to MySubaru, and no VIN is ever copied in.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import subarulink.const as sc

from subaru_mcp import errors
from subaru_mcp.errors import CarError
from subaru_mcp.times import from_epoch_ms, local_iso

# Dashboard warning systems the car reports on, by MySubaru feature code.
WARNING_LIGHT_NAMES = {
    "ABS_MIL": "Anti-lock brakes",
    "ATF_MIL": "Transmission oil temperature",
    "AWD_MIL": "All-wheel drive",
    "BSDRCT_MIL": "Blind-spot detection / rear cross-traffic alert",
    "CEL_MIL": "Check engine",
    "EBD_MIL": "Electronic brake-force distribution",
    "EOL_MIL": "Engine oil level",
    "EPAS_MIL": "Power steering",
    "EPB_MIL": "Electronic parking brake",
    "ESS_MIL": "EyeSight",
    "ISS_MIL": "Auto start-stop",
    "OPL_MIL": "Oil pressure",
    "RAB_MIL": "Reverse automatic braking",
    "SRH_MIL": "Steering-responsive headlights",
    "SRS_MIL": "Airbag",
    "TEL_MIL": "Telematics",
    "TPMS_MIL": "Tire pressure",
    "VDC_MIL": "Vehicle dynamics control",
    "WASH_MIL": "Washer fluid",
}

_NEVER = datetime(1990, 1, 1, tzinfo=UTC)  # subarulink's "never fetched" is 1980

_UNKNOWN = "UNKNOWN"


def humanize_age(seconds: float) -> str:
    seconds = max(seconds, 0)
    if seconds < 90:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def _state(value: Any) -> str:
    if value is None:
        return _UNKNOWN
    # Subaru reports a shut window or sunroof as "CLOSE"; doors use "CLOSED".
    return "CLOSED" if value == sc.WINDOW_CLOSED else str(value)


def _number(value: Any) -> float | None:
    """Sensor value as a number, or None for missing and sentinel values."""
    if value is None or value in sc.BAD_SENSOR_VALUES:
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _pressure(value: Any) -> float | None:
    number = _number(value)
    return number if number else None  # subarulink reports an unknown tire as 0


def _all_equal(values: list[str], wanted: str) -> bool | None:
    """True if every value is *wanted*, False if any differs, None if any unknown."""
    if not values or any(value in sc.BAD_BINARY_SENSOR_VALUES for value in values):
        return None
    return all(value == wanted for value in values)


def _core(info: dict[str, Any], capabilities: dict[str, Any], now: datetime) -> dict:
    """subarulink's ``VehicleInfo`` as the snapshot dict. No VIN."""
    status = info.get(sc.VEHICLE_STATUS) or {}
    health = info.get(sc.VEHICLE_HEALTH) or {}
    if not status:
        raise CarError(errors.NO_DATA, "MySubaru returned no status data for the vehicle.")

    reported = status.get(sc.TIMESTAMP)
    if isinstance(reported, datetime) and reported.tzinfo is None:
        reported = reported.replace(tzinfo=UTC)
    fetched = info.get(sc.VEHICLE_LAST_FETCH)
    woken = info.get(sc.VEHICLE_LAST_UPDATE)

    recommended = health.get(sc.HEALTH_RECOMMENDED_TIRE_PRESSURE) or {}
    tires = None
    if capabilities.get("tire_pressure"):
        tires = {
            "front_left": _pressure(status.get(sc.TIRE_PRESSURE_FL)),
            "front_right": _pressure(status.get(sc.TIRE_PRESSURE_FR)),
            "rear_left": _pressure(status.get(sc.TIRE_PRESSURE_RL)),
            "rear_right": _pressure(status.get(sc.TIRE_PRESSURE_RR)),
            "recommended_front": recommended.get(sc.HEALTH_RECOMMENDED_TIRE_PRESSURE_FRONT),
            "recommended_rear": recommended.get(sc.HEALTH_RECOMMENDED_TIRE_PRESSURE_REAR),
        }

    doors = {
        "front_left": _state(status.get(sc.DOOR_FRONT_LEFT_POSITION)),
        "front_right": _state(status.get(sc.DOOR_FRONT_RIGHT_POSITION)),
        "rear_left": _state(status.get(sc.DOOR_REAR_LEFT_POSITION)),
        "rear_right": _state(status.get(sc.DOOR_REAR_RIGHT_POSITION)),
        "tailgate": _state(status.get(sc.DOOR_BOOT_POSITION)),
        "hood": _state(status.get(sc.DOOR_ENGINE_HOOD_POSITION)),
    }
    windows = {
        name: _state(status[key])
        for name, key in (
            ("front_left", sc.WINDOW_FRONT_LEFT_STATUS),
            ("front_right", sc.WINDOW_FRONT_RIGHT_STATUS),
            ("rear_left", sc.WINDOW_REAR_LEFT_STATUS),
            ("rear_right", sc.WINDOW_REAR_RIGHT_STATUS),
            ("sunroof", sc.WINDOW_SUNROOF_STATUS),
        )
        if key in status
    }
    locks = {
        "front_left": _state(status.get(sc.LOCK_FRONT_LEFT_STATUS)),
        "front_right": _state(status.get(sc.LOCK_FRONT_RIGHT_STATUS)),
        "rear_left": _state(status.get(sc.LOCK_REAR_LEFT_STATUS)),
        "rear_right": _state(status.get(sc.LOCK_REAR_RIGHT_STATUS)),
        "tailgate": _state(status.get(sc.LOCK_BOOT_STATUS)),
    }
    locks["all_locked"] = _all_equal(list(locks.values()), sc.LOCK_LOCKED)

    odometer = _number(status.get(sc.ODOMETER))
    features = health.get(sc.HEALTH_FEATURES) or {}
    return {
        "vehicle": {
            "model_year": info.get(sc.VEHICLE_MODEL_YEAR),
            "model": info.get(sc.VEHICLE_MODEL_NAME),
            "telematics_generation": capabilities.get("telematics_generation"),
        },
        "plan": {
            "subscription_active": capabilities.get("subscription_active"),
            "remote_services": capabilities.get("remote_services"),
            "remote_engine_start": capabilities.get("remote_engine_start"),
        },
        "data_freshness": {
            "car_last_reported_at": local_iso(reported) if isinstance(reported, datetime) else None,
            "age": humanize_age((now - reported).total_seconds())
            if isinstance(reported, datetime)
            else "unknown",
            "read_from_subaru_at": local_iso(fetched) if fetched and fetched > _NEVER else None,
            "car_last_woken_by_this_server_at": local_iso(woken)
            if woken and woken > _NEVER
            else None,
        },
        "ignition": _state(status.get(sc.VEHICLE_STATE)),
        "odometer_miles": int(odometer) if odometer is not None else None,
        "fuel": {
            "remaining_percent": _number(status.get(sc.REMAINING_FUEL_PERCENT)),
            "range_miles": _number(status.get(sc.DIST_TO_EMPTY)),
            "average_mpg": _number(status.get(sc.AVG_FUEL_CONSUMPTION)),
        },
        "tire_pressure_psi": tires,
        "doors": doors,
        "windows": windows,
        "locks": locks if capabilities.get("lock_status") else None,
        "location": {
            "latitude": status.get(sc.LATITUDE),
            "longitude": status.get(sc.LONGITUDE),
            "valid": bool(status.get(sc.LOCATION_VALID)),
        },
        "warning_lights": {
            "any_active": bool(health.get(sc.HEALTH_TROUBLE)),
            "active": sorted(
                code for code, item in features.items() if item.get(sc.HEALTH_TROUBLE)
            ),
        },
    }


def _enrich(snapshot: dict, raw: dict) -> None:
    """Add details from Subaru's raw replies that subarulink does not parse."""
    location = ((raw.get("locate") or {}).get("data") or {}).get("result") or {}
    reported = from_epoch_ms(location.get("locationTimestamp"))
    if reported:
        snapshot["location"]["reported_at"] = local_iso(reported)

    # subarulink 0.7.21 takes the fuel level from the "condition" reply, whose other
    # numbers were stale on the car this was checked against (the odometer was well
    # behind). Upstream has since switched to vehicleStatus.json; do the same.
    fuel = ((raw.get("vehicleStatus") or {}).get("data") or {}).get("remainingFuelPercent")
    if isinstance(fuel, (int, float)) and not isinstance(fuel, bool):
        snapshot["fuel"]["remaining_percent"] = float(fuel)

    items = ((raw.get("health") or {}).get("data") or {}).get("vehicleHealthItems") or []
    lights = snapshot["warning_lights"]
    lights["systems_monitored"] = len(items) or None
    lights["active"] = [
        {"code": code, "name": WARNING_LIGHT_NAMES.get(code, code)} for code in lights["active"]
    ]


def build(
    info: dict[str, Any],
    capabilities: dict[str, Any],
    raw: dict[str, Any],
    now: datetime,
    *,
    source: str,
    partial: bool = False,
) -> dict:
    """The full snapshot. *source* says whether the car was woken for it.

    *partial* marks a reply subarulink could only partly parse.
    """
    snapshot = _core(info, capabilities, now)
    _enrich(snapshot, raw)
    freshness = snapshot["data_freshness"]
    if partial:
        freshness["partial"] = (
            "MySubaru sent data this server could not fully read. Some fields are missing."
        )
    freshness["source"] = source
    return snapshot


View = Literal["fuel", "odometer", "tire_pressure", "lock_status", "location"]

# Each focused tool's part of the snapshot, and what to say when the car lacks it.
_VIEWS: dict[View, tuple[tuple[str, ...], str | None]] = {
    "fuel": (("fuel",), None),
    "odometer": (("odometer_miles",), None),
    "tire_pressure": (
        ("tire_pressure_psi",),
        "This vehicle does not report tire pressures.",
    ),
    "lock_status": (("locks", "doors"), "This vehicle does not report door lock status."),
    "location": (("location",), None),
}


def view(snapshot: dict, name: View) -> dict:
    """One focused tool's part of *snapshot*, with ``data_freshness`` and any wake budget."""
    keys, unsupported = _VIEWS[name]
    if unsupported is not None and snapshot[keys[0]] is None:
        raise CarError(errors.UNSUPPORTED, unsupported)
    result = {key: snapshot[key] for key in (*keys, "data_freshness")}
    if "wake_budget" in snapshot:
        result["wake_budget"] = snapshot["wake_budget"]
    return result
