"""Tests for LINE reply error classification and duplicate-push guard (T2.2)."""
from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.services.delivery_outcome import DeliveryOutcome
from app.services.line_reply_classifier import (
    LineReplyErrorClass,
    can_fallback_to_push,
    classify_line_reply_error,
    execute_line_reply_with_retry,
    reply_error_to_delivery_outcome,
)
from app.services.line_service import LineService
from app.services.outbox import OutboxKind, drain_outbox_outcomes, new_outbox, reply


class _ApiErr(Exception):
    def __init__(self, status: int, headers: dict | None = None):
        super().__init__(f"LINE API error {status}")
        self.status = status
        self.headers = headers or {}


def _httpx_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.line.me/v2/bot/message/reply")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(f"HTTP {status_code}", request=request, response=response)


@pytest.mark.parametrize("status,attempt", [(401, 1), (401, 2), (403, 1), (403, 3)])
def test_classify_auth_failed(status: int, attempt: int):
    assert (
        classify_line_reply_error(_ApiErr(status), attempt=attempt)
        is LineReplyErrorClass.AUTH_FAILED
    )


def test_classify_400_first_attempt_expired():
    assert classify_line_reply_error(_ApiErr(400), attempt=1) is LineReplyErrorClass.EXPIRED


@pytest.mark.parametrize("attempt", [2, 3])
def test_classify_400_retry_attempt_ambiguous(attempt: int):
    assert (
        classify_line_reply_error(_ApiErr(400), attempt=attempt)
        is LineReplyErrorClass.AMBIGUOUS
    )


@pytest.mark.parametrize(
    "exc",
    [
        _ApiErr(500),
        _ApiErr(502),
        _ApiErr(503),
        _ApiErr(429),
        TimeoutError("timed out"),
        ConnectionError("reset"),
        httpx.ConnectTimeout("connect timeout"),
    ],
)
def test_classify_transient(exc: Exception):
    assert classify_line_reply_error(exc, attempt=1) is LineReplyErrorClass.TRANSIENT


@pytest.mark.parametrize("status", [404, 422])
def test_classify_definite_other_4xx(status: int):
    assert (
        classify_line_reply_error(_ApiErr(status), attempt=1)
        is LineReplyErrorClass.DEFINITE_OTHER
    )


def test_classify_httpx_status_error():
    assert (
        classify_line_reply_error(_httpx_status_error(400), attempt=1)
        is LineReplyErrorClass.EXPIRED
    )
    assert (
        classify_line_reply_error(_httpx_status_error(400), attempt=2)
        is LineReplyErrorClass.AMBIGUOUS
    )
    assert (
        classify_line_reply_error(_httpx_status_error(401), attempt=1)
        is LineReplyErrorClass.AUTH_FAILED
    )


def test_classify_invalid_attempt_raises():
    with pytest.raises(ValueError):
        classify_line_reply_error(_ApiErr(400), attempt=0)


def test_reply_error_to_delivery_outcome_mapping():
    assert reply_error_to_delivery_outcome(LineReplyErrorClass.AUTH_FAILED) is DeliveryOutcome.NOT_SENT
    assert reply_error_to_delivery_outcome(LineReplyErrorClass.EXPIRED) is DeliveryOutcome.NOT_SENT
    assert reply_error_to_delivery_outcome(LineReplyErrorClass.DEFINITE_OTHER) is DeliveryOutcome.NOT_SENT
    assert reply_error_to_delivery_outcome(LineReplyErrorClass.AMBIGUOUS) is DeliveryOutcome.UNKNOWN
    assert reply_error_to_delivery_outcome(LineReplyErrorClass.TRANSIENT) is DeliveryOutcome.UNKNOWN


def test_can_fallback_to_push_only_when_expired():
    assert can_fallback_to_push(LineReplyErrorClass.EXPIRED) is True
    assert can_fallback_to_push(LineReplyErrorClass.AMBIGUOUS) is False
    assert can_fallback_to_push(LineReplyErrorClass.AUTH_FAILED) is False
    assert can_fallback_to_push(LineReplyErrorClass.TRANSIENT) is False
    assert can_fallback_to_push(LineReplyErrorClass.DEFINITE_OTHER) is False


@pytest.mark.asyncio
async def test_execute_succeeds_first_attempt():
    reply_call = AsyncMock()
    push_fallback = AsyncMock()

    result = await execute_line_reply_with_retry(reply_call, push_fallback=push_fallback)

    assert result.outcome is DeliveryOutcome.SENT
    assert result.error_class is None
    assert result.attempts == 1
    assert result.used_push_fallback is False
    reply_call.assert_awaited_once()
    push_fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_retry_400_is_ambiguous_and_never_pushes():
    reply_call = AsyncMock(side_effect=[_ApiErr(503), _ApiErr(400)])
    push_fallback = AsyncMock()
    sleep_fn = AsyncMock()

    result = await execute_line_reply_with_retry(
        reply_call,
        push_fallback=push_fallback,
        max_attempts=2,
        backoff_seconds=(0.1,),
        sleep_fn=sleep_fn,
    )

    assert result.outcome is DeliveryOutcome.UNKNOWN
    assert result.error_class is LineReplyErrorClass.AMBIGUOUS
    assert result.attempts == 2
    assert result.used_push_fallback is False
    push_fallback.assert_not_awaited()
    sleep_fn.assert_awaited_once_with(0.1)


@pytest.mark.asyncio
async def test_execute_first_400_expired_uses_push_fallback():
    reply_call = AsyncMock(side_effect=_ApiErr(400))
    push_fallback = AsyncMock()

    result = await execute_line_reply_with_retry(reply_call, push_fallback=push_fallback)

    assert result.outcome is DeliveryOutcome.SENT
    assert result.error_class is LineReplyErrorClass.EXPIRED
    assert result.attempts == 1
    assert result.used_push_fallback is True
    push_fallback.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_first_400_expired_without_fallback_returns_not_sent():
    reply_call = AsyncMock(side_effect=_ApiErr(400))

    result = await execute_line_reply_with_retry(reply_call, push_fallback=None)

    assert result.outcome is DeliveryOutcome.NOT_SENT
    assert result.error_class is LineReplyErrorClass.EXPIRED
    assert result.attempts == 1
    assert result.used_push_fallback is False


@pytest.mark.asyncio
async def test_execute_auth_failed_does_not_retry_or_push():
    reply_call = AsyncMock(side_effect=_ApiErr(401))
    push_fallback = AsyncMock()

    result = await execute_line_reply_with_retry(reply_call, push_fallback=push_fallback)

    assert result.outcome is DeliveryOutcome.NOT_SENT
    assert result.error_class is LineReplyErrorClass.AUTH_FAILED
    assert result.attempts == 1
    assert result.used_push_fallback is False
    reply_call.assert_awaited_once()
    push_fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_circuit_open_does_not_retry_or_push():
    reply_call = AsyncMock(side_effect=RuntimeError("LINE API circuit is open"))
    push_fallback = AsyncMock()

    result = await execute_line_reply_with_retry(reply_call, push_fallback=push_fallback)

    assert result.outcome is DeliveryOutcome.NOT_SENT
    assert result.attempts == 1
    assert result.used_push_fallback is False
    reply_call.assert_awaited_once()
    push_fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_transient_recovers_on_retry():
    reply_call = AsyncMock(side_effect=[_ApiErr(503), None])
    push_fallback = AsyncMock()
    sleep_fn = AsyncMock()

    result = await execute_line_reply_with_retry(
        reply_call,
        push_fallback=push_fallback,
        max_attempts=2,
        backoff_seconds=(0.2,),
        sleep_fn=sleep_fn,
    )

    assert result.outcome is DeliveryOutcome.SENT
    assert result.error_class is None
    assert result.attempts == 2
    assert result.used_push_fallback is False
    sleep_fn.assert_awaited_once_with(0.2)
    push_fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_outbox_reply_attempt_1_400_is_not_sent():
    box = new_outbox()
    box.append(reply(AsyncMock(side_effect=_ApiErr(400)), attempt=1))

    outcomes = await drain_outbox_outcomes(box)

    assert outcomes[OutboxKind.REPLY] is DeliveryOutcome.NOT_SENT


@pytest.mark.asyncio
async def test_outbox_reply_attempt_2_400_is_unknown():
    box = new_outbox()
    box.append(reply(AsyncMock(side_effect=_ApiErr(400)), attempt=2))

    outcomes = await drain_outbox_outcomes(box)

    assert outcomes[OutboxKind.REPLY] is DeliveryOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_outbox_reply_circuit_open_is_not_sent():
    box = new_outbox()
    box.append(reply(AsyncMock(side_effect=RuntimeError("LINE API circuit is open"))))

    outcomes = await drain_outbox_outcomes(box)

    assert outcomes[OutboxKind.REPLY] is DeliveryOutcome.NOT_SENT


@pytest.mark.asyncio
async def test_outbox_reply_409_with_accepted_header_is_sent():
    box = new_outbox()
    box.append(
        reply(AsyncMock(side_effect=_ApiErr(409, {"x-line-accepted-request-id": "req-123"})))
    )

    outcomes = await drain_outbox_outcomes(box)

    assert outcomes[OutboxKind.REPLY] is DeliveryOutcome.SENT


@pytest.mark.asyncio
async def test_line_service_push_methods_forward_retry_key():
    svc = LineService()
    api = MagicMock()
    api.push_message = AsyncMock()
    svc._api = api

    await svc.push_messages("U1", [], retry_key="k0")
    api.push_message.assert_not_awaited()

    from linebot.v3.messaging import TextMessage

    await svc.push_messages("U1", [TextMessage(text="hi")], retry_key="k-text")
    assert api.push_message.call_args.kwargs["x_line_retry_key"] == "k-text"

    await svc.push_image_message("U1", "https://example.com/a.jpg", retry_key="k-img")
    assert api.push_message.call_args.kwargs["x_line_retry_key"] == "k-img"


def test_line_service_send_methods_take_no_db_session():
    for method_name in (
        "reply_text",
        "reply_flex",
        "reply_messages",
        "push_messages",
        "push_image_message",
    ):
        sig = inspect.signature(getattr(LineService, method_name))
        assert "db" not in sig.parameters, f"{method_name} must not accept a db session"
