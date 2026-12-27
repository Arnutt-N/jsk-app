"""What the citizen hears where chat intake used to drop a message without a word."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from linebot.v3.webhooks import MessageEvent
from sqlalchemy import update

from app.core.config import settings
from app.models import ChatIntakeDraft
from app.models.user import User
from app.services.chat_intake import report_cards, routing, supplement
from app.services.chat_intake.storage import expire_idle_drafts, pause_open_draft
from app.services.message_intake import message_handler
from app.services.message_intake.pre_intake_photo_buffer import pre_intake_photo_buffer
from app.services.outbox import new_outbox
from app.services.user_identity_service import line_id_hash
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_photos import _empty_buffer, _photo, _photos, _send  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_chat_intake_submission import _media
from tests.test_chat_intake_supplement import _no_leftover_media, _request  # noqa: F401


async def _buffered(say) -> list[str]:
    return await pre_intake_photo_buffer.list_photos(f"user:{say.owner_id}")


async def _send_oversize(say):
    async with say.sessions() as db:
        user = await db.get(User, say.owner_id)
        reply = await routing.route_intake_media(
            db, user=user, message_type="image", media_id=None, event_id=uuid.uuid4().hex, skipped="too_large"
        )
        await db.commit()
        return reply


async def _set_deadline(say, deadline: datetime) -> None:
    async with say.sessions() as db:
        await db.execute(
            update(ChatIntakeDraft)
            .where(ChatIntakeDraft.owner_id == say.owner_id)
            .values(idle_expires_at=deadline)
        )
        await db.commit()


async def _pause(say) -> None:
    async with say.sessions() as db:
        await pause_open_draft(db, owner_id=say.owner_id, channel="line", now=datetime.now(timezone.utc))
        await db.commit()


@pytest.mark.asyncio
async def test_latest_photo_can_be_removed_from_the_review(chat):  # noqa: F811
    await _fill(chat)
    for _ in range(3):
        await _send(chat)
    kept = (await _photos(chat))[:2]
    assert "ลบรูปล่าสุด" in await _send(chat)

    review = await chat("ลบรูปล่าสุด")

    assert await _photos(chat) == kept and "✓ 2 รูป" in review
    assert (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_removing_a_photo_during_a_question_keeps_the_question(chat):  # noqa: F811
    await _fill(chat, until="description")
    await _send(chat)

    reply = await chat("ลบรูปล่าสุด")

    assert "รายละเอียด" in reply and await _photos(chat) == []
    assert "description" not in dict((await chat.row()).answers)


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "told"), [(3, False), (4, True)])
async def test_start_says_when_early_photos_were_left_out(chat, count, told):  # noqa: F811
    for _ in range(count):
        await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", _photo())
    await chat("แจ้งเรื่อง")

    reply = await chat("เริ่มแจ้งเรื่อง")

    assert (routing.EARLY_DROPPED_TEXT in reply) is told


@pytest.mark.asyncio
async def test_adding_photos_to_a_request_says_when_early_ones_were_left_out(chat):  # noqa: F811
    number = await _request(chat)
    for _ in range(4):
        await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", _photo())

    assert supplement.LEFT_OUT_TEXT in await chat(f"เพิ่มรูป {number}")


@pytest.mark.asyncio
@pytest.mark.parametrize("by_job", [False, True])
async def test_photo_after_expiry_asks_for_a_resend(chat, by_job):  # noqa: F811
    await _fill(chat, until="description")
    await _set_deadline(chat, datetime.now(timezone.utc) - timedelta(minutes=1))
    if by_job:
        async with chat.sessions() as db:
            await expire_idle_drafts(db, now=datetime.now(timezone.utc))
            await db.commit()
    await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", _photo())

    assert await _send(chat) == routing.EXPIRED_PHOTO_TEXT
    assert (await chat.row()).state == "expired" and await _buffered(chat) == []


async def _expire(say, *, by_job: bool) -> None:
    await _set_deadline(say, datetime.now(timezone.utc) - timedelta(minutes=1))
    if by_job:
        async with say.sessions() as db:
            await expire_idle_drafts(db, now=datetime.now(timezone.utc))
            await db.commit()


@pytest.mark.asyncio
async def test_an_album_after_confirm_is_answered_once_per_submission(chat):  # noqa: F811
    await _fill(chat)
    await chat("ยืนยันส่งเรื่อง")

    replies = await asyncio.gather(*(_send(chat) for _ in range(5)))

    assert len([reply for reply in replies if reply]) == 1
    assert await _send(chat) is None
    # A different problem is still told, once.
    assert await _send_oversize(chat) == routing.PHOTO_TOO_LARGE_TEXT
    assert await _send_oversize(chat) is None
    # The next submission gets its own reply.
    await _fill(chat)
    await chat("ยืนยันส่งเรื่อง")
    assert await _send(chat)


@pytest.mark.asyncio
@pytest.mark.parametrize("by_job", [False, True])
async def test_a_never_started_draft_stays_quiet_and_keeps_photos(chat, by_job):  # noqa: F811
    await chat("แจ้งเรื่อง")
    await _expire(chat, by_job=by_job)
    early = [_photo(), _photo()]

    for media_id in early:
        await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", media_id)
        assert await _send(chat, media_id) is None

    assert await _buffered(chat) == early


@pytest.mark.asyncio
@pytest.mark.parametrize("by_job", [False, True])
async def test_an_expired_started_draft_is_told_once(chat, by_job):  # noqa: F811
    await _fill(chat, until="description")
    await _expire(chat, by_job=by_job)

    replies = [await _send(chat) for _ in range(5)]

    assert replies == [routing.EXPIRED_PHOTO_TEXT, None, None, None, None]


@pytest.mark.asyncio
async def test_expired_photo_adding_is_told(chat):  # noqa: F811
    number = await _request(chat)
    await chat(f"เพิ่มรูป {number}")
    await _expire(chat, by_job=True)

    assert await _send(chat) == routing.EXPIRED_PHOTO_TEXT


@pytest.mark.asyncio
async def test_removing_the_only_photo_keeps_the_photo_step(chat):  # noqa: F811
    await _fill(chat, until="description")
    await _send(chat)
    await chat("ลบรูปล่าสุด")

    for text in ("รายละเอียดเหตุการณ์", "4", f"จังหวัดทดสอบ-{chat.tag}", "อำเภอ00", "ตำบลหนึ่ง", "นาย", "สมชาย", "ใจดี", "081-000-0000"):
        await chat(text)

    assert "ส่งรูปภาพได้ไม่เกิน 3 รูป" in await chat("ข้าม")


@pytest.mark.asyncio
async def test_removing_with_no_photo_left_is_not_an_answer(chat):  # noqa: F811
    await _fill(chat, until="description")
    await _send(chat)
    await chat("ลบรูปล่าสุด")

    reply = await chat("ลบรูปล่าสุด")

    assert "รายละเอียด" in reply
    assert "description" not in dict((await chat.row()).answers)


@pytest.mark.asyncio
async def test_a_long_expired_draft_stays_quiet(chat):  # noqa: F811
    await chat("แจ้งเรื่อง")
    await _set_deadline(chat, datetime.now(timezone.utc) - timedelta(days=2))

    assert await _send(chat) is None


@pytest.mark.asyncio
async def test_photo_while_paused_offers_to_resume_and_resend(chat):  # noqa: F811
    await _fill(chat, until="description")
    await _pause(chat)

    reply = await _send(chat)

    assert reply.startswith(routing.PAUSED_PHOTO_TEXT) and reply.bubble
    assert await _photos(chat) == [] and (await chat.row()).state == "paused"
    assert await _send(chat, message_type="sticker") is None


@pytest.mark.asyncio
async def test_oversize_image_is_not_told_to_send_again(chat):  # noqa: F811
    await _fill(chat, until="description")

    reply = await _send_oversize(chat)

    assert reply.startswith(routing.PHOTO_TOO_LARGE_TEXT) and "50 MB" in reply
    assert routing.PHOTO_FAILED_TEXT not in reply


@pytest.mark.asyncio
async def test_photo_after_confirm_points_at_adding_it(chat):  # noqa: F811
    await _fill(chat)
    receipt = await chat("ยืนยันส่งเรื่อง")
    number = receipt.split("#")[1].split()[0]
    media_id = await _media(chat)
    await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", media_id)

    reply = await _send(chat, media_id)

    assert f"เรื่อง #{number}" in reply and reply.quick[0].action.text == f"เพิ่มรูป {number}"
    assert "รูปใหม่ 1 รูป" in await chat(f"เพิ่มรูป {number}")


@pytest.mark.asyncio
async def test_photo_after_confirming_three_photos_says_there_is_no_room(chat):  # noqa: F811
    await _fill(chat, until="photos")
    for _ in range(3):
        await _send(chat, await _media(chat))
    await chat("เสร็จแล้ว")
    assert "เลขติดตาม" in await chat("ยืนยันส่งเรื่อง")

    assert supplement.NO_ROOM_TEXT in await _send(chat)


@pytest.mark.asyncio
async def test_photo_after_adding_photos_points_at_the_same_request(chat):  # noqa: F811
    number = await _request(chat)
    await chat(f"เพิ่มรูป {number}")
    await _send(chat, await _media(chat))
    assert "แล้ว" in await chat("ยืนยันเพิ่มรูป")

    assert f"เรื่อง #{number}" in await _send(chat)


@pytest.mark.asyncio
async def test_entry_word_during_a_cancel_question_asks_it_again(chat):  # noqa: F811
    await _fill(chat, until="firstname")
    await chat("ยกเลิก")

    reply = await chat("แจ้งเรื่อง")

    assert reply.startswith(routing.ACTIVE_TEXT) and report_cards.CONFIRM_CANCEL_TEXT in reply


def _handler(monkeypatch, *, chat_mode: str = "BOT", line_user_id_hash: str = "synthetic-hash"):
    user = SimpleNamespace(id=7, chat_mode=SimpleNamespace(value=chat_mode), line_user_id_hash=line_user_id_hash)
    line = SimpleNamespace(
        get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
        save_message=AsyncMock(),
    )
    friend = SimpleNamespace(
        get_or_create_user=AsyncMock(return_value=user),
        refresh_profile=AsyncMock(return_value=user),
    )
    monkeypatch.setattr(message_handler, "get_line_service", lambda: line)
    monkeypatch.setattr(message_handler, "get_friend_service", lambda: friend)
    monkeypatch.setattr(message_handler, "get_handoff_service", lambda: SimpleNamespace())
    monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
    return line


def _event(message: dict, source: str = "user") -> MessageEvent:
    ids = {"userId": "U-synthetic"} | ({} if source == "user" else {f"{source}Id": "synthetic"})
    return MessageEvent.from_dict(
        {
            "type": "message",
            "mode": "active",
            "timestamp": 0,
            "webhookEventId": "event-1",
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "synthetic-reply",
            "source": {"type": source, **ids},
            "message": message,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "paused"), [("user", 1), ("group", 0), ("room", 0)])
async def test_only_a_private_message_in_staff_mode_touches_the_draft(monkeypatch, source, paused):
    _handler(monkeypatch, chat_mode="HUMAN")
    pause = AsyncMock()
    monkeypatch.setattr(message_handler, "pause_intake_for_staff", pause)
    monkeypatch.setattr(
        message_handler, "resolve_reply_responses", AsyncMock(return_value=([], None, None))
    )
    event = _event({"type": "text", "id": "1", "quoteToken": "q", "text": "สวัสดี"}, source)

    await message_handler.handle_message_event(event, object(), new_outbox())

    assert pause.await_count == paused


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "listed", "saved"), [(True, False, 2), (False, False, 0), (False, True, 2)])
async def test_a_location_is_answered_only_while_intake_is_on_for_the_sender(
    monkeypatch, server_switch_only, enabled, listed, saved
):
    line_id = "U" + "0" * 32
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", enabled)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", line_id if listed else "")
    line = _handler(monkeypatch, line_user_id_hash=line_id_hash(line_id))
    route = AsyncMock(return_value=routing.ONLY_PHOTOS_TEXT)
    monkeypatch.setattr(message_handler, "route_intake_media", route)
    event = _event({"type": "location", "id": "1", "latitude": 17.1, "longitude": 104.1})
    box = new_outbox()

    await message_handler.handle_message_event(event, object(), box)

    assert line.save_message.await_count == saved and len(box) == (1 if saved else 0)
    if saved:
        assert route.await_args.kwargs["message_type"] == "location"
