"""Confirming a review creates exactly one request, or leaves the draft alone."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import delete, select, update

from app.models.media_file import MediaFile
from app.models.service_request import ServiceRequest
from app.models.taxonomy import TaxonomyTopic
from app.services.chat_intake import routing
from app.services.consent_text import DEFAULT_TEXT
from app.services.consent_text import DEFAULT_VERSION as CONSENT_VERSION
from tests.test_chat_intake_cards import _buttons, _tap
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_photos import _empty_buffer, _send  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401


async def _requests(say) -> list[ServiceRequest]:
    async with say.sessions() as db:
        query = select(ServiceRequest).where(ServiceRequest.user_id == say.owner_id)
        return list((await db.execute(query)).scalars())


async def _media(say) -> str:
    async with say.sessions() as db:
        media = MediaFile(filename="evidence.jpg", mime_type="image/jpeg", data=b"x", size_bytes=1)
        db.add(media)
        await db.commit()
        return str(media.id)


@pytest.mark.asyncio
async def test_confirm_saves_one_request_and_repeats_the_same_reference(chat):  # noqa: F811
    await _fill(chat, until="photos")
    media_id = await _media(chat)
    await _send(chat, media_id)
    review = await chat("เสร็จแล้ว")
    confirm = _buttons(review)["ยืนยันส่งเรื่อง"]
    assert DEFAULT_TEXT in review and await _requests(chat) == []

    _, first = await _tap(chat, confirm)
    _, again = await _tap(chat, confirm)

    [saved] = await _requests(chat)
    assert first == again and f"#{saved.id}" in first
    assert saved.source == "LINE_CHAT" and saved.status.value == "PENDING" and saved.priority.value
    assert saved.phone_number == "0810000000" and saved.province.startswith("จังหวัดทดสอบ")
    assert saved.details["consent"]["version"] == CONSENT_VERSION
    assert saved.attachments == [{"id": media_id, "url": f"/api/v1/media/{media_id}", "name": "evidence.jpg"}]
    row = await chat.row()
    assert row.state == "submitted" and row.answers == []
    async with chat.sessions() as db:
        await db.execute(delete(MediaFile).where(MediaFile.id == uuid.UUID(media_id)))
        await db.commit()


@pytest.mark.asyncio
async def test_concurrent_confirms_save_one_request(chat):  # noqa: F811
    await _fill(chat)

    await asyncio.gather(chat("ยืนยันส่งเรื่อง"), chat("ยืนยันส่งเรื่อง"), return_exceptions=True)

    assert len(await _requests(chat)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["ยังไม่ยืนยัน", "ยืนยัน", "ยืนยันส่งเรื่องนะ"])
async def test_only_the_exact_words_confirm(chat, text):  # noqa: F811
    await _fill(chat)

    await chat(text)

    assert await _requests(chat) == [] and (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_a_button_from_before_an_edit_does_not_submit(chat):  # noqa: F811
    confirm = _buttons(await _fill(chat))["ยืนยันส่งเรื่อง"]
    await chat("แก้ไข 9")
    await chat("สมหญิง")

    _, reply = await _tap(chat, confirm)

    assert reply.startswith(routing.STALE_TEXT) and await _requests(chat) == []


@pytest.mark.asyncio
async def test_a_choice_closed_after_review_is_asked_again(chat):  # noqa: F811
    await _fill(chat)
    async with chat.sessions() as db:
        topic_id = int(dict((await chat.row()).answers)["topic_subcategory_id"])
        await db.execute(update(TaxonomyTopic).where(TaxonomyTopic.id == topic_id).values(is_active=False))
        await db.commit()

    reply = await chat("ยืนยันส่งเรื่อง")

    assert reply.startswith(routing.UNAVAILABLE_TEXT) and await _requests(chat) == []
    row = await chat.row()
    assert row.pending_field == "topic_subcategory_id" and dict(row.answers)["firstname"] == "สมชาย"


@pytest.mark.asyncio
async def test_a_missing_photo_is_dropped_and_review_shown_again(chat):  # noqa: F811
    await _fill(chat, until="photos")
    await _send(chat, str(uuid.uuid4()))
    await chat("เสร็จแล้ว")

    reply = await chat("ยืนยันส่งเรื่อง")

    assert reply.startswith(routing.PHOTOS_GONE_TEXT) and await _requests(chat) == []
    assert not dict((await chat.row()).answers).get("media_ids")


@pytest.mark.asyncio
async def test_the_losing_tap_of_a_double_confirm_gets_the_reference(chat, monkeypatch):  # noqa: F811
    confirm = _buttons(await _fill(chat))["ยืนยันส่งเรื่อง"]
    real = routing._handle

    async def lost(db, user, draft, text, **kwargs):
        monkeypatch.setattr(routing, "_handle", real)
        await chat("ยืนยันส่งเรื่อง")  # the other delivery wins here
        return await real(db, user, draft, text, **kwargs)

    monkeypatch.setattr(routing, "_handle", lost)

    _, reply = await _tap(chat, confirm)

    [saved] = await _requests(chat)
    assert f"#{saved.id}" in reply


@pytest.mark.asyncio
async def test_typing_confirm_again_repeats_the_reference(chat):  # noqa: F811
    await _fill(chat)
    first = await chat("ยืนยันส่งเรื่อง")

    assert await chat("ยืนยันส่งเรื่อง") == first
    assert len(await _requests(chat)) == 1


@pytest.mark.asyncio
async def test_a_missing_photo_does_not_drop_the_good_ones(chat):  # noqa: F811
    await _fill(chat, until="photos")
    good = await _media(chat)
    await _send(chat, good)
    await _send(chat, str(uuid.uuid4()))
    await chat("เสร็จแล้ว")

    reply = await chat("ยืนยันส่งเรื่อง")

    assert reply.startswith(routing.PHOTOS_GONE_TEXT)
    assert dict((await chat.row()).answers)["media_ids"] == good
    async with chat.sessions() as db:
        await db.execute(delete(MediaFile).where(MediaFile.id == uuid.UUID(good)))
        await db.commit()
