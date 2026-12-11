import json
import logging

from subaru_mcp import redact as redact_module
from subaru_mcp.redact import install_log_scrubbing, redact, register_secret

from .conftest import FAKE_PASSWORD, FAKE_PIN, FAKE_USERNAME, FAKE_VIN


def test_redacts_vin_anywhere():
    text = f"GET https://host/selectVehicle.json?vin={FAKE_VIN}&_=1 and again {FAKE_VIN}"
    assert FAKE_VIN not in redact(text)


def test_redacts_pin_in_subarulink_debug_format():
    # subarulink logs request bodies like this at DEBUG.
    body = {"pin": FAKE_PIN, "delay": 0, "vin": FAKE_VIN}
    text = f"POST: url, params=None, json_data={body}"
    out = redact(text)
    assert FAKE_PIN not in out
    assert FAKE_VIN not in out
    assert "delay" in out


def test_redacts_login_form_fields():
    form = {"loginUsername": FAKE_USERNAME, "password": FAKE_PASSWORD, "deviceId": 1700000000}
    text = json.dumps(form)
    out = redact(text)
    assert FAKE_USERNAME not in out
    assert FAKE_PASSWORD not in out
    assert "1700000000" not in out


def test_redacts_bearer_and_cookie():
    out = redact("Authorization: Bearer abc.def-123 Cookie: JSESSIONID=DEADBEEF1234")
    assert "abc.def-123" not in out
    assert "DEADBEEF1234" not in out


def test_registered_secret_is_removed_without_a_key(monkeypatch):
    monkeypatch.setattr(redact_module, "_known_secrets", set())
    register_secret(FAKE_PASSWORD)
    assert FAKE_PASSWORD not in redact(f"upstream said: {FAKE_PASSWORD} is wrong")


def test_short_values_are_not_registered(monkeypatch):
    # A 4-digit PIN must not be replaced globally: it would corrupt odometer text.
    monkeypatch.setattr(redact_module, "_known_secrets", set())
    register_secret(FAKE_PIN)
    assert redact(f"Odometer: 1{FAKE_PIN} miles") == f"Odometer: 1{FAKE_PIN} miles"


def test_ordinary_text_is_untouched():
    text = "Odometer: 4321 miles, range 310 miles, pressure 35.1 psi"
    assert redact(text) == text


def test_log_records_are_scrubbed_including_tracebacks(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("subaru_mcp.test")
    with caplog.at_level(logging.DEBUG, logger="subaru_mcp.test"):
        logger.debug("json_data=%s", {"pin": FAKE_PIN, "vin": FAKE_VIN})
        try:
            raise RuntimeError(f"Invalid PIN! {{'vin': '{FAKE_VIN}', 'pin': '{FAKE_PIN}'}}")
        except RuntimeError:
            logger.exception("call failed for %s", FAKE_VIN)
    rendered = "\n".join(
        f"{record.getMessage()}\n{record.exc_text or ''}" for record in caplog.records
    )
    assert "RuntimeError" in rendered
    assert FAKE_VIN not in rendered
    assert FAKE_PIN not in rendered
    assert all(record.exc_info is None for record in caplog.records)


def test_clean_records_keep_their_arguments_for_formatters_that_read_them(caplog):
    # uvicorn's access formatter unpacks record.args; wiping it broke every request log.
    install_log_scrubbing()
    logger = logging.getLogger("uvicorn.access.test")
    args = ("127.0.0.1:5555", "POST", "/mcp", "1.1", 401)
    with caplog.at_level(logging.INFO, logger="uvicorn.access.test"):
        logger.info('%s - "%s %s HTTP/%s" %d', *args)
    assert caplog.records[-1].args == args


def test_secrets_in_a_logged_url_are_scrubbed_without_losing_the_arguments(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("uvicorn.access.test")
    path = f"/auth/callback?code=gho_abc123&state=xyz789&vin={FAKE_VIN}"
    with caplog.at_level(logging.INFO, logger="uvicorn.access.test"):
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5555", "GET", path, "1.1", 302)
    record = caplog.records[-1]
    assert isinstance(record.args, tuple) and len(record.args) == 5 and record.args[4] == 302
    rendered = record.getMessage()
    for secret in ("gho_abc123", "xyz789", FAKE_VIN):
        assert secret not in rendered
    assert "/auth/callback?code=***" in rendered


def test_a_secret_split_between_template_and_argument_is_still_scrubbed(caplog):
    install_log_scrubbing()
    logger = logging.getLogger("subaru_mcp.test")
    with caplog.at_level(logging.INFO, logger="subaru_mcp.test"):
        logger.info("pin=%s delay=%d", FAKE_PIN, 0)
    assert FAKE_PIN not in caplog.records[-1].getMessage()


def test_oauth_values_in_urls_are_scrubbed():
    out = redact("GET /token?client_secret=abcdef123456&code_verifier=zzz999&keep=1")
    assert "abcdef123456" not in out and "zzz999" not in out and "keep=1" in out


def test_scrub_masks_registered_secrets_in_results():
    from subaru_mcp.redact import register_secret, scrub

    register_secret("a-long-registered-secret")
    assert scrub({"note": ["x a-long-registered-secret y"]}) == {"note": ["x *** y"]}
