import stat

import pytest
import subarulink

from subaru_mcp import errors
from subaru_mcp.credentials import load_device_id
from subaru_mcp.errors import CarError
from subaru_mcp.login import run_login

from .conftest import FAKE_PASSWORD, FAKE_PIN, FAKE_USERNAME, FAKE_VIN


class Terminal:
    """Scripted stand-in for input() and print()."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.lines: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt: {prompt}")
        return self.answers.pop(0)

    def say(self, line: str) -> None:
        self.lines.append(line)

    @property
    def output(self) -> str:
        return "\n".join(self.lines + self.prompts)


@pytest.fixture
def login(settings, credentials, controller, session):
    async def run(terminal: Terminal, loader=None) -> int:
        return await run_login(
            settings,
            ask=terminal.ask,
            say=terminal.say,
            credentials_loader=loader or (lambda _: credentials),
            controller_factory=lambda *a, **k: controller,
            session_factory=lambda: session,
        )

    return run


async def test_first_run_registers_the_device_with_2fa(login, settings, controller, session):
    controller.registered = False
    terminal = Terminal("2", "123456")  # send to phone, then the code
    assert await login(terminal) == 0
    assert controller.calls == ["connect", "request_auth_code:phone", "submit_auth_code"]
    assert "Device registered" in terminal.output
    assert load_device_id(settings) is not None
    assert stat.S_IMODE(settings.device_id_path.stat().st_mode) == 0o600
    assert session.closed


async def test_reports_plan_capabilities_without_the_vin(login, controller):
    controller.res = False
    terminal = Terminal()
    assert await login(terminal) == 0
    assert "2026 Outback" in terminal.output
    assert "Telematics generation:       g4" in terminal.output
    assert "Remote engine start:         no" in terminal.output
    for secret in (FAKE_VIN, FAKE_PASSWORD, FAKE_USERNAME, FAKE_PIN):
        assert secret not in terminal.output


async def test_already_registered_device_needs_no_code(login, controller):
    terminal = Terminal()
    assert await login(terminal) == 0
    assert controller.calls == ["connect"]
    assert "already registered" in terminal.output


async def test_existing_device_id_is_reused(login, registered, controller):
    await login(Terminal())
    assert load_device_id(registered) == 1700000000


async def test_single_contact_method_is_not_prompted(login, controller):
    controller.registered = False
    controller.methods = {"userName": "d***r@example.com"}
    terminal = Terminal("123456")
    assert await login(terminal) == 0
    assert "request_auth_code:userName" in controller.calls


async def test_three_wrong_codes_fails(login, controller):
    controller.registered = False
    terminal = Terminal("1", "000000", "111111", "222222")
    assert await login(terminal) == 1
    assert controller.calls.count("submit_auth_code") == 3
    assert "Too many failed attempts" in terminal.output


async def test_login_never_wakes_or_commands_the_car(login, controller):
    controller.registered = False
    await login(Terminal("1", "123456"))
    assert not any(call.startswith(("update", "fetch")) for call in controller.calls)


async def test_bad_password_prints_a_fixed_message(login, controller, session):
    controller.connect_error = subarulink.InvalidCredentials(
        f"InvalidCredentials {FAKE_USERNAME} {FAKE_PASSWORD}"
    )
    terminal = Terminal()
    assert await login(terminal) == 1
    assert "[AUTH_FAILURE]" in terminal.output
    assert FAKE_PASSWORD not in terminal.output and FAKE_USERNAME not in terminal.output
    assert session.closed


async def test_missing_secrets_stops_before_any_network_call(login, settings, controller):
    def loader(_):
        raise CarError(errors.AUTH_NOT_CONFIGURED, "Missing SUBARU_USERNAME.")

    terminal = Terminal()
    assert await login(terminal, loader) == 1
    assert "[AUTH_NOT_CONFIGURED]" in terminal.output
    assert controller.calls == []
    assert load_device_id(settings) is None  # nothing created on a failed precheck


async def test_no_pin_is_called_out(login, controller, settings, session):
    from subaru_mcp.credentials import Credentials

    terminal = Terminal()
    code = await login(terminal, lambda _: Credentials(FAKE_USERNAME, FAKE_PASSWORD, None))
    assert code == 0
    assert "SUBARU_PIN is not set" in terminal.output
