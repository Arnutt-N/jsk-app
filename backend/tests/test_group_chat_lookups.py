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


def _event(model, source: str, *, user_id: str | None = None, **body):
    sender = {"type": source, "userId": "U-synthetic", f"{source}Id": "synthetic"}
    if user_id:  # set after, because a 1:1 source writes "userId" twice above
        sender["userId"] = user_id
    return model.from_dict(
        {
            "mode": "active",
            "timestamp": 0,
            "webhookEventId": "event-1",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "synthetic-reply",
            "source": sender,
            **body,
        }
    )


@pytest.fixture
def handlers(monkeypatch, server_switch_only):
    user = SimpleNamespace(id=7, line_user_id_hash="synthetic-hash", chat_mode=SimpleNamespace(value="BOT"))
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


def _text(source: str, text: str):
    return _event(
        MessageEvent,
        source,
        type="message",
        message={"type": "text", "id": "1", "quoteToken": "q", "text": text},
    )


def _private_chat_writes() -> dict[str, int]:
    """Everything a message can do to the sender's own 1:1 chat."""
    line = message_handler.get_line_service()
    friend = message_handler.get_friend_service()
    handoff = message_handler.get_handoff_service()
    mocks = {
        "save": line.save_message,
        "user": friend.get_or_create_user,
        "zero": handoff.check_exact_zero,
        "keyword": handoff.check_handoff_keywords,
        "inbox": message_handler._enqueue_inbound_message_effects,
    }
    return {name: mock.await_count for name, mock in mocks.items() if mock.await_count}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
@pytest.mark.parametrize("text", ["0", "ติดต่อเจ้าหน้าที่", "0800000000", "สถานะ", "สวัสดี"])
async def test_shared_chat_text_leaves_the_private_chat_alone(handlers, source, text):
    await message_handler.handle_message_event(_text(source, text), object())

    assert _private_chat_writes() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_shared_chat_media_is_not_fetched_or_saved(handlers, source, monkeypatch):
    fetch = AsyncMock(return_value=("image", "[Image]", {}))
    monkeypatch.setattr(message_handler, "extract_non_text_message", fetch)
    event = _event(
        MessageEvent,
        source,
        type="message",
        message={"type": "image", "id": "1", "quoteToken": "q", "contentProvider": {"type": "line"}},
    )

    await message_handler.handle_message_event(event, object())

    fetch.assert_not_awaited()
    assert _private_chat_writes() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_shared_chat_still_gets_public_keyword_answers(handlers, source, monkeypatch):
    line = message_handler.get_line_service()
    line.reply_messages = AsyncMock()
    answer = {"text_content": "คำตอบสาธารณะ", "payload": None}
    monkeypatch.setattr(
        message_handler, "resolve_reply_responses", AsyncMock(return_value=([answer], None, None))
    )
    monkeypatch.setattr(message_handler, "parse_response", AsyncMock(return_value=[]))

    await message_handler.handle_message_event(_text(source, "เวลาทำการ"), object())

    token, messages = line.reply_messages.await_args.args
    assert (token, [m.text for m in messages]) == ("synthetic-reply", ["คำตอบสาธารณะ"])
    line.save_message.assert_not_awaited()
