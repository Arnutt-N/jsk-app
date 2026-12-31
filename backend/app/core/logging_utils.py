"""Logging helpers for PII redaction.

All log statements that touch LINE user IDs or phone numbers MUST use
these helpers so plaintext PII never appears in logs.
"""

import hashlib
import hmac
import re

from app.core.config import settings

_SQLSTATE = re.compile(r"[0-9A-Z]{5}")
# A constraint name is a schema identifier: it starts with a letter or
# underscore and never carries a long digit run, so a phone number that
# reaches this attribute by accident cannot pass as one.
_CONSTRAINT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,63}")
_DIGIT_RUN = re.compile(r"\d{6}")


def mask_line_id(line_user_id: str) -> str:
    """Return a truncated/masked form of a LINE user ID safe for logging.

    Shows first 6 chars + '…' so operators can still correlate entries
    without exposing the full identifier.
    """
    if not line_user_id:
        return "<empty>"
    if len(line_user_id) <= 6:
        return line_user_id[:3] + "…"
    return line_user_id[:6] + "…"


def mask_phone(phone: str) -> str:
    """Redact a phone number for safe logging (e.g. '0812345678' -> '081***5678')."""
    if not phone:
        return "<empty>"
    digits = phone.strip()
    if len(digits) < 6:
        return digits[:2] + "***"
    return digits[:3] + "***" + digits[-4:]


def correlation_ref(value: object) -> str:
    """Keyed digest of an identifier so a log line can be matched without
    letting someone who guesses an email or phone confirm it by hashing.
    """
    if value is None or value == "":
        return "-"
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        str(value).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]


def _constraint_name(orig: BaseException) -> str | None:
    """SQLAlchemy's asyncpg adapter copies the sqlstate but leaves the
    constraint on the driver error it wraps.
    """
    for source in (orig, getattr(orig, "diag", None), orig.__cause__):
        name = getattr(source, "constraint_name", None)
        if isinstance(name, str) and _CONSTRAINT.fullmatch(name) and not _DIGIT_RUN.search(name):
            return name
    return None


def describe_error(exc: BaseException) -> str:
    """Failure class plus structured driver codes only.

    Exception text and driver parameters carry the values that were being
    written (contact details, request keys), so neither is read here: a code
    is classified as a code only when it looks like a schema identifier.
    """
    orig = getattr(exc, "orig", None) or exc
    parts = [type(orig).__name__]
    sqlstate = getattr(orig, "sqlstate", None)
    if isinstance(sqlstate, str) and _SQLSTATE.fullmatch(sqlstate):
        parts.append(f"sqlstate={sqlstate}")
    if constraint := _constraint_name(orig):
        parts.append(f"constraint={constraint}")
    for label, attribute in (("status", "status"), ("smtp", "smtp_code")):
        code = getattr(exc, attribute, None)
        if isinstance(code, int) and not isinstance(code, bool):
            parts.append(f"{label}={code}")
    return " ".join(parts)
