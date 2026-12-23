"""Personal lookups answer only in a 1:1 chat, never in a group or room."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from linebot.v3.webhooks import MessageEvent, PostbackEvent

from app.services.message_intake import message_handler, postback_handler
from app.services.outbox import new_outbox

# (what is sent, which handler it reaches in a 1:1 chat)
LOOKUPS = [
    ("สถานะ", "handle_check_status"),
    ("ติดตาม", "handle_check_status"),
    ("คิวของฉัน", "handle_check_booking"),
    ("0800000000", "handle_bind_phone"),
]


def _event(model, source: str, **body):
    return model.from_dict(
        {
            "mode": "active",
            "timestamp": 0,
            "webhookEventId": "event-1",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "synthetic-reply",
            "source": {"type": source, "userId": "U-synthetic", f"{source}Id": "synthetic"},
            **body,
        }
    )


@pytest.fixture
def handlers(monkeypatch):
    user = SimpleNamespace(id=7, chat_mode=SimpleNamespace(value="BOT"))
    line = SimpleNamespace(
        get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
        save_message=AsyncMock(),
        show_loading_animation=AsyncMock(),
    )
    friend = SimpleNamespace(
        get_or_create_user=AsyncMock(return_value=user),
        refresh_profile=AsyncMock(return_value=user),
    )
    handoff = SimpleNamespace(
        check_exact_zero=AsyncMock(return_value=False),
        check_handoff_keywords=AsyncMock(return_value=False),
        get_configurable_keywords=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(message_handler, "get_line_service", lambda: line)
    monkeypatch.setattr(message_handler, "get_friend_service", lambda: friend)
    monkeypatch.setattr(message_handler, "get_handoff_service", lambda: handoff)
    monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
    monkeypatch.setattr(message_handler, "route_intake_text", AsyncMock(return_value=None))
    monkeypatch.setattr(
        message_handler, "resolve_reply_responses", AsyncMock(return_value=([], None, None))
    )
    monkeypatch.setattr(postback_handler, "get_line_service", lambda: line)

    fakes = SimpleNamespace()
    for name in ("handle_check_status", "handle_check_booking", "handle_bind_phone"):
        setattr(fakes, name, AsyncMock())
        monkeypatch.setattr(message_handler, name, getattr(fakes, name))
    monkeypatch.setattr(postback_handler, "handle_check_status", fakes.handle_check_status)
    return fakes


def _calls(fakes) -> dict[str, int]:
    return {name: mock.await_count for name, mock in vars(fakes).items() if mock.await_count}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "group", "room"])
@pytest.mark.parametrize(("text", "handler"), LOOKUPS)
async def test_text_lookup_answers_only_a_private_chat(handlers, source, text, handler):
    event = _event(
        MessageEvent,
        source,
        type="message",
        message={"type": "text", "id": "1", "quoteToken": "q", "text": text},
    )

    await message_handler.handle_message_event(event, object(), new_outbox())

    assert _calls(handlers) == ({handler: 1} if source == "user" else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "group", "room"])
async def test_tracking_button_answers_only_a_private_chat(handlers, source):
    event = _event(PostbackEvent, source, type="postback", postback={"data": "action=track_requests"})

    await postback_handler.handle_postback_event(event, object(), new_outbox())

    assert _calls(handlers) == ({"handle_check_status": 1} if source == "user" else {})
