"""Photo collection: before start, mid-question, limit, removal and bursts."""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio

from app.models.user import User
from app.services.chat_intake import routing
from app.services.chat_intake.storage import photo_ids
from app.services.message_intake.pre_intake_photo_buffer import pre_intake_photo_buffer
from tests.test_chat_intake_cards import _buttons, _tap
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401


@pytest_asyncio.fixture(autouse=True)
async def _empty_buffer(chat):  # noqa: F811
    key = f"user:{chat.owner_id}"
    await pre_intake_photo_buffer.clear(key)
    yield
    await pre_intake_photo_buffer.clear(key)


def _photo() -> str:
    return str(uuid.uuid4())


async def _send(say, media_id: str | None = None, *, message_type: str = "image", failed: bool = False):
    async with say.sessions() as db:
        user = await db.get(User, say.owner_id)
        reply = await routing.route_intake_media(
            db,
            user=user,
            message_type=message_type,
            media_id=None if failed else media_id or _photo(),
            event_id=uuid.uuid4().hex,
        )
        await db.commit()
        return reply


async def _photos(say) -> list[str]:
    return photo_ids(dict((await say.row()).answers))


@pytest.mark.asyncio
async def test_photo_without_an_open_draft_is_left_alone(chat):  # noqa: F811
    assert await _send(chat) is None
    await chat("แจ้งเรื่อง")
    assert await _send(chat) is None


@pytest.mark.asyncio
async def test_photo_during_a_question_keeps_the_question(chat):  # noqa: F811
    await _fill(chat, until="phone_number")

    reply = await _send(chat)

    assert "รับรูปแล้ว 1 จาก 3" in reply and "เบอร์โทรศัพท์" in reply
    assert len(await _photos(chat)) == 1
    assert "กรุณาพิมพ์อีเมล" in await chat("0810000000")


@pytest.mark.asyncio
async def test_photo_step_counts_limits_removes_and_shows_in_review(chat):  # noqa: F811
    step = await _fill(chat, until="photos")
    assert step.quick and "ข้าม" in _buttons(step)
    first = _photo()

    card = await _send(chat, first)
    assert set(_buttons(card)) >= {"ตรวจสอบข้อมูล", "ลบรูปล่าสุด"}
    await _send(chat, first)
    await _send(chat)
    await _send(chat)
    full = await _send(chat)

    assert full.startswith(routing.PHOTOS_FULL_TEXT) and len(await _photos(chat)) == 3
    await chat("ลบรูปล่าสุด")
    assert len(await _photos(chat)) == 2
    review = await chat("เสร็จแล้ว")
    assert "13. รูปแนบ: ✓ 2 รูป" in review and (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_a_new_photo_makes_review_buttons_stale(chat):  # noqa: F811
    review = await _fill(chat)
    old = _buttons(review)["แก้ไข ชื่อ"]

    refreshed = await _send(chat)

    assert "✓ 1 รูป" in refreshed and (await chat.row()).state == "review"
    _, reply = await _tap(chat, old)
    assert reply.startswith(routing.STALE_TEXT)


@pytest.mark.asyncio
async def test_a_burst_of_photos_loses_none(chat):  # noqa: F811
    await _fill(chat, until="description")

    await asyncio.gather(_send(chat), _send(chat), _send(chat))

    assert len(await _photos(chat)) == 3


@pytest.mark.asyncio
async def test_unsupported_or_failed_files_do_not_answer_the_question(chat):  # noqa: F811
    await _fill(chat, until="description")

    assert (await _send(chat, message_type="sticker")).startswith(routing.ONLY_PHOTOS_TEXT)
    assert (await _send(chat, failed=True)).startswith(routing.PHOTO_FAILED_TEXT)
    assert "description" not in dict((await chat.row()).answers)


@pytest.mark.asyncio
@pytest.mark.parametrize(("choice", "kept"), [("ใช้รูปที่ 2", 1), ("ใช้ทั้งหมด", 2), ("ไม่ใช้", 0)])
async def test_photos_sent_before_start_are_offered_once(chat, choice, kept):  # noqa: F811
    early = [_photo(), _photo()]
    for media_id in early:
        await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", media_id)
    consent = await chat("แจ้งเรื่อง")

    _, offer = await _tap(chat, _buttons(consent)["เริ่มแจ้งเรื่อง"])

    assert "ใช้ทั้งหมด" in _buttons(offer)
    assert await _photos(chat) == []
    assert await pre_intake_photo_buffer.list_photos(f"user:{chat.owner_id}") == []
    _, question = await _tap(chat, _buttons(offer)[choice])
    assert "เลือกประเภทเรื่อง" in question
    assert await _photos(chat) == {1: early[1:], 2: early, 0: []}[kept]


@pytest.mark.asyncio
async def test_cancel_drops_photo_references(chat):  # noqa: F811
    await _fill(chat, until="description")
    await _send(chat)
    await chat("ยกเลิก")
    await chat("ใช่")

    assert (await chat.row()).answers == []


async def _start_with_early_photos(say, count: int = 2) -> list[str]:
    early = [_photo() for _ in range(count)]
    for media_id in early:
        await pre_intake_photo_buffer.add_photo(f"user:{say.owner_id}", media_id)
    await say("แจ้งเรื่อง")
    await say("เริ่มแจ้งเรื่อง")
    return early


@pytest.mark.asyncio
async def test_offer_never_takes_a_draft_past_three_photos(chat):  # noqa: F811
    await _start_with_early_photos(chat, 3)
    for _ in range(3):
        await _send(chat)

    reply = await chat("ใช้ทั้งหมด")

    assert reply.startswith(routing.PHOTOS_FULL_TEXT) and len(await _photos(chat)) == 3


@pytest.mark.asyncio
async def test_offer_survives_a_cancelled_cancel_and_ends_once_answered(chat):  # noqa: F811
    await _start_with_early_photos(chat)
    await _send(chat)
    await chat("ยกเลิก")

    assert "ใช้ทั้งหมด" in _buttons(await chat("ไม่"))
    assert "เลือกประเภทเรื่อง" in await chat("ไม่ใช้")
    assert len(await _photos(chat)) == 1
    assert "media_offer" not in dict((await chat.row()).answers)


@pytest.mark.asyncio
async def test_cancel_forgets_buffered_photos(chat):  # noqa: F811
    await chat("แจ้งเรื่อง")
    await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", _photo())

    await chat("ยกเลิก")

    assert await pre_intake_photo_buffer.list_photos(f"user:{chat.owner_id}") == []


@pytest.mark.asyncio
async def test_a_tap_that_loses_a_race_is_answered_not_dropped(chat, monkeypatch):  # noqa: F811
    review = await _fill(chat)

    async def lost(*args, **kwargs):
        return None

    monkeypatch.setattr("app.services.chat_intake.storage.transition_draft", lost)

    _, reply = await _tap(chat, _buttons(review)["แก้ไข ชื่อ"])

    assert reply.startswith(routing.STALE_TEXT)
