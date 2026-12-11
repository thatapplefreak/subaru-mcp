"""Scrub credentials, tokens and VINs from text, from every log record and from tool results."""

from __future__ import annotations

import logging
import re
import traceback
from typing import Any

_SENSITIVE_KEYS = (
    "password|passwd|passwordToken|pin|token|pushToken|secret|cookie|set-cookie|"
    "authorization|vin|selectedVin|loginUsername|username|deviceId|"
    "verificationCode|JSESSIONID|sessionId"
)
# key=value, key: value, 'key': 'value', "key": "value"
_KV_RE = re.compile(
    rf"""(?ix)
    (?P<q>["']?)\b(?P<key>{_SENSITIVE_KEYS})(?P=q)
    \s*[=:]\s*
    (?P<value>"[^"]*"|'[^']*'|[^\s,;&}}\])]+)
    """
)
# 17-character VIN alphabet (no I, O, Q). Lookarounds rather than \b, because Subaru's
# serviceRequestId is "<VIN>_<timestamp>_..." and "_" does not end a word.
VIN_RE = re.compile(r"(?<![A-Za-z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
# OAuth values that travel in URLs and so end up in access logs.
_QUERY_RE = re.compile(
    r"(?i)([?&](?:code|state|access_token|refresh_token|client_secret|code_verifier|"
    r"code_challenge|txn|token)=)[^&\s\"']+"
)

# Exact secret values learned at runtime (username, password). Short values such
# as the 4-digit PIN are deliberately excluded: replacing them globally would
# mangle odometer and range numbers. They are caught by the key patterns above.
_MIN_LITERAL_LENGTH = 6
_known_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a secret value so it is removed from all later log output and tool results."""
    if value and len(value) >= _MIN_LITERAL_LENGTH:
        _known_secrets.add(value)


def redact(text: str) -> str:
    """Return *text* with secrets and VINs replaced."""
    if not text:
        return text
    out = text
    for secret in sorted(_known_secrets, key=len, reverse=True):
        out = out.replace(secret, "***")
    # Bearer first: "Authorization: Bearer <token>" would otherwise lose only "Bearer".
    out = _BEARER_RE.sub(r"\1 ***", out)
    out = _QUERY_RE.sub(r"\1***", out)
    out = _KV_RE.sub(lambda m: f"{m.group('key')}=***", out)
    out = VIN_RE.sub("[VIN]", out)
    return out


# Dropped from every tool result. The second line is what a populated MySubaru
# activity entry carries: account IDs, the car's SIM and phone number, and event
# IDs built from the VIN.
_IDENTIFIER_KEYS = re.compile(
    r"(?i)^(vin|vehicleKey|vehicleId|vhsId|.*custId|.*OwnerServiceId|ownerRepairServiceId|"
    r"serviceHeaderKey|email|phone|firstName|lastName|userName|loginUsername|deviceId|"
    r"userId|userIdAlt|msisdn|iccId|imsi|imei|eventId|serviceEventId|serviceVin)$"
)


def scrub(value: Any) -> Any:
    """Drop identifier fields, and mask known secrets and anything VIN-shaped, at any depth.

    Every tool result passes through this on its way to the client.
    """
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not _IDENTIFIER_KEYS.match(str(k))}
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    if isinstance(value, str):
        value = VIN_RE.sub("[VIN]", value)
        for secret in sorted(_known_secrets, key=len, reverse=True):
            value = value.replace(secret, "***")
    return value


def _scrub_argument(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(value if isinstance(value, str) else str(value))


def _scrub_record(record: logging.LogRecord) -> None:
    try:
        message = record.getMessage()
    except Exception:  # a malformed log call must not break logging
        message = str(record.msg)
        record.msg, record.args = message, None
    clean = redact(message)
    if clean != message:
        # Prefer scrubbing each argument and keeping the record's shape: some
        # formatters (uvicorn's access log) read record.args themselves and break
        # if it is gone. Flatten to plain text only when that is not enough, for
        # example "pin=%s" where the secret is split between template and argument.
        scrubbed = None
        try:
            if isinstance(record.args, tuple):
                scrubbed = tuple(_scrub_argument(a) for a in record.args)
            elif isinstance(record.args, dict):
                scrubbed = {k: _scrub_argument(v) for k, v in record.args.items()}
            if scrubbed is not None:
                rendered = str(record.msg) % scrubbed
                if redact(rendered) != rendered:
                    scrubbed = None
        except Exception:
            scrubbed = None
        if scrubbed is not None:
            record.args = scrubbed
        else:
            record.msg, record.args = clean, None
    if record.exc_info:
        # Tracebacks end with the exception message, which may quote API
        # responses. Pre-render it scrubbed so no handler formats the original.
        record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip())
        record.exc_info = None
    elif record.exc_text:
        record.exc_text = redact(record.exc_text)


_installed = False


def install_log_scrubbing() -> None:
    """Scrub every log record at creation, whichever logger or handler emits it."""
    global _installed
    if _installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args, **kwargs) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        _scrub_record(record)
        return record

    logging.setLogRecordFactory(factory)
    _installed = True
