from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from linebot.v3.webhooks import MessageEvent

from app.core.config import Settings, settings
from app.models.user import ChatMode
from app.services.chat_intake import routing
from app.services.chat_intake.transitions import (
    CONFIRM_CANCEL,
    AskField,
    CancelDraft,
    DraftSnapshot,
    DraftState,
)
from app.services.message_intake import message_handler
from app.services.outbox import new_outbox

USER = SimpleNamespace(id=7, line_user_id_hash="synthetic-hash")


def _draft(state: DraftState, version: int = 3) -> DraftSnapshot:
    return DraftSnapshot(
        owner_key="7",
        channel="line",
        draft_id="draft-1",
        state=state,
        version=version,
        idle_expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
        idle_timeout=timedelta(hours=24),
        answers=(),
    )


@pytest.fixture
def store(monkeypatch):
    fake = SimpleNamespace(
        load=AsyncMock(return_value=None),
        create=AsyncMock(return_value=_draft(DraftState.NOTICE, 1)),
        transition=AsyncMock(return_value=_draft(DraftState.COLLECTING)),
    )
    monkeypatch.setattr(routing, "load_draft", fake.load)
    monkeypatch.setattr(routing, "create_draft", fake.create)
    monkeypatch.setattr(routing, "transition_draft", fake.transition)
    monkeypatch.setattr(routing, "_ask", AsyncMock(return_value="current question"))
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", True)
    return fake


async def _route(text: str, user=USER, event_id: str | None = "event-1"):
    return await routing.route_intake_text(object(), user=user, text=text, event_id=event_id)


def test_switch_is_off_by_default():
    assert Settings.model_fields["LINE_CHAT_INTAKE_ENABLED"].default is False


@pytest.mark.asyncio
async def test_disabled_switch_never_touches_storage(store, monkeypatch):
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", False)
    assert await _route("แจ้งเรื่อง") is None
    db = AsyncMock()
    await routing.pause_intake_for_staff(db, user=USER)
    db.execute.assert_not_awaited()
    store.load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user", "event_id"),
    [(USER, None), (SimpleNamespace(id=7, line_user_id_hash=None), "event-1")],
    ids=["no-event-id", "unverified-owner"],
)
async def test_unidentifiable_input_follows_original_handler(store, user, event_id):
    assert await _route("แจ้งเรื่อง", user=user, event_id=event_id) is None
    store.load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["แจ้งเรื่อง", "แจ้งเรื่องใหม่"])
async def test_explicit_entry_creates_notice_draft(store, text):
    assert await _route(text) == routing.NOTICE_TEXT
    assert store.create.await_args.kwargs["owner_id"] == 7
    assert store.create.await_args.kwargs["event_id"] == "event-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["สวัสดี", "ยกเลิก", "เริ่มแจ้งเรื่อง", "อยากแจ้งเรื่องหน่อย"]
)
async def test_without_draft_other_text_follows_original_handler(store, text):
    assert await _route(text) is None
    store.create.assert_not_awaited()
    store.transition.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_create_race_sends_no_second_notice(store):
    store.create.return_value = None
    assert await _route("แจ้งเรื่อง") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "text", "action", "reply"),
    [
        (DraftState.NOTICE, "ยกเลิก", CancelDraft(True), routing.CANCELLED_TEXT),
        (DraftState.COLLECTING, "ยกเลิก", AskField(CONFIRM_CANCEL), routing.CONFIRM_CANCEL_TEXT),
        (DraftState.PAUSED, "ยกเลิก", AskField(CONFIRM_CANCEL), routing.CONFIRM_CANCEL_TEXT),
    ],
)
async def test_cancel_needs_confirmation_once_answers_exist(store, state, text, action, reply):
    store.load.return_value = _draft(state)
    assert await _route(text) == reply
    kwargs = store.transition.await_args.kwargs
    assert (kwargs["action"], kwargs["expected_version"]) == (action, 3)


@pytest.mark.asyncio
async def test_duplicate_or_stale_command_is_silent(store):
    store.load.return_value = _draft(DraftState.COLLECTING)
    store.transition.return_value = None
    assert await _route("ยกเลิก") == ""


@pytest.mark.asyncio
async def test_entry_with_active_draft_does_not_create_another(store):
    store.load.return_value = _draft(DraftState.COLLECTING)
    assert await _route("แจ้งเรื่อง") == f"{routing.ACTIVE_TEXT}\n\ncurrent question"
    store.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [DraftState.NOTICE, DraftState.PAUSED])
async def test_unrelated_text_is_not_captured_before_collecting(store, state):
    store.load.return_value = _draft(state)
    assert await _route("อยากยกเลิกนัดเมื่อวาน") is None
    store.transition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_mode", "intake_reply", "replies", "intent_calls", "pauses"),
    [
        ("BOT", "intake reply", 1, 0, 0),
        ("BOT", "", 0, 0, 0),
        ("BOT", None, 0, 1, 0),
        ("HUMAN", None, 0, 0, 1),
    ],
    ids=["intake-replies", "intake-silent", "not-intake", "staff-owns-chat"],
)
async def test_message_handler_wiring(
    monkeypatch, chat_mode, intake_reply, replies, intent_calls, pauses
):
    await _text_message(monkeypatch, chat_mode, intake_reply, replies, intent_calls, pauses, "user")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_intake_never_reads_text_outside_a_private_chat(monkeypatch, source):
    await _text_message(monkeypatch, "BOT", None, 0, 1, 0, source)


async def _text_message(
    monkeypatch, chat_mode, intake_reply, replies, intent_calls, pauses, source
):
    user = SimpleNamespace(id=7, line_user_id_hash="synthetic-hash", chat_mode=SimpleNamespace(value=chat_mode))
    line = SimpleNamespace(
        get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
        save_message=AsyncMock(),
        reply_text=AsyncMock(),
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
    route = AsyncMock(return_value=intake_reply)
    pause = AsyncMock()
    intents = AsyncMock(return_value=([], None, None))
    monkeypatch.setattr(message_handler, "get_line_service", lambda: line)
    monkeypatch.setattr(message_handler, "get_friend_service", lambda: friend)
    monkeypatch.setattr(message_handler, "get_handoff_service", lambda: handoff)
    monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
    monkeypatch.setattr(message_handler, "route_intake_text", route)
    monkeypatch.setattr(message_handler, "pause_intake_for_staff", pause)
    monkeypatch.setattr(message_handler, "resolve_reply_responses", intents)
    event = MessageEvent.from_dict(
        {
            "type": "message",
            "mode": "active",
            "timestamp": 0,
            "webhookEventId": "event-1",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "synthetic-reply",
            "source": {"type": source, "userId": "U-synthetic", f"{source}Id": "synthetic"},
            "message": {"type": "text", "id": "1", "quoteToken": "q", "text": " แจ้งเรื่อง "},
        }
    )
    box = new_outbox()

    await message_handler.handle_message_event(event, object(), box)

    assert intents.await_count == intent_calls
    assert pause.await_count == pauses
    assert route.await_count == (1 if source == "user" and not pauses else 0)
    if route.await_count:
        kwargs = dict(route.await_args.kwargs)
        assert kwargs.pop("is_command") and kwargs.pop("handoff_keywords")
        assert "สถานะ" in kwargs.pop("reserved")
        assert kwargs == {
            "user": user, "text": "แจ้งเรื่อง", "event_id": "event-1",
        }
    # One ephemeral loading animation is queued for bot-mode text; the rest are replies.
    # A group or room has no animation.
    assert len(box) == (replies + (0 if pauses else 1) if source == "user" else 0)
    recorded = [call.kwargs for call in line.save_message.await_args_list[1:]]
    assert [(item["content"], item["sender_role"]) for item in recorded] == [(intake_reply, "BOT")] * replies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "hint"),
    [
        (DraftState.NOTICE, True),
        (DraftState.PAUSED, True),
        (DraftState.COLLECTING, False),
        (DraftState.REVIEW, False),
    ],
)
async def test_entry_with_active_draft_tells_how_to_continue(store, state, hint):
    store.load.return_value = _draft(state)
    assert ("เริ่มแจ้งเรื่อง" in await _route("แจ้งเรื่อง")) is hint


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["existing-session", "mode-toggle"])
async def test_every_switch_to_staff_pauses_intake(monkeypatch, path):
    from app.services.live_chat_service import handoff, messaging

    user = SimpleNamespace(id=7, line_user_id_hash="synthetic-hash", chat_mode=ChatMode.BOT)
    pause = AsyncMock()
    db = AsyncMock()
    if path == "existing-session":
        monkeypatch.setattr(handoff, "pause_intake_for_staff", pause)
        monkeypatch.setattr(handoff, "decrypt_user_line_id", lambda _: "U-synthetic")
        service = handoff.HandoffMixin()
        service.get_active_session = AsyncMock(return_value=object())
        await service.initiate_handoff(user, "token", db, commit=False)
    else:
        monkeypatch.setattr(messaging, "pause_intake_for_staff", pause)
        monkeypatch.setattr(messaging, "resolve_by_line_id", AsyncMock(return_value=user))
        await messaging.MessagingMixin().set_chat_mode("U-synthetic", ChatMode.HUMAN, db)
        await messaging.MessagingMixin().set_chat_mode("U-synthetic", ChatMode.BOT, db)
    pause.assert_awaited_once_with(db, user=user)


@pytest.mark.asyncio
async def test_cleanup_loop_purges_idle_drafts_even_with_switch_off(monkeypatch):
    from app.tasks import session_cleanup

    db = AsyncMock()
    purge = AsyncMock(return_value=2)
    session = AsyncMock()
    session.__aenter__.return_value = db
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", False)
    monkeypatch.setattr(session_cleanup, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(session_cleanup, "expire_idle_drafts", purge)

    await session_cleanup._purge_idle_drafts()

    assert purge.await_args.args == (db,)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_mode", "answer", "routed", "replies"),
    [("BOT", "รับรูปแล้ว", 1, 1), ("BOT", None, 1, 0), ("HUMAN", None, 1, 0)],
    ids=["intake-takes-photo", "ordinary-chat-photo", "staff-chat"],
)
async def test_image_message_wiring(monkeypatch, chat_mode, answer, routed, replies):
    user = SimpleNamespace(id=7, line_user_id_hash="synthetic-hash", chat_mode=SimpleNamespace(value=chat_mode))
    line = SimpleNamespace(
        get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
        save_message=AsyncMock(),
    )
    friend = SimpleNamespace(
        get_or_create_user=AsyncMock(return_value=user),
        refresh_profile=AsyncMock(return_value=user),
    )
    media = "11111111-1111-1111-1111-111111111111"
    route = AsyncMock(return_value=answer)
    monkeypatch.setattr(message_handler, "get_line_service", lambda: line)
    monkeypatch.setattr(message_handler, "get_friend_service", lambda: friend)
    monkeypatch.setattr(message_handler, "get_handoff_service", lambda: SimpleNamespace())
    monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
    monkeypatch.setattr(message_handler, "route_intake_media", route)
    monkeypatch.setattr(message_handler, "pause_intake_for_staff", AsyncMock())
    monkeypatch.setattr(message_handler.pre_intake_photo_buffer, "add_photo", AsyncMock())
    monkeypatch.setattr(
        message_handler,
        "extract_non_text_message",
        AsyncMock(return_value=("image", "[Image]", {"url": f"https://x.test/api/v1/media/{media}"})),
    )
    event = MessageEvent.from_dict(
        {
            "type": "message",
            "mode": "active",
            "timestamp": 0,
            "webhookEventId": "event-1",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "synthetic-reply",
            "source": {"type": "user", "userId": "U-synthetic"},
            "message": {"type": "image", "id": "1", "quoteToken": "q", "contentProvider": {"type": "line"}},
        }
    )
    box = new_outbox()

    await message_handler.handle_message_event(event, object(), box)

    assert route.await_count == routed
    assert route.await_args.kwargs["media_id"] == media
    assert line.save_message.await_count == 1 + replies
    assert len(box) == replies


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_photos_outside_a_private_chat_never_reach_a_draft(monkeypatch, source):
    line = SimpleNamespace(
        get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
        save_message=AsyncMock(),
    )
    user = SimpleNamespace(id=7, line_user_id_hash="synthetic-hash", chat_mode=SimpleNamespace(value="BOT"))
    friend = SimpleNamespace(
        get_or_create_user=AsyncMock(return_value=user),
        refresh_profile=AsyncMock(return_value=user),
    )
    route, buffer = AsyncMock(return_value=None), AsyncMock()
    monkeypatch.setattr(message_handler, "get_line_service", lambda: line)
    monkeypatch.setattr(message_handler, "get_friend_service", lambda: friend)
    monkeypatch.setattr(message_handler, "get_handoff_service", lambda: SimpleNamespace())
    monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
    monkeypatch.setattr(message_handler, "route_intake_media", route)
    monkeypatch.setattr(message_handler.pre_intake_photo_buffer, "add_photo", buffer)
    url = "https://x.test/api/v1/media/11111111-1111-1111-1111-111111111111"
    monkeypatch.setattr(
        message_handler,
        "extract_non_text_message",
        AsyncMock(return_value=("image", "[Image]", {"url": url})),
    )
    event = MessageEvent.from_dict(
        {
            "type": "message",
            "mode": "active",
            "timestamp": 0,
            "webhookEventId": "event-1",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "synthetic-reply",
            "source": {"type": source, "userId": "U-synthetic", f"{source}Id": "synthetic"},
            "message": {"type": "image", "id": "1", "quoteToken": "q", "contentProvider": {"type": "line"}},
        }
    )
    box = new_outbox()

    await message_handler.handle_message_event(event, object(), box)

    assert route.await_count == 0 and buffer.await_count == 0 and len(box) == 0
    # A group photo is not filed into the sender's 1:1 history either.
    assert line.save_message.await_count == 0
