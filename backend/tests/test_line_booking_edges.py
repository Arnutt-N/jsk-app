"""Chat booking when answers, settings or timing go wrong. PostgreSQL."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from app.core.config import settings
from app.models.booking import Booking, BookingStatus
from app.models.chat_intake_draft import ChatIntakeDraft
from app.schemas.booking import ContactFields
from app.services.chat_intake import booking, routing, storage
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_line_booking import (  # noqa: F401
    CONFIRM,
    LAW,
    _answers,
    _config,
    _data,
    _edit_button,
    _on,
    _photo,
    _walk,
    desk,
)
from tests.test_line_tracking import line_chat  # noqa: F401


def _shown(sent) -> str:
    """What LINE displays, without the text kept only in the chat history."""
    return json.dumps([message.to_dict() for message in sent.messages], ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", ["somchai@gmail", "o'neil@example.com"])
async def test_an_email_the_booking_would_refuse_is_asked_again(desk, typed):  # noqa: F811
    desk.config = _config(email_enabled=True)
    await _walk(desk)
    await desk.send("แก้ไข 8")

    assert "อีเมลไม่ถูกต้อง" in (await desk.send(typed)).text
    assert "email" not in await _answers(desk)

    await desk.send("a@example.com")
    assert "จองคิวสำเร็จ" in (await desk.send(CONFIRM)).text


def test_a_refused_contact_is_not_repeated_in_the_error():
    with pytest.raises(ValidationError) as refused:
        ContactFields(email="somchai@gmail")
    assert "somchai" not in str(refused.value)


@pytest.mark.asyncio
async def test_the_reason_a_closed_choice_is_asked_again_is_shown(desk):  # noqa: F811
    review = await _walk(desk)
    desk.config = _config(service_topics={LAW: ("ปกครอง",)})

    for asked in (await desk.tap(review.actions()[CONFIRM]), await desk.send(CONFIRM), await desk.send("แพ่ง")):
        assert booking.CHOICE_GONE_TEXT in _shown(asked) and "ปกครอง" in asked.actions()


@pytest.mark.asyncio
async def test_a_closed_booking_never_asks_to_cancel_an_open_report(desk):  # noqa: F811
    question = await _fill(desk.chat.say, until="firstname")
    desk.config = _config(enabled=False)

    sent = await desk.send("จองคิว")

    assert booking.CLOSED_TEXT in _shown(sent) and booking.OTHER_OPEN_TEXT not in sent.text
    assert sent.text.endswith(str(question))


@pytest.mark.asyncio
async def test_a_question_removed_while_it_is_edited_leads_back_to_the_review(desk):  # noqa: F811
    topics = await desk.tap(_edit_button(await _walk(desk), 2))
    desk.config = _config(service_topics={})

    tapped = await desk.tap(_data(topics, "อาญา"))
    assert routing.STALE_TEXT in _shown(tapped) and CONFIRM in tapped.actions()

    again = await desk.tap(tapped.actions()[CONFIRM])
    assert "ตรวจสอบการจอง" in again.text
    assert "จองคิวสำเร็จ" in (await desk.tap(again.actions()[CONFIRM])).text


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["firstname", "lastname"])
async def test_skipping_inside_the_name_skips_all_of_it(desk, field):  # noqa: F811
    await _walk(desk, until=field)

    assert "เบอร์โทรศัพท์" in (await desk.send("ข้าม")).text
    await desk.send("ข้าม")
    await desk.send(CONFIRM)

    assert [row.contact_name for row in await desk.bookings()] == [None]


@pytest.mark.asyncio
async def test_the_confirm_command_is_never_taken_as_a_name(desk):  # noqa: F811
    asked = await _walk(desk, until="firstname")

    assert (await desk.send(CONFIRM)).text == asked.text
    assert "firstname" not in await _answers(desk)


@pytest.mark.asyncio
async def test_a_name_that_became_too_long_is_not_ready_to_book(desk):  # noqa: F811
    await _walk(desk, until="lastname")
    await desk.send("ก" * 60)
    await desk.send("0810000000")
    await desk.send("แก้ไข 5")
    await desk.send("นาย")
    await desk.send("ข" * 60)
    await desk.send("ยกเลิก")

    assert "นามสกุล" in (await desk.send("ไม่")).text
    assert "ตรวจสอบการจอง" in (await desk.send("ใจดี")).text


@pytest.mark.asyncio
async def test_a_name_is_kept_on_one_line(desk):  # noqa: F811
    await _walk(desk, until="firstname")
    await desk.send("สมชาย\nhttps://example.com")

    assert (await _answers(desk))["firstname"] == "สมชาย https://example.com"


@pytest.mark.asyncio
async def test_booking_again_and_again_has_to_wait(desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "LIFF_SUBMIT_RATE_LIMIT", 1)
    await _walk(desk)
    await desk.send(CONFIRM)
    await _walk(desk)
    await desk.send("แก้ไข 4")
    await desk.send("13:00")

    refused = await desk.send(CONFIRM)
    assert booking.TOO_MANY_TEXT in _shown(refused) and "ตรวจสอบการจอง" in refused.text
    assert len(await desk.bookings()) == 1

    async with desk.sessions() as db:
        earlier = datetime.now(timezone.utc) - timedelta(seconds=settings.LIFF_SUBMIT_RATE_WINDOW + 5)
        await db.execute(update(Booking).where(Booking.user_id == desk.owner).values(created_at=earlier))
        await db.commit()
    assert "จองคิวสำเร็จ" in (await desk.send(CONFIRM)).text


@pytest.mark.asyncio
@pytest.mark.parametrize("swept", [False, True], ids=["on-read", "by-the-sweep"])
async def test_a_photo_after_a_booking_expired_is_not_asked_for_again(desk, swept):  # noqa: F811
    await _walk(desk, until="firstname")
    now = datetime.now(timezone.utc)
    async with desk.sessions() as db:
        await db.execute(
            update(ChatIntakeDraft)
            .where(ChatIntakeDraft.owner_id == desk.owner)
            .values(idle_expires_at=now - timedelta(minutes=1))
        )
        if swept:
            await storage.expire_idle_drafts(db, now=now)
        await db.commit()

    assert await _photo(desk) is None
    assert (await desk.row()).state == "expired"


@pytest.mark.asyncio
async def test_a_citizen_with_three_queues_is_told_before_answering_anything(desk):  # noqa: F811
    for day in (3, 4, 5):
        await desk.book(desk.owner, _on(day), time(9, 0))

    refused = await desk.send("จองคิว")
    assert "ครบ 3 คิว" in _shown(refused) and "ติดต่อเจ้าหน้าที่" in _shown(refused)
    async with desk.sessions() as db:
        drafts = select(ChatIntakeDraft).where(ChatIntakeDraft.owner_id == desk.owner)
        assert (await db.execute(drafts)).first() is None


@pytest.mark.asyncio
async def test_the_third_queue_taken_elsewhere_keeps_what_was_filled_in(desk):  # noqa: F811
    await _walk(desk)
    for day in (3, 4, 5):
        await desk.book(desk.owner, _on(day), time(9, 0))

    refused = await desk.send(CONFIRM)
    assert "ครบ 3 คิว" in _shown(refused) and "ตรวจสอบการจอง" in refused.text
    assert len(await desk.bookings()) == 3

    first = (await desk.bookings())[0].id
    async with desk.sessions() as db:
        await db.execute(update(Booking).where(Booking.id == first).values(status=BookingStatus.CANCELLED))
        await db.commit()
    assert "จองคิวสำเร็จ" in (await desk.send(CONFIRM)).text
