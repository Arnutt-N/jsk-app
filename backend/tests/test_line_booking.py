"""Booking an appointment from a LINE chat, against PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.config import settings
from app.models.booking import Booking, BookingStatus
from app.models.business_hours import BusinessHours
from app.models.user import User
from app.services import booking_notifications, booking_settings
from app.services.booking_service import BookingConfig, ReminderUnit, get_booked_counts, local_now
from app.services.chat_intake import booking, routing, supplement
from app.services.chat_intake.booking_steps import thai_day
from app.services.chat_intake.cards import PRIVACY_NOTICE_URL
from app.services.chat_intake.storage import pause_open_draft
from app.services.consent_text import DEFAULT_TEXT
from app.services.flex_messages import build_booking_list
from app.services.handoff_service import handoff_service
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_line_tracking import _assert_valid_cards, line_chat  # noqa: F401

LAW, MEDIATION = "ปรึกษากฎหมาย", "ไกล่เกลี่ย"
CONFIRM = "ยืนยันจองคิว"


def _config(**changes) -> BookingConfig:
    config = BookingConfig(
        enabled=True,
        service_types=(LAW, MEDIATION),
        slot_minutes=60,
        slot_capacity=2,
        advance_days=30,
        blackout_dates=frozenset(),
        reminder_enabled=False,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
        service_topics={LAW: ("แพ่ง", "อาญา")},
    )
    return replace(config, **changes)


def _on(days: int) -> date:
    return local_now().date() + timedelta(days=days)


@pytest_asyncio.fixture
async def desk(line_chat, monkeypatch):  # noqa: F811
    """A chat with booking open every day from 08:00 to 17:00."""
    sessions = line_chat.say.sessions
    state = SimpleNamespace(
        config=_config(), sessions=sessions, owner=line_chat.say.owner_id, stranger=line_chat.stranger
    )

    async def load(db, *, fresh: bool = False) -> BookingConfig:
        return state.config

    monkeypatch.setattr(booking_settings, "load_booking_config", load)
    monkeypatch.setattr(booking_notifications, "load_booking_config", load)
    monkeypatch.setattr(booking_notifications, "AsyncSessionLocal", sessions)
    state.telegram, state.email, state.push = AsyncMock(return_value=True), AsyncMock(), AsyncMock()
    monkeypatch.setattr(booking_notifications.telegram_service, "send_alert_message", state.telegram)
    monkeypatch.setattr(booking_notifications, "send_booking_email", state.email)
    monkeypatch.setattr(booking_notifications, "_push_flex", state.push)

    async with sessions() as db:
        before = [
            (row.day_of_week, row.is_open, row.open_time, row.close_time)
            for row in (await db.execute(select(BusinessHours))).scalars()
        ]
        await db.execute(delete(BusinessHours))
        db.add_all(BusinessHours(day_of_week=day, is_open=True, open_time="08:00", close_time="17:00") for day in range(7))
        await db.commit()

    async def bookings(user_id: int | None = None) -> list[Booking]:
        async with sessions() as db:
            query = select(Booking).where(Booking.user_id == (user_id or state.owner)).order_by(Booking.id)
            return list((await db.execute(query)).scalars())

    async def book(user_id: int, on: date, at: time, service_type: str = LAW) -> str:
        async with sessions() as db:
            number = f"T-{uuid.uuid4().hex[:8]}"
            db.add(
                Booking(
                    user_id=user_id,
                    service_type=service_type,
                    booking_date=on,
                    booking_time=at,
                    queue_number=number,
                    status=BookingStatus.CONFIRMED,
                )
            )
            await db.commit()
            return number

    async def route(user_id: int, *, text: str = "", tap: str = "", event_id: str | None = None):
        """The routers without the handler, for another account or for two events at once."""
        async with sessions() as db:
            user = await db.get(User, user_id)
            event = event_id or uuid.uuid4().hex
            if tap:
                reply = await routing.route_intake_postback(db, user=user, data=tap, event_id=event)
            else:
                reply = await routing.route_intake_text(db, user=user, text=text, event_id=event)
            await db.commit()
            return reply

    state.send, state.tap, state.chat = line_chat.send, line_chat.tap, line_chat
    state.row, state.bookings, state.book, state.route = line_chat.say.row, bookings, book, route
    try:
        yield state
    finally:
        async with sessions() as db:
            await db.execute(delete(Booking).where(Booking.user_id.in_([state.owner, state.stranger])))
            await db.execute(delete(BusinessHours))
            db.add_all(
                BusinessHours(day_of_week=day, is_open=is_open, open_time=opens, close_time=closes)
                for day, is_open, opens, closes in before
            )
            await db.commit()


STEPS = (
    (LAW, "service_type"),
    ("แพ่ง", "service_topic"),
    ("พรุ่งนี้", "booking_date"),
    ("09:00", "booking_time"),
    ("นาย", "prefix"),
    ("สมชาย", "firstname"),
    ("ใจดี", "lastname"),
    ("081-000-0000", "phone_number"),
)


async def _walk(desk, *, until: str | None = None):
    """Answer in order, stopping before the question named by ``until``."""
    sent = await desk.send("จองคิว")
    for text, field in STEPS:
        if field == until:
            break
        sent = await desk.send(text)
        assert not sent.nothing, (text, field)
    return sent


async def _answers(desk) -> dict[str, str]:
    return dict((await desk.row()).answers)


# 1. existing ดูคิว shows owned appointments
@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["ดูคิว", "คิว", "คิวของฉัน", "นัดหมาย", "เช็คคิว"])
async def test_the_lookup_shows_only_owned_appointments(desk, command):
    mine = await desk.book(desk.owner, _on(1), time(9))
    other = await desk.book(desk.stranger, _on(1), time(10))

    sent = await desk.send(command)

    assert mine in sent.visible() and other not in sent.visible()
    _assert_valid_cards(sent)


@pytest.mark.asyncio
async def test_an_empty_lookup_offers_to_book_only_while_booking_is_open(desk):
    assert (await desk.send("คิวของฉัน")).actions() == {"จองคิว": "จองคิว"}

    desk.config = _config(enabled=False)
    closed = await desk.send("คิวของฉัน")

    assert "ไม่พบคิว" in closed.text and "จองคิว" not in closed.visible()


# 2. disabled booking prevents writes
@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [{"enabled": False}, {"service_types": ()}], ids=["switched-off", "no-types"])
async def test_closed_booking_starts_nothing(desk, closed):
    desk.config = _config(**closed)

    sent = await desk.send("จองคิว")

    assert booking.CLOSED_TEXT in sent.text
    assert sent.actions()["คิวของฉัน"] == "คิวของฉัน"
    assert (await desk.send(LAW)).nothing and await desk.bookings() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("act", ["confirm", "stale-tap", "photo", "lookup"])
async def test_closing_midway_ends_the_draft_without_booking(desk, act):
    review = await _walk(desk)
    data = review.actions()[CONFIRM]
    desk.config = _config(enabled=False)

    if act == "confirm":
        text = (await desk.tap(data)).text
    elif act == "stale-tap":
        prefix, draft_id, version, *_ = data.split("|")
        _, text = await desk.route(desk.owner, tap=f"{prefix}|{draft_id}|{int(version) - 1}|cancel|")
    elif act == "photo":
        text = await _photo(desk)
    else:
        text = (await desk.send("สถานะ")).text

    assert booking.CLOSED_MIDWAY_TEXT in text
    assert (await desk.row()).state == "cancelled" and await desk.bookings() == []


# 3. closed date excluded
@pytest.mark.asyncio
async def test_closed_days_are_never_offered(desk):
    desk.config = _config(blackout_dates=frozenset({_on(2)}), advance_days=4)
    async with desk.sessions() as db:
        weekday = (await db.execute(select(BusinessHours).where(BusinessHours.day_of_week == _on(3).weekday()))).scalar_one()
        weekday.is_open = False
        await db.commit()

    sent = await _walk(desk, until="booking_date")

    offered = {data.rsplit("|", 1)[1] for data in sent.actions().values() if "|pick|" in data}
    assert offered - {_on(0).isoformat()} == {_on(1).isoformat(), _on(4).isoformat()}
    for closed in (_on(2), _on(3), _on(5), _on(-1)):
        reply = await desk.send(f"{closed.day}/{closed.month}/{closed.year + 543}")
        assert "ไม่เปิดให้จอง" in reply.text, closed
        forged = _data(reply, thai_day(_on(1).isoformat())).replace(_on(1).isoformat(), closed.isoformat())
        assert booking.CHOICE_GONE_TEXT in (await desk.tap(forged)).text
    assert "booking_date" not in await _answers(desk)


def _data(sent, label: str) -> str:
    """The payload of the button whose label starts with ``label``."""
    return next(data for shown, data in sent.actions().items() if shown.startswith(label))


# 4. full slot offers alternatives
@pytest.mark.asyncio
async def test_a_full_time_is_not_offered_and_others_are(desk):
    desk.config = _config(slot_capacity=1)
    await desk.book(desk.stranger, _on(1), time(9))

    times = await _walk(desk, until="booking_time")
    assert "09:00" not in times.actions() and "10:00" in times.actions()

    typed = await desk.send("9.00 น.")
    assert "เวลา 09:00 น. เต็มแล้ว" in typed.text and "10:00" in typed.actions()
    assert "คำนำหน้า" in (await desk.send("10")).text


@pytest.mark.asyncio
async def test_a_full_day_names_the_next_open_one(desk):
    desk.config = _config(slot_capacity=1, slot_minutes=480)
    await desk.book(desk.stranger, _on(1), time(8))

    days = await _walk(desk, until="booking_date")
    assert not [label for label in days.actions() if label.startswith(thai_day(_on(1).isoformat()))]

    typed = await desk.send("พรุ่งนี้")
    assert "คิวเต็มแล้ว" in typed.text
    assert f"วันว่างถัดไปคือวัน{thai_day(_on(2).isoformat())}" in typed.text


# 5. two users racing for one seat yield one winner
@pytest.mark.asyncio
async def test_two_people_confirming_the_last_seat_make_one_booking(desk):
    desk.config = _config(slot_capacity=1)
    await _walk(desk)
    for text in ("จองคิว", *(answer for answer, _ in STEPS)):
        assert await desk.route(desk.stranger, text=text)

    replies = await asyncio.gather(
        desk.route(desk.owner, text=CONFIRM), desk.route(desk.stranger, text=CONFIRM)
    )

    made = {user: await desk.bookings(user) for user in (desk.owner, desk.stranger)}
    assert sorted(len(rows) for rows in made.values()) == [0, 1]
    assert sorted(["จองคิวสำเร็จ" in reply for reply in replies]) == [False, True]
    loser = next(user for user, rows in made.items() if not rows)
    lost = replies[0] if loser == desk.owner else replies[1]
    assert lost.startswith(booking.FULL_TEXT) and "10:00" in lost and "09:00 น." not in lost

    # Another time finishes it: the contact details were kept.
    review = await desk.route(loser, text="10:00")
    assert "นาย สมชาย ใจดี" in review
    assert "จองคิวสำเร็จ" in await desk.route(loser, text=CONFIRM)
    assert [row.phone_number for row in await desk.bookings(loser)] == ["0810000000"]


# 6. replay returns one queue number
@pytest.mark.asyncio
async def test_one_draft_makes_one_booking_however_often_it_is_confirmed(desk):
    review = await _walk(desk)
    data, event_id = review.actions()[CONFIRM], uuid.uuid4().hex

    first = await asyncio.gather(*(desk.route(desk.owner, tap=data) for _ in range(3)))
    again = [await desk.tap(data), await desk.send(CONFIRM)]
    await desk.route(desk.owner, tap=data, event_id=event_id)
    await desk.route(desk.owner, tap=data, event_id=event_id)

    rows = await desk.bookings()
    assert len(rows) == 1
    replies = [reply for _, reply in first] + [sent.text for sent in again]
    assert len(replies) == 5
    for reply in replies:
        assert "จองคิวสำเร็จ" in reply and rows[0].queue_number in reply


@pytest.mark.asyncio
async def test_a_repeated_confirm_does_not_call_a_cancelled_booking_booked(desk):
    data = (await _walk(desk)).actions()[CONFIRM]
    await desk.tap(data)
    async with desk.sessions() as db:
        row = (await db.execute(select(Booking).where(Booking.user_id == desk.owner))).scalar_one()
        row.status = BookingStatus.CANCELLED
        await db.commit()

    again = await desk.tap(data)

    assert "มีการเปลี่ยนแปลง" in again.text and "สำเร็จ" not in again.visible()


@pytest.mark.asyncio
async def test_the_same_time_cannot_be_booked_twice_by_one_person(desk):
    await _walk(desk)
    await desk.send(CONFIRM)
    await _walk(desk)

    refused = await desk.send(CONFIRM)

    assert booking.DUPLICATE_TEXT in refused.text and len(await desk.bookings()) == 1
    await desk.send("13:00")
    assert "จองคิวสำเร็จ" in (await desk.send(CONFIRM)).text
    assert [row.booking_time for row in await desk.bookings()] == [time(9), time(13)]


# 7. invalid contact reprompts
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "typed", "problem"),
    [
        ("prefix", "ดร.", "ไม่พบตัวเลือก"),
        ("firstname", "ก" * 101, "1 ถึง 100"),
        ("lastname", "ก" * 100, "ยาวเกิน 120"),
        ("phone_number", "12", "เบอร์โทรศัพท์ไม่ถูกต้อง"),
    ],
)
async def test_a_wrong_contact_answer_is_asked_again(desk, field, typed, problem):
    await _walk(desk, until=field)
    if field == "lastname":
        await desk.send("ย้อนกลับ")
        await desk.send("ข" * 30)
    before = await desk.row()

    sent = await desk.send(typed)

    after = await desk.row()
    assert problem in sent.text
    assert (after.version, after.answers) == (before.version, before.answers)
    assert field not in dict(after.answers)


# 8. cancelling the draft keeps appointments
@pytest.mark.asyncio
async def test_cancelling_a_draft_keeps_the_appointments_already_made(desk):
    number = await desk.book(desk.owner, _on(3), time(9))
    await _walk(desk, until="firstname")

    asked = await desk.send("ยกเลิก")
    assert "คิวที่จองสำเร็จแล้วไม่ถูกยกเลิก" in asked.visible()
    kept = await desk.tap(asked.actions()["ทำต่อ"])
    assert "กรุณาพิมพ์ชื่อ" in kept.text
    done = await desk.tap((await desk.send("ยกเลิก")).actions()["ใช่ ยกเลิก"])

    assert booking.CANCELLED_TEXT in done.text
    row = await desk.row()
    assert (row.state, row.answers) == ("cancelled", [])
    assert [(b.queue_number, b.status) for b in await desk.bookings()] == [(number, BookingStatus.CONFIRMED)]


# 9. another account has no access
@pytest.mark.asyncio
async def test_a_button_does_nothing_for_another_account(desk):
    data = (await _walk(desk)).actions()[CONFIRM]

    _, before = await desk.route(desk.stranger, tap=data)
    booked = (await desk.tap(data)).text
    _, after = await desk.route(desk.stranger, tap=data)

    assert "จองคิวสำเร็จ" in booked
    assert before == after == routing.EXPIRED_TEXT
    assert await desk.bookings(desk.stranger) == []


# 10. Thai date matches the staff calendar
@pytest.mark.asyncio
async def test_the_booked_day_is_the_one_shown(desk):
    days = await _walk(desk, until="booking_date")
    label, data = next((label, data) for label, data in days.actions().items() if data.endswith(_on(1).isoformat()))

    times = await desk.tap(data)
    review = await _finish_from_time(desk)
    receipt = await desk.send(CONFIRM)

    (made,) = await desk.bookings()
    shown = label.split(" · ")[0]
    assert made.booking_date == _on(1) and shown == thai_day(made.booking_date.isoformat())
    assert all(shown in sent.text for sent in (times, review, receipt))
    assert made.queue_number.startswith(f"{made.booking_date:%y%m%d}-") and made.queue_number in receipt.text
    async with desk.sessions() as db:
        assert await get_booked_counts(db, LAW, _on(1)) == {time(9): 1}


async def _finish_from_time(desk):
    sent = None
    for text, _ in STEPS[3:]:
        sent = await desk.send(text)
    return sent


# The whole conversation, by tapping.
@pytest.mark.asyncio
async def test_a_booking_can_be_made_by_tapping(desk):
    sent = await desk.send("จองคิว")
    for label in (LAW, "อาญา", thai_day(_on(1).isoformat()), "09:00", "นางสาว"):
        _assert_valid_cards(sent)
        sent = await desk.tap(_data(sent, label))
    await desk.send("สมหญิง")
    sent = await desk.send("ใจดี")
    review = await desk.tap(sent.actions()["ข้าม"])
    _assert_valid_cards(review)
    receipt = await desk.tap(review.actions()[CONFIRM])
    _assert_valid_cards(receipt)

    (made,) = await desk.bookings()
    assert (made.service_type, made.service_topic) == (LAW, "อาญา")
    assert (made.booking_date, made.booking_time) == (_on(1), time(9))
    assert (made.contact_name, made.phone_number, made.note, made.email) == ("นางสาว สมหญิง ใจดี", None, None, None)
    row = await desk.row()
    assert (row.state, row.answers) == ("submitted", [])
    assert made.queue_number in (await desk.send("คิวของฉัน")).visible()


@pytest.mark.asyncio
async def test_the_name_and_phone_can_be_skipped(desk):
    contact = await _walk(desk, until="prefix")
    assert "ประกาศความเป็นส่วนตัว" in contact.visible()
    assert DEFAULT_TEXT in contact.visible() and DEFAULT_TEXT in contact.text
    assert PRIVACY_NOTICE_URL in contact.text

    assert "เบอร์โทรศัพท์" in (await desk.send("ข้าม")).text
    review = await desk.send("ข้าม")
    await desk.send(CONFIRM)

    assert review.text.count("ไม่ระบุ") == 3
    (made,) = await desk.bookings()
    assert (made.contact_name, made.phone_number) == (None, None)


@pytest.mark.asyncio
async def test_the_review_masks_the_phone_and_says_nothing_is_booked_yet(desk):
    review = await _walk(desk)

    assert "0810000000" not in review.visible() and "•••••••000" in review.text
    assert f"คิวจะจองสำเร็จเมื่อกด “{CONFIRM}”" in review.text
    assert await desk.bookings() == []


@pytest.mark.asyncio
async def test_a_type_without_details_goes_straight_to_the_day(desk):
    await desk.send("จองคิว")

    assert "เลือกวันที่" in (await desk.send(MEDIATION)).text


@pytest.mark.asyncio
async def test_the_only_type_is_chosen_already(desk):
    desk.config = _config(service_types=(MEDIATION,))

    assert "เลือกวันที่" in (await desk.send("จองคิว")).text
    assert (await _answers(desk))["service_type"] == MEDIATION


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "typed", "stored"),
    [
        (1, [MEDIATION, "พรุ่งนี้", "11:00"], {"service_type": MEDIATION, "booking_time": "11:00"}),
        (2, ["อาญา"], {"service_topic": "อาญา", "booking_time": "09:00"}),
        (3, ["{day2}", "10:00"], {"booking_time": "10:00"}),
        (4, ["15:00"], {"booking_time": "15:00"}),
        (5, ["นาง", "สมหญิง", "ดีใจ"], {"prefix": "นาง", "firstname": "สมหญิง", "lastname": "ดีใจ"}),
        (6, ["029999999"], {"phone_number": "029999999"}),
        (7, ["ขอที่จอดรถ"], {"note": "ขอที่จอดรถ"}),
        (8, ["a@example.com"], {"email": "a@example.com"}),
    ],
)
async def test_each_review_row_edits_its_own_answer(desk, row, typed, stored):
    desk.config = _config(email_enabled=True)
    review = await _walk(desk)
    kept = {field: value for field, value in (await _answers(desk)).items() if field in {"prefix", "phone_number"}}

    sent = await desk.tap(_edit_button(review, row))
    for text in typed:
        assert "ตรวจสอบการจอง" not in sent.text
        day = _on(2)
        sent = await desk.send(text.replace("{day2}", f"{day.day}/{day.month}"))

    assert "ตรวจสอบการจอง" in sent.text
    assert (await _answers(desk)).items() >= {**kept, **stored}.items()
    assert "จองคิวสำเร็จ" in (await desk.send(CONFIRM)).text


def _edit_button(sent, row: int) -> str:
    """Every row's button has the same label, so find it by its payload."""
    found = []

    def walk(node) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            data = node.get("data", "")
            if isinstance(data, str) and data.endswith(f"|edit|{row}"):
                found.append(data)
            for value in node.values():
                walk(value)

    walk(sent.cards)
    return found[0]


@pytest.mark.asyncio
async def test_the_email_row_follows_the_email_setting(desk):
    assert "อีเมล" not in (await _walk(desk)).visible()

    desk.config = _config(email_enabled=True)
    await desk.send("แก้ไข 8")
    await desk.send("a@example.com")
    desk.config = _config()
    await desk.send(CONFIRM)

    assert [row.email for row in await desk.bookings()] == [None]


@pytest.mark.asyncio
async def test_back_goes_through_the_questions_in_reverse(desk):
    await _walk(desk)

    for prompt in ("เบอร์โทรศัพท์", "นามสกุล", "กรุณาพิมพ์ชื่อ", "คำนำหน้า", "เลือกเวลา", "เลือกวันที่", "เลือกรายละเอียด", "เลือกประเภท"):
        assert prompt in (await desk.send("ย้อนกลับ")).text, prompt


@pytest.mark.asyncio
async def test_a_choice_closed_midway_is_asked_again(desk):
    review = await _walk(desk)
    desk.config = _config(service_topics={LAW: ("ปกครอง",)})
    asked = await desk.tap(review.actions()[CONFIRM])
    assert booking.CHOICE_GONE_TEXT in asked.text and "ปกครอง" in asked.actions()
    assert "ตรวจสอบการจอง" in (await desk.send("ปกครอง")).text

    desk.config = _config(service_types=(MEDIATION,))
    asked = await desk.send(CONFIRM)
    assert booking.CHOICE_GONE_TEXT in asked.text and MEDIATION in asked.actions()
    assert "เลือกวันที่" in (await desk.send(MEDIATION)).text
    assert await desk.bookings() == []


@pytest.mark.asyncio
async def test_a_time_that_closed_before_the_confirm_is_picked_again(desk):
    await _walk(desk)
    desk.config = _config(blackout_dates=frozenset({_on(1)}))

    refused = await desk.send(CONFIRM)

    assert booking.NOT_OPEN_TEXT in refused.text and "เลือกวันที่" in refused.text
    assert "booking_time" not in {field for field, value in (await _answers(desk)).items() if value}
    assert await desk.bookings() == []


# Other services and the rest of the bot.
@pytest.mark.asyncio
async def test_booking_waits_for_an_open_report(desk):
    question = await _fill(desk.chat.say, until="firstname")
    before = await desk.row()

    sent = await desk.send("จองคิว")

    after = await desk.row()
    assert booking.OTHER_OPEN_TEXT in sent.text and sent.text.endswith(str(question))
    assert (after.draft_id, after.version) == (before.draft_id, before.version)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["แจ้งเรื่อง", "เพิ่มรูป", "จองคิว"])
async def test_another_service_waits_for_an_open_booking(desk, command):
    question = await _walk(desk, until="booking_time")
    before = await desk.row()

    sent = await desk.send(command)

    after = await desk.row()
    assert booking.ACTIVE_TEXT in sent.text and sent.text.endswith(question.text)
    assert (after.draft_id, after.version) == (before.draft_id, before.version)


MENU_BUTTONS = ("แจ้งเรื่อง", "ติดตามเรื่อง", "จองคิว", "คิวของฉัน", "คำถามที่พบบ่อย", "ติดต่อเจ้าหน้าที่")


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [*(field for _, field in STEPS), "note", "review", "cancel", "paused"])
async def test_no_menu_button_is_taken_as_an_answer(desk, monkeypatch, step):
    monkeypatch.setattr(handoff_service, "get_configurable_keywords", AsyncMock(return_value=["เจ้าหน้าที่"]))
    monkeypatch.setattr(
        "app.services.message_intake.message_handler.resolve_reply_responses", AsyncMock(return_value=([], None, None))
    )
    await _walk(desk, until=step)
    if step == "note":
        await desk.send("แก้ไข 7")
    elif step == "cancel":
        await desk.send("ยกเลิก")
    elif step == "paused":
        await _pause(desk)
    before = await desk.row()

    for button in MENU_BUTTONS:
        await desk.send(button)
        after = await desk.row()
        assert (after.version, after.state, after.pending_field, after.answers) == (
            before.version,
            before.state,
            before.pending_field,
            before.answers,
        ), button

    assert desk.chat.handoff.await_count == 1


async def _pause(desk) -> None:
    async with desk.sessions() as db:
        await pause_open_draft(db, owner_id=desk.owner, channel="line", now=datetime.now(timezone.utc))
        await db.commit()


@pytest.mark.asyncio
async def test_a_booking_paused_by_staff_goes_on_from_the_same_question(desk):
    await _walk(desk, until="lastname")
    await _pause(desk)

    assert (await desk.send("สวัสดี")).nothing
    assert (await _photo(desk)) is None
    offer = await desk.send("จองคิว")
    resumed = await desk.tap(offer.actions()["ทำต่อ"])

    assert resumed.text.startswith(booking.RESUMED_TEXT) and "นามสกุล" in resumed.text
    assert "เบอร์โทรศัพท์" in (await desk.send("ใจดี")).text


async def _photo(desk) -> str | None:
    async with desk.sessions() as db:
        user = await db.get(User, desk.owner)
        reply = await routing.route_intake_media(
            db, user=user, message_type="image", media_id="synthetic-media", event_id=uuid.uuid4().hex
        )
        await db.commit()
        return reply


@pytest.mark.asyncio
async def test_a_photo_is_not_taken_and_stays_ready_for_a_report(desk):
    await _walk(desk, until="phone_number")
    buffer = supplement.photo_buffer()
    await buffer.add_photo(f"user:{desk.owner}", "synthetic-media")
    before = await desk.row()

    reply = await _photo(desk)

    assert reply.startswith(booking.TEXT_ONLY_TEXT) and "เบอร์โทรศัพท์" in reply
    assert (await desk.row()).version == before.version
    assert await buffer.list_photos(f"user:{desk.owner}") == ["synthetic-media"]
    await buffer.clear(f"user:{desk.owner}")


@pytest.mark.asyncio
async def test_an_old_button_shows_the_current_step(desk):
    old = (await _walk(desk, until="booking_date")).actions()
    await desk.send("พรุ่งนี้")

    sent = await desk.tap(_data(SimpleNamespace(actions=lambda: old), thai_day(_on(2).isoformat())))

    assert sent.text.count(routing.STALE_TEXT) == 1 and "เลือกเวลา" in sent.text
    assert (await _answers(desk))["booking_date"] == _on(1).isoformat()


@pytest.mark.asyncio
async def test_many_times_are_split_into_pages(desk):
    desk.config = _config(slot_minutes=10)
    first = await _walk(desk, until="booking_time")
    second = await desk.tap(first.actions()["ถัดไป"])

    assert "08:00" in first.actions() and "12:00" not in first.actions()
    assert "12:00" in second.actions() and "08:00" not in second.actions()
    assert "หน้า 2/3" in second.text
    _assert_valid_cards(first)
    assert "คำนำหน้า" in (await desk.send("16:50")).text


# After the booking is saved.
@pytest.mark.asyncio
async def test_staff_and_email_hear_of_a_booking_once_and_line_is_not_pushed(desk):
    desk.config = _config(email_enabled=True, line_enabled=True)
    review = await _walk(desk)
    await desk.send("แก้ไข 8")
    review = await desk.send("a@example.com")
    data = review.actions()[CONFIRM]

    await desk.tap(data)
    await desk.tap(data)

    (made,) = await desk.bookings()
    assert desk.telegram.await_count == 1 and made.queue_number in desk.telegram.await_args.args[0]
    assert desk.email.await_count == 1 and desk.email.await_args.args[0] == "a@example.com"
    desk.push.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_alert_leaves_the_booking_and_the_reply(desk, monkeypatch):
    monkeypatch.setattr(booking_notifications, "AsyncSessionLocal", lambda: (_ for _ in ()).throw(OSError("down")))
    await _walk(desk)

    assert "จองคิวสำเร็จ" in (await desk.send(CONFIRM)).text
    assert len(await desk.bookings()) == 1


# Switched off, or in a shared chat, the older behaviour stays.
@pytest.mark.asyncio
async def test_switched_off_the_command_still_lists_appointments(desk, monkeypatch):
    await desk.book(desk.owner, _on(1), time(9))
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", False)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", "")

    sent = await desk.send("จองคิว")

    assert sent.flex == [("คิวนัดหมายของคุณ", build_booking_list(await desk.bookings()))]
    assert (await desk.send(CONFIRM)).nothing


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["group", "room"])
async def test_a_group_can_neither_start_nor_confirm_a_booking(desk, source):
    assert (await desk.send("จองคิว", source=source)).nothing
    data = (await _walk(desk)).actions()[CONFIRM]

    assert (await desk.send(CONFIRM, source=source)).nothing
    assert (await desk.tap(data, source=source)).nothing
    assert await desk.bookings() == []
