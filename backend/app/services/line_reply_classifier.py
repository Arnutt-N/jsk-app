"""Classify LINE reply API failures to prevent duplicate push fallbacks."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from enum import Enum
from typing import NamedTuple

from app.services.delivery_outcome import DeliveryOutcome


class LineReplyErrorClass(str, Enum):
    AUTH_FAILED = "auth_failed"
    EXPIRED = "expired"
    AMBIGUOUS = "ambiguous"
    TRANSIENT = "transient"
    DEFINITE_OTHER = "definite_other"


class ReplyDispatchResult(NamedTuple):
    outcome: DeliveryOutcome
    error_class: LineReplyErrorClass | None
    attempts: int
    used_push_fallback: bool


def _extract_status_code(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(exc, "response", None)
    resp_status = getattr(response, "status_code", None)
    if isinstance(resp_status, int) and not isinstance(resp_status, bool):
        return resp_status
    return None


def classify_line_reply_error(exc: Exception, *, attempt: int = 1) -> LineReplyErrorClass:
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    status = _extract_status_code(exc)
    if status in (401, 403):
        return LineReplyErrorClass.AUTH_FAILED
    if status == 400:
        # On a retry attempt, a 400 can mean the first attempt consumed the token.
        return LineReplyErrorClass.EXPIRED if attempt == 1 else LineReplyErrorClass.AMBIGUOUS
    if status == 429 or (isinstance(status, int) and 500 <= status < 600):
        return LineReplyErrorClass.TRANSIENT
    if isinstance(status, int) and 400 <= status < 500:
        return LineReplyErrorClass.DEFINITE_OTHER
    return LineReplyErrorClass.TRANSIENT


def reply_error_to_delivery_outcome(error_class: LineReplyErrorClass) -> DeliveryOutcome:
    if error_class in (
        LineReplyErrorClass.AUTH_FAILED,
        LineReplyErrorClass.EXPIRED,
        LineReplyErrorClass.DEFINITE_OTHER,
    ):
        return DeliveryOutcome.NOT_SENT
    return DeliveryOutcome.UNKNOWN


def can_fallback_to_push(error_class: LineReplyErrorClass) -> bool:
    return error_class is LineReplyErrorClass.EXPIRED


async def execute_line_reply_with_retry(
    reply_call: Callable[[], Awaitable[None]],
    *,
    push_fallback: Callable[[], Awaitable[None]] | None = None,
    max_attempts: int = 2,
    backoff_seconds: Sequence[float] = (0.25,),
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> ReplyDispatchResult:
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    for attempt in range(1, max_attempts + 1):
        try:
            await reply_call()
            return ReplyDispatchResult(DeliveryOutcome.SENT, None, attempt, False)
        except Exception as exc:
            if "circuit is open" in str(exc).lower():
                return ReplyDispatchResult(
                    DeliveryOutcome.NOT_SENT,
                    LineReplyErrorClass.TRANSIENT,
                    attempt,
                    False,
                )
            err_class = classify_line_reply_error(exc, attempt=attempt)
            if err_class is LineReplyErrorClass.TRANSIENT and attempt < max_attempts:
                if backoff_seconds:
                    delay = backoff_seconds[min(attempt - 1, len(backoff_seconds) - 1)]
                    await sleep_fn(delay)
                continue
            if can_fallback_to_push(err_class) and push_fallback is not None:
                try:
                    await push_fallback()
                    return ReplyDispatchResult(DeliveryOutcome.SENT, err_class, attempt, True)
                except Exception as push_exc:
                    push_class = classify_line_reply_error(push_exc, attempt=1)
                    return ReplyDispatchResult(
                        reply_error_to_delivery_outcome(push_class),
                        err_class,
                        attempt,
                        True,
                    )
            return ReplyDispatchResult(
                reply_error_to_delivery_outcome(err_class),
                err_class,
                attempt,
                False,
            )

    return ReplyDispatchResult(
        DeliveryOutcome.UNKNOWN,
        LineReplyErrorClass.TRANSIENT,
        max_attempts,
        False,
    )
