"""Shared fixtures. Everything here is a mock: no test touches the network."""

from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import subarulink
import subarulink.const as sc

from subaru_mcp.budget import Budget
from subaru_mcp.car import Car
from subaru_mcp.config import Settings
from subaru_mcp.credentials import Credentials
from subaru_mcp.private_files import write_private_file
from subaru_mcp.session import MySubaruSession

from .replies import EXTRA_REPLIES, HEALTH_ITEMS, LIVE_FEATURES

FAKE_VIN = "4S4BTGUD0T3000001"  # made-up, used to prove it never leaks
FAKE_USERNAME = "driver@example.com"
FAKE_PASSWORD = "correct-horse-battery"
FAKE_PIN = "4821"
NOW = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
REPORTED = NOW - timedelta(days=3, hours=2)

# Never used by this project at all. The other commands are explicit methods on
# FakeController that fail the test unless ``controls_allowed`` is switched on.
CONTROL_METHODS = ("charge_start", "test_pin")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail loudly if anything tries to open a real connection."""

    def refuse(*args, **kwargs):
        raise AssertionError("tests must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


def vehicle_info() -> dict:
    return {
        sc.VEHICLE_MODEL_YEAR: "2026",
        sc.VEHICLE_MODEL_NAME: "Outback",
        sc.VEHICLE_NAME: "My Outback",
        sc.VEHICLE_FEATURES: ["g4", "TPMS_MIL", "DOOR_LU_STAT", "RES", "TIF_35", "TIR_33"],
        sc.VEHICLE_SUBSCRIPTION_FEATURES: ["COMPANION_PLUS"],
        sc.VEHICLE_SUBSCRIPTION_STATUS: "ACTIVE",
        sc.VEHICLE_STATUS: {
            sc.TIMESTAMP: REPORTED,
            sc.ODOMETER: 4321,
            sc.AVG_FUEL_CONSUMPTION: 27.4,
            sc.DIST_TO_EMPTY: 310,
            sc.REMAINING_FUEL_PERCENT: 62,
            sc.VEHICLE_STATE: sc.IGNITION_OFF,
            sc.TIRE_PRESSURE_FL: 35.1,
            sc.TIRE_PRESSURE_FR: 35.0,
            sc.TIRE_PRESSURE_RL: 33.2,
            sc.TIRE_PRESSURE_RR: 0.0,  # subarulink reports an unknown tire as 0
            sc.DOOR_FRONT_LEFT_POSITION: sc.DOOR_CLOSED,
            sc.DOOR_FRONT_RIGHT_POSITION: sc.DOOR_CLOSED,
            sc.DOOR_REAR_LEFT_POSITION: sc.DOOR_CLOSED,
            sc.DOOR_REAR_RIGHT_POSITION: sc.DOOR_CLOSED,
            sc.DOOR_BOOT_POSITION: sc.DOOR_CLOSED,
            sc.DOOR_ENGINE_HOOD_POSITION: sc.DOOR_CLOSED,
            sc.WINDOW_FRONT_LEFT_STATUS: sc.WINDOW_CLOSED,
            sc.WINDOW_FRONT_RIGHT_STATUS: sc.WINDOW_CLOSED,
            sc.LOCK_FRONT_LEFT_STATUS: sc.LOCK_LOCKED,
            sc.LOCK_FRONT_RIGHT_STATUS: sc.LOCK_LOCKED,
            sc.LOCK_REAR_LEFT_STATUS: sc.LOCK_LOCKED,
            sc.LOCK_REAR_RIGHT_STATUS: sc.LOCK_LOCKED,
            sc.LOCK_BOOT_STATUS: sc.LOCK_LOCKED,
            sc.LATITUDE: 39.9440,
            sc.LONGITUDE: -75.1280,
            sc.LOCATION_VALID: True,
        },
        sc.VEHICLE_HEALTH: {
            sc.HEALTH_RECOMMENDED_TIRE_PRESSURE: {
                sc.HEALTH_RECOMMENDED_TIRE_PRESSURE_FRONT: 35,
                sc.HEALTH_RECOMMENDED_TIRE_PRESSURE_REAR: 33,
            },
            sc.HEALTH_TROUBLE: True,
            sc.HEALTH_FEATURES: {
                "TPMS_MIL": {sc.HEALTH_TROUBLE: True, sc.HEALTH_ONDATE: 1},
                "CEL_MIL": {sc.HEALTH_TROUBLE: False, sc.HEALTH_ONDATE: None},
            },
        },
        sc.VEHICLE_CLIMATE: [
            {
                sc.PRESET_NAME: "Full Heat",
                sc.PRESET_TYPE: "subaruPreset",
                sc.RUNTIME: "10",
                sc.TEMP_F: "85",
                sc.MODE: "feet_window",
                sc.FAN_SPEED: "7",
                "vehicleType": "gas",
            },
            {
                sc.PRESET_NAME: "Winter Morning",
                sc.PRESET_TYPE: sc.PRESET_TYPE_USER,
                sc.RUNTIME: "10",
                sc.TEMP_F: "72",
            },
        ],
        sc.VEHICLE_LAST_FETCH: NOW,
        sc.VEHICLE_LAST_UPDATE: datetime(1980, 1, 2, 1, tzinfo=UTC),
    }


class FakeSession:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeConnection:
    """Stands in for subarulink's private ``Connection``: GET only, canned replies."""

    def __init__(self) -> None:
        self.replies = dict(EXTRA_REPLIES)
        self.requests: list[tuple[str, dict | None]] = []
        self.validated: list[str] = []
        self.failing: set[str] = set()
        self.resets = 0
        self.valid = True
        self.validate_error: Exception | None = None
        self.cookie = True  # False once reset_session() has dropped it

    def reset_session(self) -> None:
        self.resets += 1
        self.cookie = False

    async def validate_session(self, vin: str) -> bool:
        self.validated.append(vin)
        if self.validate_error:
            raise self.validate_error
        if self.valid:
            self.cookie = True
        return self.valid

    async def get(self, url: str, params: dict | None = None) -> dict:
        self.requests.append((url, params))
        if url in self.failing:
            return {"success": False, "errorCode": "may not be empty", "data": None}
        return {"success": True, "errorCode": None, "data": self.replies[url]}

    def __getattr__(self, name: str):
        raise AssertionError(f"connection.{name} must not be used")


class FakeController:
    """Stands in for ``subarulink.Controller``. Control methods always fail the test."""

    def __init__(self, *args, **kwargs) -> None:
        self.init_args = args
        self.init_kwargs = kwargs
        self.calls: list[str] = []
        self.info = vehicle_info()
        self.registered = True
        self.has_vehicle = True
        self.remote = True
        self.res = True
        self.tpms = True
        self.locks = True
        self.update_result = True
        self.connect_error: Exception | None = None
        self.fetch_error: Exception | None = None
        self.methods = {"userName": "d***r@example.com", "phone": "(xxx) xxx-0100"}
        self.accepted_code = "123456"
        self.vins = [FAKE_VIN]
        self.controls_allowed = False
        self.command_result = True
        self.command_error: Exception | None = None
        self.saved_presets: list[dict] | None = None
        self._connection = FakeConnection()
        self.raw = {
            "switchVehicle": {
                "vin": FAKE_VIN,
                "modelYear": "2026",
                "modelName": "Outback",
                "engineSize": 2.5,
                "transCode": "CVT",
                "features": list(LIVE_FEATURES),
                "subscriptionFeatures": ["COMPANION", "Retail4", "COMPANION_PLUS"],
            },
            "locate": {"data": {"result": {"locationTimestamp": 1796256967000, "speed": None}}},
            "health": {"data": {"vehicleHealthItems": list(HEALTH_ITEMS)}},
        }

    def __getattr__(self, name: str):
        if name in CONTROL_METHODS:
            raise AssertionError(f"control endpoint {name}() must not be called")
        raise AttributeError(name)

    # --- commands: every one fails the test unless controls_allowed is set ---------

    async def _control(self, name: str, *details: str) -> bool:
        if not self.controls_allowed:
            raise AssertionError(f"control endpoint {name}() must not be called")
        self.calls.append(":".join((name, *details)))
        if self.command_error:
            raise self.command_error
        return self.command_result

    async def lock(self, vin: str) -> bool:
        return await self._control("lock")

    async def unlock(self, vin: str, door: str = sc.ALL_DOORS) -> bool:
        return await self._control("unlock", door)

    async def horn(self, vin: str) -> bool:
        return await self._control("horn")

    async def horn_stop(self, vin: str) -> bool:
        return await self._control("horn_stop")

    async def lights(self, vin: str) -> bool:
        return await self._control("lights")

    async def lights_stop(self, vin: str) -> bool:
        return await self._control("lights_stop")

    async def remote_start(self, vin: str, preset_name: str) -> bool:
        return await self._control("remote_start", preset_name)

    async def remote_stop(self, vin: str) -> bool:
        return await self._control("remote_stop")

    async def get_user_climate_preset_data(self, vin: str) -> list[dict]:
        return [
            p for p in self.info[sc.VEHICLE_CLIMATE] if p[sc.PRESET_TYPE] == sc.PRESET_TYPE_USER
        ]

    async def update_user_climate_presets(self, vin: str, preset_data: list[dict]) -> bool:
        ok = await self._control("update_user_climate_presets")
        self.saved_presets = preset_data
        return ok

    async def delete_climate_preset_by_name(self, vin: str, preset_name: str) -> bool:
        return await self._control("delete_climate_preset_by_name", preset_name)

    async def connect(self) -> bool:
        self.calls.append("connect")
        if self.connect_error:
            raise self.connect_error
        return self.has_vehicle

    @property
    def device_registered(self) -> bool:
        return self.registered

    @property
    def contact_methods(self) -> dict[str, str]:
        return self.methods

    async def request_auth_code(self, contact_method: str) -> bool:
        self.calls.append(f"request_auth_code:{contact_method}")
        return contact_method in self.methods

    async def submit_auth_code(self, code: str) -> bool:
        self.calls.append("submit_auth_code")
        if code == self.accepted_code:
            self.registered = True
            return True
        return False

    def get_vehicles(self) -> list[str]:
        return list(self.vins)

    def get_model_year(self, vin: str) -> str:
        return self.info[sc.VEHICLE_MODEL_YEAR]

    def get_model_name(self, vin: str) -> str:
        return self.info[sc.VEHICLE_MODEL_NAME]

    def get_api_gen(self, vin: str) -> str:
        return "g4"

    def get_subscription_status(self, vin: str) -> bool:
        return True

    def get_remote_status(self, vin: str) -> bool:
        return self.remote

    def get_res_status(self, vin: str) -> bool:
        return self.res

    def has_tpms(self, vin: str) -> bool:
        return self.tpms

    async def has_lock_status(self, vin: str) -> bool:
        return self.locks

    def invalid_pin_entered(self) -> bool:
        return False

    async def fetch(self, vin: str, force: bool = False) -> bool:
        assert vin == FAKE_VIN
        self.calls.append(f"fetch:force={force}")
        if self.fetch_error:
            raise self.fetch_error
        return True

    async def get_data(self, vin: str) -> dict:
        return self.info

    def get_raw_data(self, vin: str) -> dict:
        return self.raw

    async def update(self, vin: str, force: bool = False) -> bool:
        assert vin == FAKE_VIN
        self.calls.append(f"update:force={force}")
        return self.update_result

    async def list_climate_preset_names(self, vin: str) -> list[str]:
        self.calls.append("list_climate_preset_names")
        if not self.res:
            raise subarulink.VehicleNotSupported("no RES")
        return [preset[sc.PRESET_NAME] for preset in self.info[sc.VEHICLE_CLIMATE]]


class Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, **delta) -> None:
        self.now += timedelta(**delta).total_seconds()


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW.timestamp())


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(config_dir=tmp_path / "config", state_dir=tmp_path / "state")


@pytest.fixture
def registered(settings: Settings) -> Settings:
    """Settings whose device ID file already exists, as after a successful login."""
    write_private_file(settings.device_id_path, "1700000000\n")
    return settings


@pytest.fixture
def credentials() -> Credentials:
    return Credentials(FAKE_USERNAME, FAKE_PASSWORD, FAKE_PIN)


@pytest.fixture
def controller() -> FakeController:
    return FakeController()


@pytest.fixture
def session() -> FakeSession:
    return FakeSession()


@pytest.fixture
def mysubaru(registered, credentials, controller, session, clock) -> MySubaruSession:
    """The MySubaru session, on the fake controller."""

    def factory(*args, **kwargs):
        controller.init_args, controller.init_kwargs = args, kwargs
        return controller

    return MySubaruSession(
        registered,
        credentials_loader=lambda _settings: credentials,
        controller_factory=factory,
        http_factory=lambda: session,
        clock=clock,
    )


@pytest.fixture
def car(mysubaru, registered, clock) -> Car:
    return Car(
        mysubaru,
        registered,
        budget=Budget(
            registered.wake_log_path, registered.wake_cooldown, registered.wake_daily_cap, clock
        ),
    )
