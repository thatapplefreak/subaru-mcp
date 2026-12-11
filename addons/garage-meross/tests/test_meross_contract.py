"""The parts of meross-iot this add-on uses still exist with the expected shape."""

import inspect

from meross_iot.controller.mixins.garage import GarageOpenerMixin
from meross_iot.http_api import MerossHttpClient
from meross_iot.manager import MerossManager


def test_login_takes_the_arguments_used():
    params = inspect.signature(MerossHttpClient.async_from_user_password).parameters
    assert {"api_base_url", "email", "password"} <= set(params)
    assert callable(MerossHttpClient.async_logout)


def test_manager_and_garage_methods_exist():
    for name in ("async_init", "async_device_discovery", "find_devices", "close"):
        assert callable(getattr(MerossManager, name)), name
    assert "device_class" in inspect.signature(MerossManager.find_devices).parameters
    for name in ("async_open", "async_close", "get_is_open"):
        assert callable(getattr(GarageOpenerMixin, name)), name
