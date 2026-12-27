"""Whole text-mode conversations against PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.core.config import settings
from app.models import ChatIntakeDraft
from app.models.geography import District, Province, SubDistrict
from app.models.taxonomy import TaxonomyCategory, TaxonomyTopic
from app.models.user import User
from app.services.chat_intake import report_cards, routing
from app.services.chat_intake.storage import pause_open_draft
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401

BASE = 990000
STATUS = frozenset({"สถานะ"})


@pytest_asyncio.fixture
async def chat(draft_sessions, monkeypatch):  # noqa: F811
    sessions, owner_id = draft_sessions
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", True)
    tag = uuid.uuid4().hex[:8]
    async with sessions() as db:
        category = TaxonomyCategory(name=f"หมวดทดสอบ-{tag}", sort_order=-10)
        category.topics = [TaxonomyTopic(name="หัวข้อทดสอบ", sort_order=0)]
        db.add(category)
        db.add(Province(id=BASE, name_th=f"จังหวัดทดสอบ-{tag}"))
        db.add(Province(id=BASE + 1, name_th=f"จังหวัดสำรอง-{tag}"))
        await db.flush()
        for offset in range(12):
            db.add(District(id=BASE + offset, province_id=BASE, name_th=f"อำเภอ{offset:02d}"))
        db.add(District(id=BASE + 50, province_id=BASE + 1, name_th="อำเภอสำรอง"))
        await db.flush()
        db.add(SubDistrict(id=BASE, district_id=BASE, name_th="ตำบลหนึ่ง"))
        db.add(SubDistrict(id=BASE + 50, district_id=BASE + 50, name_th="ตำบลสำรอง"))
        await db.commit()
        category_id = category.id

    async def say(text: str, *, keywords: tuple[str, ...] = ("เจ้าหน้าที่",)) -> str | None:
        async def load_keywords() -> list[str]:
            return list(keywords)

        async with sessions() as db:
            user = await db.get(User, owner_id)
            reply = await routing.route_intake_text(
                db,
                user=user,
                text=text,
                event_id=uuid.uuid4().hex,
                reserved=STATUS,
                handoff_keywords=load_keywords,
            )
            await db.commit()
            return reply

    async def row() -> ChatIntakeDraft:
        async with sessions() as db:
            query = select(ChatIntakeDraft).order_by(ChatIntakeDraft.id.desc()).limit(1)
            return (await db.execute(query.where(ChatIntakeDraft.owner_id == owner_id))).scalar_one()

    say.row = row
    say.sessions = sessions
    say.owner_id = owner_id
    say.tag = tag
    try:
        yield say
    finally:
        async with sessions() as db:
            await db.execute(delete(SubDistrict).where(SubDistrict.id >= BASE))
            await db.execute(delete(District).where(District.id >= BASE))
            await db.execute(delete(Province).where(Province.id >= BASE))
            await db.execute(delete(TaxonomyTopic).where(TaxonomyTopic.category_id == category_id))
            await db.execute(delete(TaxonomyCategory).where(TaxonomyCategory.id == category_id))
            await db.commit()


async def _fill(say, *, until: str | None = None) -> str:
    """Answer in order, stopping before the question whose answer is `until`."""
    steps = [
        ("แจ้งเรื่อง", None),
        ("เริ่มแจ้งเรื่อง", None),
        (f"หมวดทดสอบ-{say.tag}", "topic_category_id"),
        ("1", "topic_subcategory_id"),
        ("พบเจ้าหน้าที่เรียกรับเงิน โทร 0810000000", "description"),
        ("4", "agency"),
        (f"จังหวัดทดสอบ-{say.tag}", "province_id"),
        ("อำเภอ00", "district_id"),
        ("ตำบลหนึ่ง", "sub_district_id"),
        ("นาย", "prefix"),
        ("สมชาย", "firstname"),
        ("ใจดี", "lastname"),
        ("081-000-0000", "phone_number"),
        ("ข้าม", "email"),
        ("ข้าม", "photos"),
    ]
    reply = ""
    for text, field in steps:
        if field == until and until is not None:
            break
        reply = await say(text)
        assert reply, (text, field)
    return reply


@pytest.mark.asyncio
async def test_answering_every_question_reaches_a_masked_review(chat):
    review = await _fill(chat)

    row = await chat.row()
    assert row.state == "review" and row.pending_field is None
    answers = dict(row.answers)
    assert answers["phone_number"] == "0810000000" and answers["email"] == ""
    assert answers["agency"] == "ผู้นำชุมชนและจิตอาสา"
    assert "11. เบอร์โทรศัพท์: •••••••000" in review
    assert "กำนัน ผู้ใหญ่บ้าน" in review and "12. อีเมล: -" in review
    assert "0810000000" in await chat("ดูรายละเอียด")
    assert "เลขติดตาม" in await chat("ยืนยันส่งเรื่อง")
    assert await chat("สวัสดี") is None


@pytest.mark.asyncio
async def test_bad_answers_keep_the_question_and_earlier_answers(chat):
    await _fill(chat, until="district_id")

    assert "ไม่พบตัวเลือก" in await chat("อำเภอที่ไม่มี")
    assert "ใกล้เคียง" in await chat("อำเภอ1")
    page_two = await chat("ถัดไป")
    assert "11. อำเภอ10" in page_two and "หน้า 2/2" in page_two
    assert "1. อำเภอ00" in await chat("ก่อนหน้า")
    assert await chat("สถานะ") is None
    assert await chat("เจ้าหน้าที่") is None
    assert await chat("ขอคุยกับเจ้าหน้าที่หน่อย") is None
    assert (await chat.row()).pending_field == "district_id@0"


@pytest.mark.asyncio
async def test_editing_a_parent_asks_its_children_again_then_returns_to_review(chat):
    await _fill(chat)

    assert "เลือกจังหวัด" in await chat("แก้ไข 5")
    assert "เลือกอำเภอ" in await chat(f"จังหวัดสำรอง-{chat.tag}")
    assert "เลือกตำบล" in await chat("อำเภอสำรอง")
    review = await chat("ตำบลสำรอง")

    assert review.startswith("ตรวจสอบข้อมูล") and "ตำบลสำรอง" in review and "สมชาย" in review
    assert (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_back_revisits_the_previous_question(chat):
    await _fill(chat, until="lastname")

    assert "กรุณาพิมพ์ชื่อ" in await chat("ย้อนกลับ")
    assert "กรุณาพิมพ์นามสกุล" in await chat("สมหญิง")
    assert dict((await chat.row()).answers)["firstname"] == "สมหญิง"


@pytest.mark.asyncio
async def test_cancel_asks_first_and_no_returns_to_the_question(chat):
    await _fill(chat, until="firstname")

    assert await chat("ยกเลิก") == report_cards.CONFIRM_CANCEL_TEXT
    assert await chat("อะไรนะ") == report_cards.CONFIRM_CANCEL_TEXT
    assert "กรุณาพิมพ์ชื่อ" in await chat("ไม่")
    await chat("ยกเลิก")
    assert await chat("ใช่") == routing.CANCELLED_TEXT
    row = await chat.row()
    assert (row.state, row.answers) == ("cancelled", [])


@pytest.mark.asyncio
async def test_resume_after_staff_asks_the_same_question(chat):
    await _fill(chat, until="phone_number")
    async with chat.sessions() as db:
        await pause_open_draft(db, owner_id=chat.owner_id, channel="line", now=datetime.now(timezone.utc))
        await db.commit()

    assert await chat("สวัสดี") is None
    resumed = await chat("เริ่มแจ้งเรื่อง")

    assert resumed.startswith(routing.RESUMED_TEXT) and "เบอร์โทรศัพท์" in resumed
    assert "เบอร์โทรศัพท์ไม่ถูกต้อง" in await chat("12")


@pytest.mark.asyncio
async def test_cancel_question_never_traps_staff_or_lookup_requests(chat):
    await _fill(chat, until="firstname")
    await chat("ยกเลิก")

    assert await chat("เจ้าหน้าที่") is None
    assert await chat("ขอคุยกับเจ้าหน้าที่หน่อย") is None
    assert await chat("สถานะ") is None


@pytest.mark.asyncio
async def test_staff_takeover_drops_a_pending_cancel_and_keeps_the_draft_alive(chat):
    await _fill(chat, until="firstname")
    await chat("ยกเลิก")

    async def takeover() -> None:
        async with chat.sessions() as db:
            await pause_open_draft(db, owner_id=chat.owner_id, channel="line", now=datetime.now(timezone.utc))
            await db.commit()

    await takeover()
    assert await chat("ใช่") is None
    async with chat.sessions() as db:
        await db.execute(
            update(ChatIntakeDraft)
            .where(ChatIntakeDraft.owner_id == chat.owner_id)
            .values(idle_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1))
        )
        await db.commit()
    await takeover()

    row = await chat.row()
    assert (row.state, row.pending_field) == ("paused", None)
    assert row.idle_expires_at > datetime.now(timezone.utc) + timedelta(hours=23)


@pytest.mark.asyncio
async def test_keeping_or_resuming_a_complete_draft_returns_to_review_state(chat):
    await _fill(chat)
    await chat("ยกเลิก")
    await chat("ไม่")
    assert (await chat.row()).state == "review"

    async with chat.sessions() as db:
        await pause_open_draft(db, owner_id=chat.owner_id, channel="line", now=datetime.now(timezone.utc))
        await db.commit()
    await chat("เริ่มแจ้งเรื่อง")
    assert (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_long_description_is_paged_within_line_limit_and_long_digits_are_rejected(chat):
    await _fill(chat, until="description")
    description = "\U0001F600" * 3000 + "ก" * 2000
    await chat(description)
    assert "ไม่พบตัวเลือก" in await chat("1" * 4500)
    await _fill_rest(chat)

    pages = [await chat("ดูรายละเอียด"), await chat("ดูรายละเอียด 2"), await chat("ดูรายละเอียด 3")]

    assert all(len(page.encode("utf-16-le")) // 2 <= 5000 for page in pages)
    assert "หน้า 1/3" in pages[0]
    assert "".join(page.split("\n", 1)[1].rsplit("\n", 1)[0] for page in pages[:2]) in description
    assert pages[2].split("\n", 1)[1].rsplit("\n", 1)[0] == description[4800:]


async def _fill_rest(say) -> None:
    for text in ("1", f"จังหวัดทดสอบ-{say.tag}", "อำเภอ00", "ตำบลหนึ่ง", "นาย", "สมชาย", "ใจดี", "0810000000", "ข้าม", "ข้าม"):
        assert await say(text), text
