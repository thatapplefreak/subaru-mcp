"""Checks against the real ``subarulink`` package, with HTTP replaced by canned JSON.

These guard two things a hand-written fake cannot:

* the methods and argument order this project relies on still exist, and
* a cached ``status`` read only ever requests read endpoints, never a command.
"""

import inspect
import json

import pytest
import subarulink

from subaru_mcp import extras
from subaru_mcp.car import Car
from subaru_mcp.session import MySubaruSession

from .conftest import FAKE_VIN, FakeConnection, FakeController
from .replies import EXTRA_REPLIES

FEATURES = ["g4", "TPMS_MIL", "DOOR_LU_STAT", "RES", "TIF_35", "TIR_33"]

RESPONSES = {
    "/login.json": {
        "success": True,
        "errorCode": None,
        "data": {"deviceRegistered": True, "vehicles": [{"vin": FAKE_VIN}]},
    },
    "/selectVehicle.json": {
        "success": True,
        "errorCode": None,
        "data": {
            "vin": FAKE_VIN,
            "modelYear": "2026",
            "modelName": "Outback",
            "nickname": "Outback",
            "features": FEATURES,
            "subscriptionFeatures": ["COMPANION_PLUS"],
            "subscriptionStatus": "ACTIVE",
        },
    },
    "/validateSession.json": {"success": True, "errorCode": None},
    "/vehicleStatus.json": {
        "success": True,
        "errorCode": None,
        "data": {
            "odometerValue": 4321,
            "eventDateStr": "2026-11-30T16:00+0000",
            "avgFuelConsumptionMpg": 27.4,
            "distanceToEmptyFuelMiles10s": 310,
            "remainingFuelPercent": 62,
            "vehicleStateType": "IGNITION_OFF",
            "tirePressureFrontLeftPsi": 35.1,
            "tirePressureFrontRightPsi": 35.0,
            "tirePressureRearLeftPsi": 33.2,
            "tirePressureRearRightPsi": None,
            "latitude": 39.9440,
            "longitude": -75.1280,
        },
    },
    "/service/g2/condition/execute.json": {
        "success": True,
        "errorCode": None,
        "data": {
            "result": {
                "lastUpdatedTime": "2026-11-30T16:00:15.000+0000",
                # 0.7.21 on PyPI reads the fuel level from here; GitHub HEAD reads it
                # from vehicleStatus.json. Supplying both keeps the test valid for either.
                "remainingFuelPercent": 62,
                "doorBootPosition": "CLOSED",
                "doorEngineHoodPosition": "CLOSED",
                "doorFrontLeftPosition": "CLOSED",
                "doorFrontRightPosition": "CLOSED",
                "doorRearLeftPosition": "CLOSED",
                "doorRearRightPosition": "CLOSED",
                "doorFrontLeftLockStatus": "LOCKED",
                "doorFrontRightLockStatus": "LOCKED",
                "doorRearLeftLockStatus": "LOCKED",
                "doorRearRightLockStatus": "LOCKED",
                "doorBootLockStatus": "UNLOCKED",
                "windowRearLeftStatus": "CLOSE",
                "windowRearRightStatus": "CLOSE",
            }
        },
    },
    "/service/g2/locate/execute.json": {
        "success": True,
        "errorCode": None,
        "data": {"result": {"latitude": 39.9440, "longitude": -75.1280}},
    },
    "/vehicleHealth.json": {
        "success": True,
        "errorCode": None,
        "data": {
            "vehicleHealthItems": [{"featureCode": "TPMS_MIL", "isTrouble": False, "onDates": []}]
        },
    },
    "/service/g2/climatePresetSettings/fetch.json": {
        "success": True,
        "errorCode": None,
        "data": [
            json.dumps({"name": "Auto", "vehicleType": "gas", "presetType": "subaruPreset"}),
            json.dumps({"name": "EV Auto", "vehicleType": "phev", "presetType": "subaruPreset"}),
        ],
    },
    "/service/g2/remoteEngineStartSettings/fetch.json": {
        "success": True,
        "errorCode": None,
        "data": json.dumps([{"name": "Winter Morning", "presetType": "userPreset"}]),
    },
}

RESPONSES |= {
    path: {"success": True, "errorCode": None, "dataName": None, "data": data}
    for path, data in EXTRA_REPLIES.items()
}

# Everything a cached read is allowed to request. Anything else fails the test.
READ_ENDPOINTS = set(RESPONSES)
COMMAND_MARKERS = (
    "lock/",
    "unlock",
    "engineStart",
    "engineStop",
    "hornLights",
    "lightsOnly",
    "vehicleStatus/execute",  # the "locate update" that wakes the car
    "vehicleLocate",
    "phevChargeNow",
    "save.json",
)


class CannedResponse:
    status = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def json(self) -> dict:
        return self._payload


class CannedSession:
    """Looks enough like ``aiohttp.ClientSession`` for subarulink's Connection."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.cookie_jar = type("Jar", (), {"clear": lambda self: None})()
        self.closed = False

    async def _respond(self, method: str, url, **kwargs) -> CannedResponse:
        endpoint = url.path.split("/", 2)[2]  # drop the "/g2vNN" API version prefix
        endpoint = f"/{endpoint}"
        self.requests.append((method, endpoint))
        if endpoint not in RESPONSES:
            raise AssertionError(f"unexpected {method} {endpoint}")
        return CannedResponse(RESPONSES[endpoint])

    async def get(self, url, **kwargs) -> CannedResponse:
        return await self._respond("GET", url, **kwargs)

    async def post(self, url, **kwargs) -> CannedResponse:
        return await self._respond("POST", url, **kwargs)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def real_car(registered, credentials, clock):
    session = CannedSession()
    car = Car(
        MySubaruSession(
            registered,
            credentials_loader=lambda _: credentials,
            http_factory=lambda: session,  # real subarulink.Controller on top
            clock=clock,
        ),
        registered,
    )
    return car, session


async def test_cached_status_uses_only_read_endpoints(real_car):
    car, session = real_car
    snapshot = await car.status()

    requested = {endpoint for _, endpoint in session.requests}
    assert requested <= READ_ENDPOINTS
    for _, endpoint in session.requests:
        assert not any(marker in endpoint for marker in COMMAND_MARKERS), endpoint
    # The only POST is the login itself.
    assert {e for method, e in session.requests if method == "POST"} == {"/login.json"}

    assert snapshot["vehicle"]["telematics_generation"] == "g4"
    assert snapshot["plan"] == {
        "subscription_active": True,
        "remote_services": True,
        "remote_engine_start": True,
    }
    assert snapshot["odometer_miles"] == 4321
    assert snapshot["fuel"]["remaining_percent"] == 62.0
    assert snapshot["tire_pressure_psi"]["rear_right"] is None
    assert snapshot["tire_pressure_psi"]["recommended_front"] == 35
    assert snapshot["locks"]["tailgate"] == "UNLOCKED"
    assert snapshot["locks"]["all_locked"] is False
    assert snapshot["data_freshness"]["age"] == "3 days ago"
    assert FAKE_VIN not in json.dumps(snapshot)


async def test_climate_presets_filter_to_gas_and_user_presets(real_car):
    car, session = real_car
    names = [preset["name"] for preset in await car.climate_presets()]
    assert names == ["Auto", "Winter Morning"]
    assert not any("save" in endpoint for _, endpoint in session.requests)


async def test_extra_reads_work_through_the_real_connection(real_car):
    car, session = real_car
    maintenance = await car.read(extras.MAINTENANCE)
    assert maintenance["next_services"][0]["due_at_miles"] == 6000
    assert (await car.read(extras.SOFTWARE_UPDATES))["updates"][0]["status"] == "Up-To-Date"
    assert (await car.read(extras.REMOTE_ACTIVITY))["total_events"] == 0
    assert (await car.read(extras.VALET_AND_ALERTS))["boundary_alert"] is None

    posts = {endpoint for method, endpoint in session.requests if method == "POST"}
    assert posts == {"/login.json"}  # everything else was a GET
    for _, endpoint in session.requests:
        assert not any(marker in endpoint for marker in COMMAND_MARKERS), endpoint


def test_private_connection_this_project_relies_on_still_exists():
    """session.py reaches into Controller._connection. Fail loudly if subarulink changes it."""
    from subarulink.connection import Connection

    controller = subarulink.Controller(None, "u", "p", 1, "0000", "test")
    assert isinstance(controller._connection, Connection)
    for name in ("get", "validate_session"):
        fake = list(inspect.signature(getattr(FakeConnection, name)).parameters)
        real = list(inspect.signature(getattr(Connection, name)).parameters)
        assert fake == real[: len(fake)], name
        assert inspect.iscoroutinefunction(getattr(Connection, name)), name
    # MySubaruSession._ensure_session() drops the cookie so that the session check logs in again.
    assert list(inspect.signature(Connection.reset_session).parameters) == ["self"]
    assert not inspect.iscoroutinefunction(Connection.reset_session)


def test_fake_controller_matches_the_real_one():
    """Every method the fake offers must exist on subarulink with the same arguments."""
    real = subarulink.Controller
    for name, member in vars(FakeController).items():
        if name.startswith("_"):
            continue
        assert hasattr(real, name), f"subarulink.Controller has no {name}"
        if isinstance(member, property):
            assert isinstance(getattr(real, name), property), name
            continue
        fake_params = list(inspect.signature(member).parameters)
        real_params = list(inspect.signature(getattr(real, name)).parameters)
        assert fake_params == real_params[: len(fake_params)], name
        assert inspect.iscoroutinefunction(member) == inspect.iscoroutinefunction(
            getattr(real, name)
        ), name


def test_controller_constructor_argument_order():
    params = list(inspect.signature(subarulink.Controller.__init__).parameters)
    assert params[1:8] == [
        "websession",
        "username",
        "password",
        "device_id",
        "pin",
        "device_name",
        "country",
    ]
