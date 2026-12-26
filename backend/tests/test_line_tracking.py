"""Service menu and request tracking from a LINE chat, against PostgreSQL."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from linebot.v3.messaging import FlexContainer, FlexMessage
from linebot.v3.webhooks import MessageEvent, PostbackEvent
from sqlalchemy import delete, update

from app.core.config import settings
from app.models.intent import IntentCategory, IntentKeyword, MatchType
from app.models.service_request import RequestStatus, ServiceRequest
from app.models.user import User, UserRole
from app.services import booking_settings
from app.services.chat_intake import supplement
from app.services.chat_intake.questions import FIELDS
from app.services.chat_intake.storage import pause_open_draft
from app.services.flex_messages import build_request_status_list
from app.services.handoff_service import handoff_service
from app.services.message_intake import message_handler, postback_handler
from app.services.outbox import drain_outbox, new_outbox
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_group_chat_lookups import _event

# 18:30 UTC is already the next day in Bangkok.
CREATED = datetime(2026, 1, 4, 18, 30, tzinfo=timezone.utc)
CREATED_TEXT = "5/1/2569 01:30 น."


class Sent:
    """Everything one inbound event replied with."""

    def __init__(self, line) -> None:
        self.messages: list = []
        self.text = ""
        for call in line.reply_messages.await_args_list:
            self.messages.extend(call.args[1])
        texts = [call.args[1] for call in line.reply_text.await_args_list]
        self.flex = [call.args[1:] for call in line.reply_flex.await_args_list]
        self.history = [call.kwargs["content"] for call in line.save_message.await_args_list]
        self.outgoing = [
            call.kwargs["content"]
            for call in line.save_message.await_args_list
            if call.kwargs["direction"].value == "OUTGOING"
        ]
        self.text = "\n".join([*texts, *self.outgoing])
        self.cards = [m.contents.to_dict() for m in self.messages if isinstance(m, FlexMessage)]

    @property
    def nothing(self) -> bool:
        return not (self.messages or self.text or self.flex)

    def visible(self) -> str:
        """All reply content a citizen could read."""
        return json.dumps(
            [self.text, [m.to_dict() for m in self.messages], self.flex], ensure_ascii=False, default=str
        )

    def actions(self) -> dict[str, str]:
        """Label to postback data or sent text for every tappable thing."""
        found: dict[str, str] = {}

        def walk(node) -> None:
            if isinstance(node, list):
                for item in node:
                    walk(item)
            elif isinstance(node, dict):
                action = node.get("action")
                if action and action.get("type") in {"postback", "message"}:
                    found[action["label"]] = action.get("data") or action["text"]
                for value in node.values():
                    walk(value)

        walk([m.to_dict() for m in self.messages])
        return found


@pytest_asyncio.fixture
async def line_chat(chat, monkeypatch):  # noqa: F811
    """Drive the real message and postback handlers, with LINE itself faked."""
    state = SimpleNamespace(source="user", line=None, line_user_id=None)
    # A real handoff replies through the LINE API; only its keyword matching runs.
    state.handoff = AsyncMock(return_value=True)
    monkeypatch.setattr(handoff_service, "_do_handoff", state.handoff)

    async def run(handler, event) -> Sent:
        line = SimpleNamespace(
            get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
            save_message=AsyncMock(),
            show_loading_animation=AsyncMock(),
            reply_text=AsyncMock(),
            reply_flex=AsyncMock(),
            reply_messages=AsyncMock(),
        )
        async with chat.sessions() as db:
            user = await db.get(User, chat.owner_id)
            friend = SimpleNamespace(
                get_or_create_user=AsyncMock(return_value=user),
                refresh_profile=AsyncMock(return_value=user),
            )
            for module in (message_handler, postback_handler):
                monkeypatch.setattr(module, "get_line_service", lambda: line)
                monkeypatch.setattr(module, "get_friend_service", lambda: friend)
            # The older lookups resolve LINE through the package instead.
            monkeypatch.setattr("app.services.message_intake.line_service", line)
            monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
            box = new_outbox()
            await handler(event, db, box)
            await db.commit()
        await drain_outbox(box)
        return Sent(line)

    async def resolve(db, raw):
        return await db.get(User, chat.owner_id)

    monkeypatch.setattr("app.services.user_identity_service.resolve_by_line_id", resolve)
    booking_settings._invalidate_booking_config_cache()

    async def send(text: str, *, source: str = "user") -> Sent:
        event = _event(
            MessageEvent,
            source,
            user_id=state.line_user_id,
            type="message",
            message={"type": "text", "id": uuid.uuid4().hex, "quoteToken": "q", "text": text},
            webhookEventId=uuid.uuid4().hex,
        )
        return await run(message_handler.handle_message_event, event)

    async def tap(data: str, *, source: str = "user") -> Sent:
        event = _event(
            PostbackEvent,
            source,
            user_id=state.line_user_id,
            type="postback",
            postback={"data": data},
            webhookEventId=uuid.uuid4().hex,
        )
        return await run(postback_handler.handle_postback_event, event)

    async with chat.sessions() as db:
        stranger = User(username=f"other-{uuid.uuid4().hex}", line_user_id_hash=uuid.uuid4().hex, role=UserRole.USER)
        db.add(stranger)
        await db.commit()

    async def request(*, owner: int | None = None, **values) -> int:
        values.setdefault("topic_category", "หัวข้อ")
        values.setdefault("created_at", CREATED)
        async with chat.sessions() as db:
            row = ServiceRequest(user_id=owner or chat.owner_id, **values)
            db.add(row)
            await db.commit()
            return row.id

    async def change(request_id: int, **values) -> None:
        async with chat.sessions() as db:
            await db.execute(update(ServiceRequest).where(ServiceRequest.id == request_id).values(**values))
            await db.commit()

    state.send, state.tap, state.request, state.change = send, tap, request, change
    state.stranger = stranger.id
    state.say = chat
    try:
        yield state
    finally:
        async with chat.sessions() as db:
            await db.execute(delete(ServiceRequest).where(ServiceRequest.user_id.in_([chat.owner_id, stranger.id])))
            await db.execute(delete(User).where(User.id == stranger.id))
            await db.commit()


def _ids(sent: Sent) -> list[int]:
    return [int(found) for found in re.findall(r"^#(\d+) ", sent.text, re.MULTILINE)]


def _assert_valid_cards(sent: Sent) -> None:
    for message in sent.messages:
        if isinstance(message, FlexMessage):
            card = message.contents.to_dict()
            assert FlexContainer.from_dict(card).to_dict() == card
            assert len(message.alt_text) <= 400


async def _seven(line_chat) -> list[int]:
    """Seven owned requests, newest first, and one that belongs to someone else."""
    owned = [await line_chat.request(created_at=CREATED.replace(minute=minute)) for minute in range(7)]
    await line_chat.request(owner=line_chat.stranger, topic_category="ของคนอื่น")
    return owned[::-1]


# 1. existing สถานะ returns five owned cases
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["สถานะ", "ติดตาม", "ติดตามงาน", "เช็กสถานะ", "เช็คสถานะ", "ติดตามเรื่อง"])
async def test_a_status_command_lists_the_five_latest_owned_cases(line_chat, command):
    newest = await _seven(line_chat)

    sent = await line_chat.send(command)

    assert _ids(sent) == newest[:5]
    assert "ของคนอื่น" not in sent.visible()
    _assert_valid_cards(sent)


@pytest.mark.asyncio
async def test_an_empty_list_offers_a_new_request_and_staff_help(line_chat):
    sent = await line_chat.send("สถานะ")

    assert "ยังไม่พบเรื่อง" in sent.text and "ติดต่อเจ้าหน้าที่" in sent.text
    assert sent.actions()["แจ้งเรื่องใหม่"] == "แจ้งเรื่องใหม่"


# 2. menu opens without draft mutation
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["เมนู", "บริการ"])
async def test_the_menu_leaves_an_open_draft_as_it_was(line_chat, command):
    question = await _fill(line_chat.say, until="firstname")
    before = await line_chat.say.row()

    sent = await line_chat.send(command)

    after = await line_chat.say.row()
    assert (after.version, after.state, after.pending_field, after.answers) == (
        before.version,
        before.state,
        before.pending_field,
        before.answers,
    )
    assert sent.actions()["แจ้งเรื่อง"] == "แจ้งเรื่อง"
    assert sent.actions()["ติดตามเรื่อง"] == "ติดตามเรื่อง"
    assert sent.actions()["ติดต่อเจ้าหน้าที่"] == "ติดต่อเจ้าหน้าที่"
    assert sent.outgoing[-1].endswith(str(question))
    _assert_valid_cards(sent)


@pytest.mark.asyncio
async def test_the_menu_shows_only_enabled_services(line_chat, monkeypatch):
    config = SimpleNamespace(enabled=False, service_types=())
    monkeypatch.setattr(booking_settings, "load_booking_config", AsyncMock(return_value=config))
    closed = (await line_chat.send("เมนู")).actions()
    assert not {"จองคิว", "คิวของฉัน", "คำถามที่พบบ่อย"} & set(closed)

    config.enabled, config.service_types = True, ("ปรึกษา",)
    async with line_chat.say.sessions() as db:
        category = IntentCategory(name=f"faq-{line_chat.say.tag}")
        category.keywords = [IntentKeyword(keyword="คำถามที่พบบ่อย", match_type=MatchType.EXACT)]
        db.add(category)
        await db.commit()
    try:
        opened = (await line_chat.send("เมนู")).actions()
    finally:
        async with line_chat.say.sessions() as db:
            await db.execute(delete(IntentKeyword).where(IntentKeyword.category_id == category.id))
            await db.execute(delete(IntentCategory).where(IntentCategory.id == category.id))
            await db.commit()
    assert {"จองคิว", "คิวของฉัน", "คำถามที่พบบ่อย"} <= set(opened)


# 3. reference selects the correct case
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ติดตาม {}", "ติดตามเรื่อง #{}", "ติดตามงาน{}", "ติดตาม   #{}"])
async def test_a_reference_opens_that_case(line_chat, command):
    wanted = await line_chat.request(topic_category="เรื่องที่หนึ่ง", description="ความลับของคำร้อง")
    await line_chat.request(topic_category="เรื่องที่สอง")

    sent = await line_chat.send(command.format(wanted))

    assert f"เรื่อง #{wanted}" in sent.text
    assert "เรื่องที่หนึ่ง" in sent.text and "เรื่องที่สอง" not in sent.visible()
    assert f"แจ้งเมื่อ {CREATED_TEXT}" in sent.text
    assert "ความลับของคำร้อง" not in sent.visible()
    assert sent.actions()["เพิ่มรูป"] == f"เพิ่มรูป {wanted}"
    _assert_valid_cards(sent)


# 4. foreign and unknown references produce identical replies
@pytest.mark.asyncio
async def test_foreign_and_unknown_references_get_the_same_reply(line_chat):
    foreign = await line_chat.request(owner=line_chat.stranger, topic_category="ของคนอื่น")

    seen = [(await line_chat.send(f"ติดตาม {ref}")) for ref in (foreign, 999999999)]
    tapped = [(await line_chat.tap(f"svc|case|{ref}")) for ref in (foreign, 999999999, "x", "9" * 12)]

    assert seen[0].visible() == seen[1].visible()
    assert "ไม่พบเรื่อง" in seen[0].text
    assert str(foreign) not in seen[0].visible()
    assert tapped[0].visible() == tapped[1].visible()
    assert "ของคนอื่น" not in tapped[0].visible()
    assert tapped[2].nothing and tapped[3].nothing


# 5. rejected case ends without success
@pytest.mark.asyncio
async def test_a_rejected_case_never_shows_completion(line_chat):
    case = await line_chat.request(status=RequestStatus.REJECTED, completed_at=CREATED)

    sent = await line_chat.send(f"ติดตาม {case}")

    assert "ยกเลิก/ปฏิเสธ" in sent.text
    assert "เสร็จสิ้น" not in sent.visible()
    assert "เพิ่มรูป" not in sent.actions()


# 6. skipped approval shows no invented date
@pytest.mark.asyncio
async def test_a_case_completed_without_approval_shows_only_real_dates(line_chat):
    done = datetime(2026, 2, 1, 2, 0, tzinfo=timezone.utc)
    case = await line_chat.request(status=RequestStatus.COMPLETED, completed_at=done)

    sent = await line_chat.send(f"ติดตาม {case}")

    assert "เสร็จสิ้นเมื่อ 1/2/2569 09:00 น." in sent.text
    assert "รออนุมัติ" not in sent.visible()
    assert re.findall(r"\d+/\d+/25\d\d", sent.text) == ["5/1/2569", "1/2/2569"]
    assert "เพิ่มรูป" not in sent.actions()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "label", "current"),
    [
        (RequestStatus.PENDING, "รอดำเนินการ", "รับเรื่อง"),
        (RequestStatus.ACKNOWLEDGED, "รอดำเนินการ", "รับเรื่อง"),
        (RequestStatus.IN_PROGRESS, "กำลังดำเนินงาน", "กำลังดำเนินงาน"),
        (RequestStatus.AWAITING_APPROVAL, "รออนุมัติ", "รออนุมัติ"),
        (RequestStatus.COMPLETED, "เสร็จสิ้น", "เสร็จสิ้น"),
        (None, "ตรวจสอบสถานะอีกครั้ง", None),
    ],
)
async def test_each_stored_status_has_one_honest_stage(line_chat, status, label, current):
    case = await line_chat.request()
    await line_chat.change(case, status=status)

    sent = await line_chat.send(f"ติดตาม {case}")

    assert f"สถานะ: {label}" in sent.text
    marked = re.findall(r"● (.+?) \(ขั้นตอนปัจจุบัน\)", sent.text)
    assert marked == ([current] if current else [])
    assert "RequestStatus" not in sent.visible()


# 7. pagination returns older owned cases
@pytest.mark.asyncio
async def test_the_next_page_holds_the_older_owned_cases(line_chat):
    newest = await _seven(line_chat)
    first = await line_chat.send("ติดตาม")

    tapped = await line_chat.tap(first.actions()["ดูเรื่องเก่ากว่า"])
    typed = await line_chat.send("ติดตาม หน้า 2")

    assert _ids(tapped) == _ids(typed) == newest[5:]
    assert "ดูเรื่องเก่ากว่า" not in tapped.actions()
    assert _ids(await line_chat.tap(tapped.actions()["เรื่องใหม่กว่า"])) == newest[:5]
    assert _ids(await line_chat.send("ติดตาม หน้า 9")) == newest[:5]
    _assert_valid_cards(first)


# 8. stale card refreshes state
@pytest.mark.asyncio
async def test_an_old_button_reads_the_latest_state(line_chat):
    case = await line_chat.request()
    listed = await line_chat.send("สถานะ")
    button = listed.actions()[f"ดูความคืบหน้า #{case}"]
    opened = await line_chat.tap(button)
    assert "สถานะ: รอดำเนินการ" in opened.text

    await line_chat.change(case, status=RequestStatus.COMPLETED)
    again = await line_chat.tap(opened.actions()["รีเฟรช"])

    assert "สถานะ: เสร็จสิ้น" in again.text
    assert "เพิ่มรูป" not in again.actions()

    await line_chat.change(case, user_id=line_chat.stranger)
    assert "ไม่พบเรื่อง" in (await line_chat.tap(button)).text


@pytest.mark.asyncio
async def test_the_old_tracking_button_opens_the_new_list(line_chat):
    newest = await _seven(line_chat)

    assert _ids(await line_chat.tap("action=track_requests")) == newest[:5]


# 9. group lookup reveals nothing
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_a_group_learns_nothing(line_chat, source):
    case = await line_chat.request()

    for command in ("สถานะ", "เช็กสถานะ", f"ติดตาม {case}", "เมนู", "เช็คคิว", "ติดตาม หน้า 2"):
        assert (await line_chat.send(command, source=source)).nothing, command
    for data in (f"svc|case|{case}", "svc|list|1", "action=track_requests"):
        assert (await line_chat.tap(data, source=source)).nothing, data


@pytest.mark.asyncio
async def test_staff_ownership_silences_the_service_buttons(line_chat):
    case = await line_chat.request()
    async with line_chat.say.sessions() as db:
        await db.execute(update(User).where(User.id == line_chat.say.owner_id).values(chat_mode="HUMAN"))
        await db.commit()

    assert (await line_chat.send("เมนู")).outgoing == []
    assert (await line_chat.tap(f"svc|case|{case}")).nothing


# Small slips in a typed command still reach it.
@pytest.mark.asyncio
@pytest.mark.parametrize("typed", ["เชคคิว", "คิวของฉันครับ"])
async def test_a_misspelled_queue_command_shows_the_queue(line_chat, typed):
    sent = await line_chat.send(typed)

    assert "คิวนัดหมาย" in sent.text
    # Staff read what the citizen really typed.
    assert sent.history[0] == typed


@pytest.mark.asyncio
async def test_a_polite_case_number_opens_that_case(line_chat):
    case = await line_chat.request()

    assert f"เรื่อง #{case}" in (await line_chat.send(f"ติดตาม {case} ค่ะ")).text


@pytest.mark.asyncio
async def test_a_polite_command_works_inside_a_draft(line_chat):
    await line_chat.send("แจ้ง เรื่องค่ะ")
    assert (await line_chat.say.row()).state == "notice"
    await line_chat.send("เริ่มแจ้งเรื่องค่ะ")
    assert (await line_chat.say.row()).state == "collecting"

    asked = await line_chat.send("ยกเลิกค่ะ")

    assert "ยืนยันยกเลิก" in asked.text
    assert (await line_chat.say.row()).state == "collecting"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["สมหญิงค่ะ", "ขอยกเลิกนัดค่ะ"])
async def test_an_answer_that_is_no_command_is_stored_as_typed(line_chat, answer):
    await _fill(line_chat.say, until="firstname")

    await line_chat.send(answer)

    assert dict((await line_chat.say.row()).answers)["firstname"] == answer


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_a_group_gets_no_reply_to_a_misspelled_command(line_chat, source):
    for typed in ("เชคคิว", "เมนูค่ะ", "สถานะครับ"):
        assert (await line_chat.send(typed, source=source)).nothing, typed


# 10. text fallback resumes pending field
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["สถานะ", "ติดตาม {}", "คิวของฉัน", "เช็คคิว", "จองคิว"])
async def test_a_lookup_returns_to_the_pending_question(line_chat, command):
    case = await line_chat.request()
    question = await _fill(line_chat.say, until="firstname")

    sent = await line_chat.send(command.format(case))

    assert sent.outgoing[-1].endswith(str(question))
    await line_chat.send("สมหญิง")
    assert dict((await line_chat.say.row()).answers)["firstname"] == "สมหญิง"


MENU_BUTTONS = ("แจ้งเรื่อง", "ติดตามเรื่อง", "จองคิว", "คิวของฉัน", "คำถามที่พบบ่อย", "ติดต่อเจ้าหน้าที่")
DRAFT_STEPS = ("notice", "photo_offer", *FIELDS, "review", "cancel_confirm", "paused", "supplement")


async def _open_draft(line_chat, step: str) -> None:
    say = line_chat.say
    if step == "notice":
        await say("แจ้งเรื่อง")
    elif step == "photo_offer":
        await say("แจ้งเรื่อง")
        await supplement.photo_buffer().add_photo(f"user:{say.owner_id}", "synthetic-media")
        await say("เริ่มแจ้งเรื่อง")
    elif step == "review":
        await _fill(say)
    elif step == "cancel_confirm":
        await _fill(say, until="firstname")
        await say("ยกเลิก")
    elif step == "paused":
        await _fill(say, until="firstname")
        async with say.sessions() as db:
            await pause_open_draft(db, owner_id=say.owner_id, channel="line", now=datetime.now(timezone.utc))
            await db.commit()
    elif step == "supplement":
        await line_chat.send(f"เพิ่มรูป {await line_chat.request()}")
    else:
        await _fill(say, until=step)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", DRAFT_STEPS)
async def test_no_menu_button_is_taken_as_an_answer(line_chat, monkeypatch, step):
    # An admin list that matches the staff button only as part of the text.
    monkeypatch.setattr(handoff_service, "get_configurable_keywords", AsyncMock(return_value=["เจ้าหน้าที่"]))
    bot = AsyncMock(return_value=([], None, None))
    monkeypatch.setattr(message_handler, "resolve_reply_responses", bot)
    await _open_draft(line_chat, step)

    async def stored() -> tuple:
        row = await line_chat.say.row()
        return row.version, row.state, row.pending_field, row.answers

    before = await stored()
    for button in MENU_BUTTONS:
        await line_chat.send(button)
        assert await stored() == before, button

    assert [call.args[0] for call in bot.await_args_list] == ["คำถามที่พบบ่อย"]
    assert line_chat.handoff.await_count == 1


@pytest.mark.asyncio
async def test_a_lookup_that_closes_the_draft_does_not_say_it_can_continue(line_chat):
    case = await line_chat.request()
    await line_chat.send(f"เพิ่มรูป {case}")
    await line_chat.change(case, status=RequestStatus.COMPLETED)

    sent = await line_chat.send("สถานะ")

    assert supplement.CLOSED_TEXT in sent.text
    assert "ทำต่อ" not in sent.visible()
    assert (await line_chat.say.row()).state == "cancelled"


# Switched off, nothing changes for anyone who is not a listed test account.
@pytest.mark.asyncio
@pytest.mark.parametrize("testers", ["", "U" + "f" * 32], ids=["no-test-accounts", "someone-else-listed"])
async def test_switched_off_the_old_commands_behave_as_before(line_chat, monkeypatch, testers):
    newest = await _seven(line_chat)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", False)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", testers)

    sent = await line_chat.send("สถานะ")

    async with line_chat.say.sessions() as db:
        rows = [await db.get(ServiceRequest, request_id) for request_id in newest[:5]]
    assert sent.flex == [("สถานะคำร้องของคุณ", build_request_status_list(rows))]
    assert not sent.messages and not sent.outgoing
    for command in ("เมนู", "บริการ", "ติดตามงาน", "เช็กสถานะ", "เช็คคิว", "เชคคิว", "คิวค่ะ", f"ติดตาม {newest[0]}"):
        assert (await line_chat.send(command)).nothing, command
    for data in (f"svc|case|{newest[0]}", "svc|list|1"):
        assert (await line_chat.tap(data)).nothing, data
    assert (await line_chat.tap("action=track_requests")).flex == sent.flex
