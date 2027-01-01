"""Book an appointment in the LINE chat.

A booking draft reuses the intake draft row: a marker answer sets it apart from a report.
Seats, opening hours and queue numbers all come from the booking service the web page uses,
and a time shown here is not held until the citizen confirms.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.booking import Booking
from app.schemas.booking import BookingCreate
from app.services import booking_notifications, booking_service, booking_settings
from app.services.booking_service import (
    MAX_UPCOMING_BOOKINGS,
    BookingConfig,
    BookingError,
    DuplicateBookingError,
    SlotFullError,
    TooManyBookingsError,
)
from app.services.chat_intake import booking_cards as cards
from app.services.chat_intake.booking_cards import CONFIRM_COMMAND, LIST_COMMAND, START_COMMAND
from app.services.chat_intake.booking_steps import (
    TITLES,
    Choice,
    current_question,
    first_unanswered,
    held_answers,
    is_bookable,
    is_choice,
    is_free_text,
    label_of,
    load_choices,
    question_after,
    question_before,
    read_answer,
    review_fields,
)
from app.services.chat_intake.cards import (
    BACK_COMMAND,
    CANCEL_COMMAND,
    CONTINUE_COMMAND,
    EDIT_PATTERN,
    ENTRY_COMMANDS,
    FAQ_BUTTON,
    NO_COMMANDS,
    RESUME_COMMAND,
    STAFF_BUTTON,
    YES_COMMANDS,
    IntakeReply,
    is_add_command,
    token_of,
    with_lead,
)
from app.services.chat_intake.other_handlers import OtherHandlers
from app.services.chat_intake.questions import NEXT_PAGE, PREVIOUS_PAGE, SKIP, turned_page
from app.services.chat_intake.storage import Apply, create_draft, draft_applier
from app.services.chat_intake.transitions import (
    BOOKING_MARKER,
    CONFIRM_CANCEL,
    AskField,
    CancelDraft,
    DraftSnapshot,
    DraftState,
    RecordAnswer,
    ResumeIntake,
    SubmitDraft,
    merge_answer,
)
from app.services.consent_text import load_consent

_RESUME_COMMANDS = frozenset({RESUME_COMMAND, CONTINUE_COMMAND})

STARTED_TEXT = f"เริ่มจองคิวค่ะ พิมพ์ “{CANCEL_COMMAND}” ได้ทุกเมื่อค่ะ"
CLOSED_TEXT = "ขณะนี้ปิดรับจองคิวค่ะ"
CLOSED_MIDWAY_TEXT = "ขณะนี้ปิดรับจองคิวแล้ว จึงยกเลิกการจองที่กรอกค้างไว้ค่ะ"
CANCELLED_TEXT = f"ยกเลิกการจองที่กรอกค้างไว้แล้วค่ะ คิวที่จองสำเร็จแล้วยังอยู่ พิมพ์ “{LIST_COMMAND}” เพื่อดูค่ะ"
ACTIVE_TEXT = f"กำลังจองคิวค้างอยู่ค่ะ พิมพ์ “{CANCEL_COMMAND}” หากต้องการทำรายการอื่นค่ะ"
OTHER_OPEN_TEXT = f"มีรายการที่ทำค้างอยู่ค่ะ หากต้องการจองคิว พิมพ์ “{CANCEL_COMMAND}” ก่อน แล้วพิมพ์ “{START_COMMAND}” ค่ะ"
RESUMED_TEXT = "กลับมาที่การจองคิวแล้วค่ะ"
TEXT_ONLY_TEXT = "การจองคิวไม่ใช้รูปหรือไฟล์ค่ะ สิ่งที่ส่งมาไม่ได้แนบกับการจองค่ะ"
CHOICE_GONE_TEXT = "ตัวเลือกที่เลือกไว้ปิดรับจองแล้ว กรุณาเลือกใหม่ค่ะ"
FULL_TEXT = "เวลาที่เลือกเพิ่งเต็มค่ะ กรุณาเลือกเวลาอื่น ข้อมูลผู้จองยังอยู่ค่ะ"
DUPLICATE_TEXT = f"ท่านจองเวลานี้ไว้แล้วค่ะ พิมพ์ “{LIST_COMMAND}” เพื่อดูคิว หรือเลือกเวลาอื่นค่ะ"
TOO_MANY_TEXT = f"จองหลายคิวติดกันค่ะ กรุณารอสักครู่ แล้วกด “{CONFIRM_COMMAND}” อีกครั้งค่ะ"
LIMIT_TEXT = (
    f"ท่านมีคิวล่วงหน้าครบ {MAX_UPCOMING_BOOKINGS} คิวแล้ว จึงจองเพิ่มไม่ได้ค่ะ "
    "หากต้องการยกเลิกคิวเดิม กรุณาติดต่อเจ้าหน้าที่ค่ะ"
)
NOT_OPEN_TEXT = "เวลาที่เลือกไม่เปิดให้จองแล้วค่ะ กรุณาเลือกเวลาอื่น ข้อมูลผู้จองยังอยู่ค่ะ"


def is_booking(draft: DraftSnapshot) -> bool:
    return BOOKING_MARKER in draft.answers


async def is_open(db: AsyncSession) -> bool:
    return is_bookable(await booking_settings.load_booking_config(db))


def _held(draft: DraftSnapshot, config: BookingConfig) -> dict[str, str]:
    return held_answers(dict(draft.answers), config)


async def start(
    db: AsyncSession, *, owner_id: int, channel: str, now: datetime, idle_timeout: timedelta, event_id: str
) -> str:
    """The booking command with no open draft. "" means a redelivery or a lost race."""
    config = await booking_settings.load_booking_config(db)
    if not is_bookable(config):
        return cards.not_open(CLOSED_TEXT)
    if await booking_service.has_reached_booking_limit(db, owner_id):
        return cards.not_open(LIMIT_TEXT)
    only = (("service_type", config.service_types[0]),) if len(config.service_types) == 1 else ()
    draft = await create_draft(
        db,
        owner_id=owner_id,
        channel=channel,
        draft_id=uuid4().hex,
        now=now,
        idle_timeout=idle_timeout,
        event_id=event_id,
        state=DraftState.COLLECTING,
        answers=(BOOKING_MARKER, *only),
    )
    return with_lead(STARTED_TEXT, await render(db, draft)) if draft else ""


async def render(
    db: AsyncSession, draft: DraftSnapshot, config: BookingConfig | None = None, choices: list[Choice] | None = None
) -> IntakeReply:
    """Whatever the draft is waiting on. Call ``close_if_refused`` first.

    ``choices`` are the ones already read for the question ``config`` leads to.
    """
    token = token_of(draft)
    if draft.pending_field == CONFIRM_CANCEL:
        return cards.confirm_cancel(token)
    if draft.state is DraftState.PAUSED:
        return cards.resume_offer(token)
    config = config or await booking_settings.load_booking_config(db)
    held = _held(draft, config)
    field, page = current_question(draft, held, config)
    if field is None:
        return cards.review(token, held, config)
    if choices is None:
        choices = await load_choices(db, field, held, config) if is_choice(field) else []
    notice = (await load_consent(db)).text if field == "prefix" else ""
    reply = cards.question(token, field, held, choices, page, notice)
    was_dropped = field in ("service_type", "service_topic") and field in dict(draft.answers) and field not in held
    return with_lead(CHOICE_GONE_TEXT, reply) if was_dropped else reply


async def close_if_refused(
    db: AsyncSession, draft: DraftSnapshot, *, now: datetime, event_id: str
) -> IntakeReply | str | None:
    """Drop the draft once staff close booking. None means booking is still open."""
    if await is_open(db):
        return None
    apply = draft_applier(db, draft, now=now, event_id=event_id)
    return cards.not_open(CLOSED_MIDWAY_TEXT) if await apply(CancelDraft(confirmed=True)) else ""


async def why_not_now(db: AsyncSession) -> str:
    """What to say to the booking command while another draft is open."""
    return OTHER_OPEN_TEXT if await is_open(db) else CLOSED_TEXT


async def on_media(db: AsyncSession, draft: DraftSnapshot, *, now: datetime, event_id: str) -> str | None:
    """A photo, sticker or file. It stays available for a report started later."""
    if draft.state is DraftState.PAUSED:
        return None
    closed = await close_if_refused(db, draft, now=now, event_id=event_id)
    return with_lead(TEXT_ONLY_TEXT, await render(db, draft)) if closed is None else closed


async def read_tap(db: AsyncSession, draft: DraftSnapshot, command: str, arg: str) -> tuple[str, str] | None:
    """(the text it stands for, what the citizen chose) for a pick or edit button."""
    config = await booking_settings.load_booking_config(db)
    held = _held(draft, config)
    if command == "edit":
        rows = review_fields(held, config)
        if not (len(arg) <= 2 and arg.isdecimal() and 1 <= int(arg) <= len(rows)):
            return None
        return f"แก้ไข {arg}", f"แก้ไข {TITLES[rows[int(arg) - 1]]}"
    field, _ = current_question(draft, held, config)
    if field is None or not is_choice(field):
        return None
    try:
        return arg, label_of(field, arg)
    except ValueError:
        return None


async def handle(
    db: AsyncSession,
    draft: DraftSnapshot,
    text: str,
    *,
    now: datetime,
    event_id: str,
    others: OtherHandlers,
    picked: str | None = None,
) -> str | None:
    """One text or tap while a booking draft is open. None leaves it to other handlers."""
    apply = draft_applier(db, draft, now=now, event_id=event_id)
    if picked is None:
        if draft.pending_field == CONFIRM_CANCEL and text in YES_COMMANDS:
            return IntakeReply(CANCELLED_TEXT) if await apply(CancelDraft(confirmed=True)) else ""
        if not await _is_for_booking(draft, text, others):
            return None
    if (closed := await close_if_refused(db, draft, now=now, event_id=event_id)) is not None:
        return closed

    config = await booking_settings.load_booking_config(db)
    held = _held(draft, config)
    if picked is not None:
        return await _pick(db, draft, picked, held, config, apply)
    if _starts_something(text):
        return with_lead(ACTIVE_TEXT, await render(db, draft, config))
    if text == CANCEL_COMMAND:
        return await _show(db, await apply(AskField(CONFIRM_CANCEL)))
    complete = first_unanswered(held, config) is None
    if draft.pending_field == CONFIRM_CANCEL and text in NO_COMMANDS:
        return await _show(db, await apply(AskField(None, complete=complete)))
    if draft.state is DraftState.PAUSED:
        resumed = await apply(ResumeIntake(agent_released=True, confirmed=True, complete=complete))
        return await _show(db, resumed, lead=RESUMED_TEXT)
    if draft.pending_field == CONFIRM_CANCEL:
        return await render(db, draft, config)
    if text == CONFIRM_COMMAND:
        return await _confirm(db, draft, held, config, apply, now)
    return await _answer(db, draft, text, held, config, apply, others)


def _starts_something(text: str) -> bool:
    return text in ENTRY_COMMANDS or text == START_COMMAND or is_add_command(text)


async def _is_for_booking(draft: DraftSnapshot, text: str, others: OtherHandlers) -> bool:
    """Whether this draft answers a typed text at all."""
    if text in (STAFF_BUTTON, FAQ_BUTTON):
        return False
    if _starts_something(text) or text == CANCEL_COMMAND:
        return True
    cancelling = draft.pending_field == CONFIRM_CANCEL
    if cancelling and text in NO_COMMANDS:
        return True
    if draft.state is DraftState.PAUSED:
        return text in _RESUME_COMMANDS
    if text in others.reserved or await others.is_staff_word(text):
        return False
    # A yes/no question must not trap a request for staff.
    return not (cancelling and await others.asks_for_staff(text))


async def _show(db: AsyncSession, draft: DraftSnapshot | None, *, lead: str = "") -> str:
    if draft is None:
        return ""
    reply = await render(db, draft)
    return with_lead(lead, reply) if lead else reply


async def _answer(
    db: AsyncSession,
    draft: DraftSnapshot,
    text: str,
    held: dict[str, str],
    config: BookingConfig,
    apply: Apply,
    others: OtherHandlers,
) -> str | None:
    """Handle typed text while the draft is being filled in or reviewed."""
    field, page = current_question(draft, held, config)
    if text == BACK_COMMAND:
        previous = question_before(field, held, config)
        return await _show(db, await apply(AskField(previous, complete=previous is None)))
    if field is None:
        return await _edit(db, draft, text, held, config, apply)
    if is_choice(field) and text in (NEXT_PAGE, PREVIOUS_PAGE):
        return await _show(db, await apply(AskField(turned_page(field, page, text))))
    # Names can collide with bot keywords; only the note is long enough to be a command instead.
    if field == "note" and await others.is_bot_command(text):
        return None

    if text == SKIP and field in ("firstname", "lastname"):
        field = "prefix"  # The name is skipped as a whole.
    choices = await load_choices(db, field, held, config) if is_choice(field) else []
    reading = await read_answer(db, field, text, held, choices)
    if reading.value is not None:
        return await _record(db, draft, field, reading.value, config, apply)
    # Not an answer: a request for staff or a bot command still gets through.
    if not is_free_text(field) and (await others.asks_for_staff(text) or await others.is_bot_command(text)):
        return None
    if reading.matches:
        return cards.close_matches(token_of(draft), field, reading.problem, reading.matches)
    return with_lead(reading.problem, await render(db, draft, config, choices))


async def _pick(
    db: AsyncSession, draft: DraftSnapshot, picked: str, held: dict[str, str], config: BookingConfig, apply: Apply
) -> str | None:
    """Record a tapped choice while it is still offered."""
    field, _ = current_question(draft, held, config)
    if field is None:
        return None
    choices = await load_choices(db, field, held, config) if is_choice(field) else []
    if not any(choice.value == picked and choice.is_open for choice in choices):
        return with_lead(CHOICE_GONE_TEXT, await render(db, draft, config, choices))
    return await _record(db, draft, field, picked, config, apply)


async def _record(
    db: AsyncSession, draft: DraftSnapshot, field: str, value: str, config: BookingConfig, apply: Apply
) -> str:
    merged = held_answers(dict(merge_answer(draft.answers, field, value)), config)
    following = question_after(field, merged, config)
    return await _show(db, await apply(RecordAnswer(field, value, next_field=following, complete=following is None)))


async def _edit(
    db: AsyncSession, draft: DraftSnapshot, text: str, held: dict[str, str], config: BookingConfig, apply: Apply
) -> str | None:
    """Text on the review: a row to change, or nothing this draft answers."""
    edit = EDIT_PATTERN.fullmatch(text)
    rows = review_fields(held, config)
    if edit and 1 <= int(edit.group(1)) <= len(rows):
        return await _show(db, await apply(AskField(rows[int(edit.group(1)) - 1])))
    return await render(db, draft, config) if edit or text == "แก้ไข" else None


def _request(draft: DraftSnapshot, held: dict[str, str], config: BookingConfig) -> BookingCreate:
    name = {field: held[field] for field in ("prefix", "firstname", "lastname")} if held["prefix"] else {}
    return BookingCreate(
        service_type=held["service_type"],
        service_topic=held.get("service_topic"),
        booking_date=held["booking_date"],
        booking_time=held["booking_time"],
        phone_number=held["phone_number"] or None,
        note=held.get("note") or None,
        email=(held.get("email") or None) if config.email_enabled else None,
        # One draft makes one booking, however many times its button is pressed.
        idempotency_key=draft.draft_id,
        **name,
    )


async def _confirm(
    db: AsyncSession,
    draft: DraftSnapshot,
    held: dict[str, str],
    config: BookingConfig,
    apply: Apply,
    now: datetime,
) -> str:
    """Book what the review shows, or show what is still missing."""
    if current_question(draft, held, config)[0] is not None:
        return await render(db, draft, config)
    if draft.state is not DraftState.REVIEW or draft.pending_field is not None:
        # Staff removed the question being edited, so this review was never confirmed as shown.
        return await _show(db, await apply(AskField(None, complete=True)))
    if await _has_booked_too_often(db, int(draft.owner_key), now):
        return with_lead(TOO_MANY_TEXT, await render(db, draft, config))
    return await _book(db, draft, held, config, apply)


async def _has_booked_too_often(db: AsyncSession, owner_id: int, now: datetime) -> bool:
    """The web page's submit limit, counted per citizen because a chat has no address."""
    since = now - timedelta(seconds=settings.LIFF_SUBMIT_RATE_WINDOW)
    query = select(func.count()).select_from(Booking).where(Booking.user_id == owner_id, Booking.created_at > since)
    return (await db.execute(query)).scalar_one() >= settings.LIFF_SUBMIT_RATE_LIMIT


async def _book(
    db: AsyncSession, draft: DraftSnapshot, held: dict[str, str], config: BookingConfig, apply: Apply
) -> str:
    """Close the draft and book the seat together. A refusal leaves the draft open."""
    wanted = _request(draft, held, config)
    day_hours = await booking_service.load_day_hours(db, wanted.booking_date.weekday())
    try:
        async with db.begin_nested():
            if not await apply(SubmitDraft(confirmed=True)):
                return ""
            booking = await booking_service.create_booking(
                db,
                user_id=int(draft.owner_key),
                **wanted.model_dump(exclude={"prefix", "firstname", "lastname"}),
                config=config,
                day_hours=day_hours,
            )
    except TooManyBookingsError:
        return with_lead(LIMIT_TEXT, await render(db, draft, config))
    except BookingError as refused:
        return await _pick_again(db, held, config, apply, refused)
    return cards.receipt(booking, partial(booking_notifications.notify_chat_booking, booking.id))


async def _pick_again(
    db: AsyncSession, held: dict[str, str], config: BookingConfig, apply: Apply, refused: BookingError
) -> str:
    """Forget only the time, and ask for another on the same day while it has any."""
    lead = {SlotFullError: FULL_TEXT, DuplicateBookingError: DUPLICATE_TEXT}.get(type(refused), NOT_OPEN_TEXT)
    left = [choice for choice in await load_choices(db, "booking_time", held, config) if choice.is_open]
    target = "booking_time" if left else "booking_date"
    return await _show(db, await apply(RecordAnswer("booking_time", "", next_field=target)), lead=lead)


async def saved_receipt(db: AsyncSession, *, owner_id: int, draft_id: str) -> IntakeReply | None:
    """The receipt for a draft that already booked."""
    query = select(Booking).where(Booking.user_id == owner_id, Booking.idempotency_key == draft_id)
    booking = (await db.execute(query)).scalar_one_or_none()
    return cards.receipt(booking) if booking else None
