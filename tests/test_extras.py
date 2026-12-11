import json

import pytest

from subaru_mcp import errors, extras
from subaru_mcp.errors import CarError
from subaru_mcp.redact import scrub

from .conftest import FAKE_VIN
from .replies import EXTRA_REPLIES, FAKE_SERVICE_KEY


def test_scrub_drops_identifiers_and_masks_vins_at_any_depth():
    dirty = {
        "vin": FAKE_VIN,
        "nested": [{"vehicleKey": 123, "oemCustId": "C-1", "note": f"car {FAKE_VIN} serviced"}],
        "serviceHeaderKey": FAKE_SERVICE_KEY,
        "mileage": 1876,
    }
    assert scrub(dirty) == {"nested": [{"note": "car [VIN] serviced"}], "mileage": 1876}


def test_maintenance_lists_the_next_two_services_in_mileage_order():
    shaped = extras.shape_maintenance(
        EXTRA_REPLIES[extras.MAINTENANCE_SCHEDULE], EXTRA_REPLIES[extras.SERVICE_HISTORY]
    )
    assert shaped["odometer_miles"] == 4321
    assert shaped["schedule"] == "normal"
    assert [s["due_at_miles"] for s in shaped["next_services"]] == [6000, 12000]
    assert shaped["next_services"][0]["miles_remaining"] == 1679
    assert shaped["next_services"][0]["work"] == ["Replace Engine oil", "Replace Engine oil filter"]
    record = shaped["service_history"][0]
    assert record["odometer_miles"] == 1876
    assert record["provider"] == "Dealer"
    assert record["date"].startswith("2026-")
    assert str(FAKE_SERVICE_KEY) not in json.dumps(shaped)


def test_maintenance_skips_completed_and_past_services():
    schedule = json.loads(json.dumps(EXTRA_REPLIES[extras.MAINTENANCE_SCHEDULE]))
    schedule["mileage"] = "6,500"
    schedule["maintenaceScheduleList"][0]["serviceCompletedDate"] = 1790000000000  # 12,000
    shaped = extras.shape_maintenance(schedule, [])
    assert [s["due_at_miles"] for s in shaped["next_services"]] == [18000]


def test_maintenance_survives_an_empty_reply():
    shaped = extras.shape_maintenance(None, None)
    assert shaped["next_services"] == [] and shaped["service_history"] == []


def test_software_updates():
    shaped = extras.shape_software_updates(EXTRA_REPLIES[extras.OTA_CAMPAIGNS])
    assert shaped["updates"] == [
        {
            "name": "Multimedia Software Update",
            "component": "HU",
            "status": "Up-To-Date",
            "started": "22-JUN-26",
            "completed": "26-JUN-26 12:18:23",
            "description": "Multimedia system software update.",
        }
    ]
    assert extras.shape_software_updates(None) == {"updates": []}


def test_remote_activity_counts_events_and_scrubs_them():
    data = json.loads(json.dumps(EXTRA_REPLIES[extras.USAGE_REPORT]))
    data["usageReport"]["Remote Door Unlock"] = [{"vin": FAKE_VIN, "when": 1796000000000}]
    shaped = extras.shape_remote_activity(data)
    assert shaped["total_events"] == 1
    assert shaped["by_service"]["Remote Door Unlock"] == [{"when": 1796000000000}]
    assert shaped["period"]["from"] and shaped["period"]["to"]


def test_a_populated_activity_entry_loses_every_identifier():
    """Shape seen on 2026-12-08, with made-up values. It carries account IDs, the
    car's SIM and phone number, and event IDs built from the VIN."""
    event_id = f"{FAKE_VIN}_1796731130142_22_@NGTP"
    entry = {
        "userId": 1234567890,
        "userIdAlt": "CRM-AAAAA-BBBB",
        "msisdn": "15555550100",
        "iccId": "89010000000000000000",
        "eventId": event_id,
        "serviceEventId": event_id,
        "serviceVin": FAKE_VIN,
        "eventCreatedTime": 1796731130142,
        "serviceType": "REON",
        "status": "Failed",
        "initiator": "USER",
        "failureReason": "NegativeAcknowledge",
        "failureDescription": None,
        "serviceMessageName": "reonStartResponse",
        "latitude": None,
        "longitude": None,
        "startTime": 1796731130142,
        "endTime": 1796731132000,
    }
    data = json.loads(json.dumps(EXTRA_REPLIES[extras.USAGE_REPORT]))
    data["usageReport"]["Remote Engine Start"] = [entry]
    shaped = extras.shape_remote_activity(data)

    (kept,) = shaped["by_service"]["Remote Engine Start"]
    assert kept["status"] == "Failed" and kept["failureReason"] == "NegativeAcknowledge"
    assert kept["eventCreatedTime"] == 1796731130142
    text = json.dumps(shaped)
    for secret in ("1234567890", "CRM-AAAAA", "15555550100", "8901000000", FAKE_VIN, "[VIN]"):
        assert secret not in text, secret


def test_valet_and_alerts_reads_unconfigured_as_none():
    shaped = extras.shape_valet_and_alerts(EXTRA_REPLIES)
    assert shaped["valet_mode"]["status"] == "no valet session on record"
    assert shaped["valet_mode"]["settings"]["speedFence"]["maxSpeedMPS"] == 63
    assert shaped["boundary_alert"] is None
    assert shaped["speed_alert"] is None
    assert shaped["curfew_alert"] is None


def test_capabilities_decodes_known_feature_codes():
    vehicle = {
        "vin": FAKE_VIN,
        "modelYear": "2026",
        "modelName": "Outback",
        "engineSize": 2.5,
        "transCode": "CVT",
        "features": ["RES", "RHSF", "RVFS", "VALET", "RPOI", "WDWSTAT", "g4"],
        "subscriptionFeatures": ["COMPANION", "COMPANION_PLUS"],
    }
    plan = {"telematics_generation": "g4", "remote_services": True, "lock_status": True}
    shaped = extras.shape_capabilities(vehicle, plan)
    supported = shaped["supported"]
    assert supported["remote_engine_start"] and supported["ventilated_front_seats_on_remote_start"]
    assert supported["valet_mode"] and supported["send_destination_to_navigation"]
    assert supported["moonroof_status"] is False
    assert supported["door_lock_status"] is True
    assert shaped["plan"]["packages"] == ["COMPANION", "COMPANION_PLUS"]
    assert FAKE_VIN not in json.dumps(shaped)


# --- through the Car ----------------------------------------------------------------


async def test_extra_reads_use_only_allowlisted_gets_and_validate_first(car, controller):
    await car.read(extras.MAINTENANCE)
    await car.read(extras.SOFTWARE_UPDATES)
    await car.read(extras.REMOTE_ACTIVITY)
    await car.read(extras.VALET_AND_ALERTS)
    connection = controller._connection
    requested = [path for path, _ in connection.requests]
    assert set(requested) == extras.READ_ENDPOINTS
    assert connection.validated == [FAKE_VIN] * 4
    for path, params in connection.requests:
        assert (params == {"vin": FAKE_VIN}) == (path in extras.NEEDS_VIN), path
    assert not any(entry.startswith("update") for entry in controller.calls)


def test_allowlist_holds_no_command_or_write_paths():
    for path in extras.READ_ENDPOINTS:
        assert not any(
            word in path.lower()
            for word in ("execute", "save", "delete", "create", "update", "cancel", "stop")
        ), path


async def test_read_refuses_a_path_off_the_allowlist(car, controller, mysubaru):
    async def operation(vehicle):
        return await vehicle.get("/service/g2/unlock/execute.json")

    with pytest.raises(CarError) as raised:
        await mysubaru.run(operation)
    assert raised.value.code == errors.INTERNAL
    assert controller._connection.requests == []


async def test_required_read_failure_is_service_unavailable(car, controller):
    controller._connection.failing.add(extras.MAINTENANCE_SCHEDULE)
    with pytest.raises(CarError) as raised:
        await car.read(extras.MAINTENANCE)
    assert raised.value.code == errors.SERVICE_UNAVAILABLE


async def test_one_failing_alert_does_not_hide_the_others(car, controller):
    controller._connection.failing.add(extras.SPEED_ALERT)
    shaped = await car.read(extras.VALET_AND_ALERTS)
    assert shaped["speed_alert"] == extras.UNAVAILABLE
    assert shaped["valet_mode"]["settings"] is not None


async def test_capabilities_needs_no_extra_request(car, controller):
    shaped = await car.capabilities()
    assert shaped["supported"]["remote_engine_start"] is True
    assert shaped["supported"]["ventilated_front_seats_on_remote_start"] is True
    assert controller._connection.requests == []
    assert FAKE_VIN not in json.dumps(shaped)
