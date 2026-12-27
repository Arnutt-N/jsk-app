"""Flex cards and button taps against PostgreSQL."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from linebot.v3.messaging import FlexContainer, FlexMessage
from sqlalchemy import select

from app.models.intent import IntentCategory, IntentKeyword, MatchType
from app.models.taxonomy import TaxonomyCategory, TaxonomyTopic
from app.models.user import User
from app.services.chat_intake import report_cards, routing
from app.services.chat_intake.cards import IntakeReply
from app.services.chat_intake.storage import pause_open_draft
from app.services.message_intake import postback_handler
from app.services.message_intake.intent_matching import is_exact_keyword
from app.services.outbox import new_outbox
from tests.test_chat_intake_flow import BASE, _fill, chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401


def _buttons(reply: IntakeReply) -> dict[str, str]:
    """Label to postback data for every tappable thing on a reply."""
    found: dict[str, str] = {}

    def walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            action = node.get("action")
            if action and action.get("type") == "postback":
                found[action.get("displayText") or action["label"]] = action["data"]
            for value in node.values():
                walk(value)

    for message in reply.messages():
        walk(message.to_dict())
    return found


async def _tap(say, data: str):
    async with say.sessions() as db:
        user = await db.get(User, say.owner_id)
        routed = await routing.route_intake_postback(db, user=user, data=data, event_id=uuid.uuid4().hex)
        await db.commit()
        return routed


def _assert_valid_card(reply: IntakeReply) -> dict:
    card = next(message for message in reply.messages() if isinstance(message, FlexMessage))
    # The SDK drops unknown keys, so a round trip that keeps everything is well formed.
    sent = FlexContainer.from_dict(reply.bubble).to_dict()
    assert json.dumps(sent, sort_keys=True) == json.dumps(reply.bubble, sort_keys=True)
    assert len(card.alt_text) <= 400
    return sent


@pytest.mark.asyncio
async def test_the_first_screen_links_the_privacy_notice(chat):  # noqa: F811
    notice = await chat("แจ้งเรื่อง")

    assert report_cards.PRIVACY_NOTICE_URL in notice
    first = _assert_valid_card(notice)["footer"]["contents"][0]["action"]
    assert first == {"type": "uri", "label": "ประกาศความเป็นส่วนตัว", "uri": report_cards.PRIVACY_NOTICE_URL}


@pytest.mark.asyncio
async def test_a_whole_draft_can_be_filled_by_tapping(chat):  # noqa: F811
    consent = await chat("แจ้งเรื่อง")
    _assert_valid_card(consent)
    assert set(_buttons(consent)) == {"เริ่มแจ้งเรื่อง", "ยกเลิก"}

    said, categories = await _tap(chat, _buttons(consent)["เริ่มแจ้งเรื่อง"])
    assert said == "เริ่มแจ้งเรื่อง"
    _assert_valid_card(categories)
    name = f"หมวดทดสอบ-{chat.tag}"

    said, topics = await _tap(chat, _buttons(categories)[name])

    assert said == name and "หัวข้อทดสอบ" in _buttons(topics)
    assert all(len(data) <= 300 and "หมวด" not in data for data in _buttons(categories).values())


@pytest.mark.asyncio
async def test_each_review_row_edits_its_own_answer(chat):  # noqa: F811
    review = await _fill(chat)

    sent = _assert_valid_card(review)
    assert len(sent["body"]["contents"]) == 14
    phone_row = sent["body"]["contents"][10]["contents"]
    assert phone_row[1]["text"] == "•••••••000"
    _, question = await _tap(chat, _buttons(review)["แก้ไข ชื่อ"])
    assert "กรุณาพิมพ์ชื่อ" in question
    back = await chat("สมหญิง")
    assert back.bubble and (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_an_old_button_changes_nothing(chat):  # noqa: F811
    review = await _fill(chat)
    old = _buttons(review)["แก้ไข ชื่อ"]
    await _tap(chat, old)
    version = (await chat.row()).version

    _, reply = await _tap(chat, old)

    assert reply.startswith(routing.STALE_TEXT)
    assert (await chat.row()).version == version
    _, other = await _tap(chat, old.replace(old.split("|")[1], "0" * 32))
    assert other == routing.EXPIRED_TEXT


@pytest.mark.asyncio
async def test_cancel_and_resume_are_buttons(chat):  # noqa: F811
    await _fill(chat, until="firstname")

    ask = await chat("ยกเลิก")
    assert set(_buttons(ask)) == {"ทำต่อ", "ใช่ ยกเลิก"}
    _, question = await _tap(chat, _buttons(ask)["ทำต่อ"])
    assert "กรุณาพิมพ์ชื่อ" in question and set(_buttons(question)) == {"ย้อนกลับ", "ยกเลิก"}
    ask = await chat("ยกเลิก")
    _, done = await _tap(chat, _buttons(ask)["ใช่ ยกเลิก"])

    assert done == routing.CANCELLED_TEXT and (await chat.row()).state == "cancelled"


@pytest.mark.asyncio
async def test_long_lists_page_and_search_by_name(chat):  # noqa: F811
    districts = await _fill(chat, until="district_id")
    if not isinstance(districts, IntakeReply):
        raise AssertionError(districts)

    _, second = await _tap(chat, _buttons(districts)["ถัดไป"])
    assert "อำเภอ06" in _buttons(second) and "อำเภอ00" not in _buttons(second)
    found = await chat("อำเภอ1")

    assert {"อำเภอ10", "อำเภอ11"} <= set(_buttons(found))


@pytest.mark.asyncio
async def test_a_district_without_sub_districts_is_not_a_dead_end(chat):  # noqa: F811
    await _fill(chat, until="district_id")

    stuck = await chat("อำเภอ05")

    assert "ย้อนกลับ" in stuck and "ย้อนกลับ" in _buttons(stuck)
    assert "ย้อนกลับ" in await chat("อะไรก็ได้")
    assert "เลือกอำเภอ" in await chat("ย้อนกลับ")


@pytest.mark.asyncio
async def test_a_bot_keyword_sent_alone_is_not_taken_as_an_answer(chat):  # noqa: F811
    await _fill(chat, until="description")
    keyword = f"เมนู{chat.tag}"
    async with chat.sessions() as db:
        category = IntentCategory(name=f"intake-kw-{chat.tag}", is_active=True)
        category.keywords = [IntentKeyword(keyword=keyword, match_type=MatchType.CONTAINS)]
        db.add(category)
        await db.commit()

    async def route(text: str):
        async with chat.sessions() as db:
            user = await db.get(User, chat.owner_id)
            reply = await routing.route_intake_text(
                db,
                user=user,
                text=text,
                event_id=uuid.uuid4().hex,
                is_command=partial(is_exact_keyword, db),
            )
            await db.commit()
            return reply

    try:
        assert await route(keyword) is None
        assert "หน่วยงาน" in await route(f"ขอ{keyword}หน่อย เพราะไฟดับ")
    finally:
        async with chat.sessions() as db:
            await db.delete(await db.get(IntentCategory, category.id))
            await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [None, ("ย้อนกลับ", "คำถาม")], ids=["ignored", "answered"])
async def test_postback_handler_records_both_sides_and_replies(monkeypatch, routed):
    line = SimpleNamespace(save_message=AsyncMock(), reply_text=AsyncMock(), show_loading_animation=AsyncMock())
    friend = SimpleNamespace(get_or_create_user=AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(postback_handler, "get_line_service", lambda: line)
    monkeypatch.setattr(postback_handler, "get_friend_service", lambda: friend)
    route = AsyncMock(return_value=routed)
    monkeypatch.setattr(postback_handler, "route_intake_postback", route)
    event = SimpleNamespace(
        source=SimpleNamespace(type="user", user_id="U-synthetic"),
        postback=SimpleNamespace(data="ci|a|1|back|"),
        reply_token="synthetic-reply",
        webhook_event_id="event-1",
    )
    box = new_outbox()

    await postback_handler.handle_postback_event(event, object(), box)

    assert route.await_args.kwargs["data"] == "ci|a|1|back|"
    saved = [call.kwargs["content"] for call in line.save_message.await_args_list]
    assert saved == (["ย้อนกลับ", "คำถาม"] if routed else [])
    assert len(box) == (1 if routed else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_a_button_tapped_outside_a_private_chat_is_ignored(monkeypatch, source):
    line = SimpleNamespace(show_loading_animation=AsyncMock())
    monkeypatch.setattr(postback_handler, "get_line_service", lambda: line)
    route = AsyncMock()
    monkeypatch.setattr(postback_handler, "route_intake_postback", route)
    event = SimpleNamespace(
        source=SimpleNamespace(type=source, user_id="U-synthetic"),
        postback=SimpleNamespace(data="ci|a|1|details|1"),
        reply_token="synthetic-reply",
        webhook_event_id="event-1",
    )
    box = new_outbox()

    await postback_handler.handle_postback_event(event, object(), box)

    assert route.await_count == 0 and len(box) == 0


@pytest.mark.asyncio
async def test_buttons_work_after_resuming_an_edit(chat):  # noqa: F811
    await _fill(chat)
    await chat("แก้ไข 8")
    async with chat.sessions() as db:
        await pause_open_draft(db, owner_id=chat.owner_id, channel="line", now=datetime.now(timezone.utc))
        await db.commit()
    resumed = await chat("เริ่มแจ้งเรื่อง")

    _, reply = await _tap(chat, _buttons(resumed)["นาง"])

    assert not reply.startswith(routing.GONE_TEXT)
    assert dict((await chat.row()).answers)["prefix"] == "นาง"


@pytest.mark.asyncio
async def test_forged_button_data_neither_writes_nor_crashes(chat):  # noqa: F811
    await _fill(chat, until="phone_number")
    row = await chat.row()
    prefix = f"ci|{row.draft_id}|{row.version}|"

    _, reply = await _tap(chat, f"{prefix}pick|{BASE}")
    assert reply.startswith(routing.GONE_TEXT)
    for data in (f"{prefix}edit|100", f"{prefix}edit|120", f"{prefix}bogus|", "ci|broken"):
        assert await _tap(chat, data) is None

    after = await chat.row()
    assert (after.version, after.answers) == (row.version, row.answers)


@pytest.mark.asyncio
async def test_a_choice_or_name_that_matches_a_command_is_still_an_answer(chat):  # noqa: F811
    async with chat.sessions() as db:
        query = select(TaxonomyCategory).where(TaxonomyCategory.name == f"หมวดทดสอบ-{chat.tag}")
        category = (await db.execute(query)).scalar_one()
        db.add(TaxonomyTopic(category_id=category.id, name="ยกเลิก", sort_order=1))
        await db.commit()
    topics = await _fill(chat, until="topic_subcategory_id")

    _, question = await _tap(chat, _buttons(topics)["ยกเลิก"])

    assert "รายละเอียด" in question and (await chat.row()).pending_field == "description"


@pytest.mark.asyncio
async def test_a_name_equal_to_a_bot_keyword_is_accepted(chat):  # noqa: F811
    await _fill(chat, until="firstname")

    async def always(_: str) -> bool:
        return True

    async with chat.sessions() as db:
        user = await db.get(User, chat.owner_id)
        reply = await routing.route_intake_text(
            db, user=user, text="สมชาย", event_id=uuid.uuid4().hex, is_command=always
        )
        await db.commit()

    assert "กรุณาพิมพ์นามสกุล" in reply


@pytest.mark.asyncio
async def test_prefix_question_lists_every_prefix_without_paging(chat):  # noqa: F811
    question = await _fill(chat, until="prefix")

    assert "7. อื่นๆ" in question and "หน้า 1/" not in question
