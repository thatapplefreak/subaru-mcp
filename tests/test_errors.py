import subarulink

from subaru_mcp.errors import log_detail

from .conftest import FAKE_PIN, FAKE_VIN

BODY = f"{{'vin': '{FAKE_VIN}', 'pin': '{FAKE_PIN}', 'data': 'anything'}}"


def test_log_detail_keeps_the_http_status_and_nothing_else():
    exc = subarulink.SubaruException(f"HTTP 500: {BODY} <RequestInfo url=...vin={FAKE_VIN}>")
    assert log_detail(exc) == "SubaruException, HTTP 500"


def test_log_detail_keeps_a_plain_api_error_code():
    exc = subarulink.SubaruException(f"Unhandled API error: SXM40012 - {BODY}")
    assert log_detail(exc) == "SubaruException, API error SXM40012"


def test_log_detail_ignores_text_it_does_not_recognise():
    for text in (
        f"Climate preset 'Auto' failed: {BODY}",
        f"Unhandled API error: {FAKE_VIN} - {BODY}",  # a VIN where the code should be
        f"Unhandled API error: {BODY}",
        f"Unexpected response: {BODY}",
        "",
    ):
        assert log_detail(subarulink.SubaruException(text)) == "SubaruException", text
    assert log_detail(TimeoutError()) == "TimeoutError"
