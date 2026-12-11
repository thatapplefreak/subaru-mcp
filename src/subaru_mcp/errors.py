"""Error codes returned to MCP clients as ``[CODE] message``.

Messages are fixed strings written here. Text from ``subarulink`` exceptions is
never forwarded: those messages can embed raw API responses, request URLs
(which carry the VIN) and the PIN.
"""

from __future__ import annotations

import re

import subarulink

from subaru_mcp.redact import VIN_RE

UNSUPPORTED = "UNSUPPORTED"
AUTH_NOT_CONFIGURED = "AUTH_NOT_CONFIGURED"
AUTH_FAILURE = "AUTH_FAILURE"
DEVICE_2FA_REQUIRED = "DEVICE_2FA_REQUIRED"
PIN_INVALID = "PIN_INVALID"
WAKE_BUDGET = "WAKE_BUDGET"
COMMAND_BUDGET = "COMMAND_BUDGET"
UNCONFIRMED = "UNCONFIRMED"
INVALID_PRESET = "INVALID_PRESET"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
VEHICLE_UNAVAILABLE = "VEHICLE_UNAVAILABLE"
DEVICE_OFFLINE = "DEVICE_OFFLINE"
NO_DATA = "NO_DATA"
TIMEOUT = "TIMEOUT"
INTERNAL = "INTERNAL"


class CarError(Exception):
    """A failure that is safe to show to an MCP client."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


_HTTP_STATUS_RE = re.compile(r"^HTTP (\d{3})\b")
_API_ERROR_RE = re.compile(r"^Unhandled API error: ([A-Za-z0-9_.-]{1,60})(?= - |$)")


def log_detail(exc: BaseException) -> str:
    """What kind of failure this was, for the local log only.

    Only an HTTP status number or an API error code of a known shape is taken
    from the exception. The rest of its text is never used: it can hold raw
    responses, the VIN and the PIN.
    """
    text = str(exc)
    if match := _HTTP_STATUS_RE.match(text):
        return f"{type(exc).__name__}, HTTP {match.group(1)}"
    if (match := _API_ERROR_RE.match(text)) and not VIN_RE.search(match.group(1)):
        return f"{type(exc).__name__}, API error {match.group(1)}"
    return type(exc).__name__


def translate(exc: BaseException) -> CarError:
    """Map any exception to a ``CarError`` with a fixed, secret-free message."""
    if isinstance(exc, CarError):
        return exc
    if isinstance(exc, subarulink.VehicleNotSupported):
        return CarError(
            UNSUPPORTED,
            "The vehicle or its MySubaru plan does not support this.",
        )
    if isinstance(exc, (subarulink.InvalidPIN, subarulink.PINLockoutProtect)):
        return CarError(
            PIN_INVALID,
            "MySubaru rejected the PIN. Further remote requests are blocked until "
            "the PIN is corrected and the server restarted.",
        )
    if isinstance(exc, subarulink.InvalidCredentials):
        # subarulink reuses InvalidCredentials for "this device still needs 2FA".
        text = str(exc)
        if "2FA" in text or "DEVICE_NOT_AUTHENTICATED" in text:
            return CarError(
                DEVICE_2FA_REQUIRED,
                "This device is not registered with MySubaru. Run `uv run subaru-mcp-login`.",
            )
        return CarError(
            AUTH_FAILURE,
            "MySubaru rejected the login. Not retrying until the server is restarted, "
            "to avoid locking the account.",
        )
    if isinstance(exc, subarulink.IncompleteCredentials):
        return CarError(AUTH_NOT_CONFIGURED, "MySubaru credentials are incomplete.")
    if isinstance(exc, subarulink.RemoteServiceFailure):
        return CarError(
            VEHICLE_UNAVAILABLE,
            "The car did not confirm the request. Nothing is known to have changed.",
        )
    if isinstance(exc, subarulink.SubaruException):
        return CarError(SERVICE_UNAVAILABLE, "The MySubaru service returned an error.")
    if isinstance(exc, TimeoutError):
        return CarError(TIMEOUT, "The MySubaru service did not answer in time.")
    return CarError(INTERNAL, "Unexpected internal error. See the server log.")
