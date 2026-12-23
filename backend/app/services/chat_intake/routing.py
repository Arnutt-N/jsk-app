"""Route exact LINE text commands to the intake draft, behind a default-off switch."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.user import User
from app.services.chat_intake.cards import (
    POSTBACK_PREFIX,
    Button,
    IntakeReply,
    Token,
    bubble,
    edit_row,
    paragraph,
    quick_reply,
    with_lead,
)
from app.services.chat_intake.questions import (
    FIELDS,
    NEXT_PAGE,
    PAGE_SIZE,
    PREVIOUS_PAGE,
    SKIP,
    current_question,
    first_unanswered,
    full_description,
    heading,
    is_choice,
    is_free_text,
    load_choices,
    parse_answer,
    question_text,
    review_rows,
    review_text,
    search_choices,
    short_value,
    title_of,
)
from app.services.chat_intake.storage import create_draft, load_draft, pause_open_draft, transition_draft
from app.services.chat_intake.transitions import (
    CONFIRM_CANCEL,
    AcknowledgeNotice,
    AskField,
    CancelDraft,
    DraftSnapshot,
    DraftState,
    RecordAnswer,
    ResumeIntake,
    TransitionAction,
    merge_answer,
)

_CHANNEL = "line"
_IDLE_TIMEOUT = timedelta(hours=24)
_ENTRY_COMMANDS = frozenset({"แจ้งเรื่อง", "แจ้งเรื่องใหม่"})
_START_COMMAND = "เริ่มแจ้งเรื่อง"
_CANCEL_COMMAND = "ยกเลิก"
_BACK_COMMAND = "ย้อนกลับ"
_SUBMIT_COMMAND = "ยืนยันส่งเรื่อง"
_YES_COMMANDS = frozenset({"ใช่", "ยืนยันยกเลิก"})
_NO_COMMANDS = frozenset({"ไม่", "ทำต่อ"})
_EDIT_COMMAND = re.compile(r"แก้ไข\s*([0-9]{1,2})")
_POSTBACK_COMMANDS = {
    "start": _START_COMMAND,
    "cancel": _CANCEL_COMMAND,
    "yes": "ใช่",
    "no": "ไม่",
    "back": _BACK_COMMAND,
    "next": NEXT_PAGE,
    "prev": PREVIOUS_PAGE,
    "skip": SKIP,
    "summary": "แก้ไข",
}
EXPIRED_TEXT = "ปุ่มนี้หมดอายุแล้ว พิมพ์ “แจ้งเรื่อง” เพื่อเริ่มใหม่"
STALE_TEXT = "ปุ่มนี้เป็นของข้อความก่อนหน้า นี่คือขั้นตอนปัจจุบัน"
GONE_TEXT = "ตัวเลือกนี้ปิดแล้ว กรุณาเลือกใหม่"
_DETAILS_COMMAND = re.compile(r"ดูรายละเอียด(?:\s*([0-9]{1,2}))?")

# Provisional copy: the service owner still has to approve the privacy wording
# before LINE_CHAT_INTAKE_ENABLED is switched on anywhere citizens can reach.
NOTICE_TEXT = (
    "ก่อนเริ่มแจ้งเรื่อง ระบบจะใช้บัญชี LINE ของท่านเพื่อบันทึกคำตอบ "
    "พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อดำเนินการต่อ หรือ “ยกเลิก”"
)
STARTED_TEXT = "เริ่มบันทึกเรื่องแล้ว พิมพ์ “ยกเลิก” ได้ทุกเมื่อ"
CONFIRM_CANCEL_TEXT = "ยืนยันยกเลิกเรื่องนี้และลบคำตอบทั้งหมดหรือไม่ พิมพ์ “ใช่” หรือ “ไม่”"
NOT_YET_TEXT = "ขณะนี้ยังส่งเรื่องผ่านแชทไม่ได้ กรุณาใช้แบบฟอร์มแจ้งเรื่อง"
RESUMED_TEXT = "กลับมาที่เรื่องเดิมแล้ว"
CANCELLED_TEXT = "ยกเลิกเรื่องที่กรอกค้างไว้แล้ว"
ACTIVE_TEXT = "มีเรื่องที่กรอกค้างอยู่ พิมพ์ “ยกเลิก” หากต้องการเริ่มใหม่"
CONTINUE_TEXT = "มีเรื่องที่กรอกค้างอยู่ พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อทำต่อ หรือ “ยกเลิก” เพื่อเริ่มใหม่"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_routable(user: User, event_id: str | None) -> bool:
    return bool(settings.LINE_CHAT_INTAKE_ENABLED and event_id and user.line_user_id_hash)


async def route_intake_text(
    db: AsyncSession,
    *,
    user: User,
    text: str,
    event_id: str | None,
    reserved: frozenset[str] = frozenset(),
    handoff_keywords: Callable[[], Awaitable[list[str]]] | None = None,
    is_command: Callable[[str], Awaitable[bool]] | None = None,
) -> str | None:
    """Handle one citizen text. Caller owns commit.

    Returns None when the message is not for intake, "" when intake consumed it
    without a reply (redelivery or lost race), otherwise the reply.
    ``reserved``, ``handoff_keywords`` and ``is_command`` stay with their own handlers.
    """
    if not _is_routable(user, event_id):
        return None
    now = _utcnow()
    draft = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)

    if draft is None:
        if text not in _ENTRY_COMMANDS:
            return None
        created = await create_draft(
            db,
            owner_id=user.id,
            channel=_CHANNEL,
            draft_id=uuid4().hex,
            now=now,
            idle_timeout=_IDLE_TIMEOUT,
            event_id=event_id,
        )
        return _consent(created) if created else ""

    return await _handle(
        db,
        user,
        draft,
        text,
        now=now,
        event_id=event_id,
        reserved=reserved,
        handoff_keywords=handoff_keywords,
        is_command=is_command,
    )


async def route_intake_postback(
    db: AsyncSession, *, user: User, data: str, event_id: str | None
) -> tuple[str, str] | None:
    """Handle one button tap. Returns (what the citizen chose, reply), or None to ignore."""
    if not _is_routable(user, event_id) or (user.chat_mode and user.chat_mode.value == "HUMAN"):
        return None
    parts = data.removeprefix(POSTBACK_PREFIX).split("|", 3)
    if len(parts) != 4:
        return None
    draft_id, version, command, arg = parts
    now = _utcnow()
    draft = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)
    if draft is None or draft.draft_id != draft_id:
        return "กดปุ่มเดิม", IntakeReply(EXPIRED_TEXT)
    if str(draft.version) != version:
        return "กดปุ่มเดิม", with_lead(STALE_TEXT, await _current(db, draft))

    picked = None
    if command == "pick":
        field, _ = current_question(draft)
        # Resuming an edit leaves a complete draft in review with a question pending.
        asking = draft.state in {DraftState.COLLECTING, DraftState.REVIEW} and draft.pending_field != CONFIRM_CANCEL
        offered = asking and field is not None and is_choice(field)
        labels = dict(await load_choices(db, field, dict(draft.answers))) if offered else {}
        if arg not in labels:
            return "กดปุ่มเดิม", with_lead(GONE_TEXT, await _current(db, draft))
        picked, said = arg, labels[arg]
        text = said
    elif command == "edit" and len(arg) <= 2 and arg.isdecimal() and 1 <= int(arg) <= len(FIELDS):
        text, said = f"แก้ไข {arg}", f"แก้ไข {title_of(FIELDS[int(arg) - 1])}"
    elif command == "details" and arg.isdecimal():
        text = said = f"ดูรายละเอียด {arg[:2]}"
    elif command in _POSTBACK_COMMANDS:
        text = said = _POSTBACK_COMMANDS[command]
    else:
        return None
    reply = await _handle(db, user, draft, text, now=now, event_id=event_id, picked=picked)
    return (said, reply) if reply else None


async def _handle(
    db: AsyncSession,
    user: User,
    draft: DraftSnapshot,
    text: str,
    *,
    now: datetime,
    event_id: str,
    reserved: frozenset[str] = frozenset(),
    handoff_keywords: Callable[[], Awaitable[list[str]]] | None = None,
    is_command: Callable[[str], Awaitable[bool]] | None = None,
    picked: str | None = None,
) -> str | None:
    async def apply(action: TransitionAction) -> DraftSnapshot | None:
        return await transition_draft(
            db,
            owner_id=user.id,
            channel=_CHANNEL,
            draft_id=draft.draft_id,
            expected_version=draft.version,
            action=action,
            now=now,
            event_id=event_id,
        )

    # A tapped choice is an answer even when its label reads like a command.
    if picked is not None:
        return await _answer(db, draft, text, apply, None, None, picked)

    if text in _ENTRY_COMMANDS:
        if draft.state is DraftState.NOTICE:
            return _consent(draft, CONTINUE_TEXT)
        if draft.state is DraftState.PAUSED:
            return _resume_offer(draft)
        return with_lead(ACTIVE_TEXT, await _ask(db, draft))

    if draft.pending_field == CONFIRM_CANCEL:
        if text in _YES_COMMANDS:
            return IntakeReply(CANCELLED_TEXT) if await apply(CancelDraft(confirmed=True)) else ""
        if text in _NO_COMMANDS:
            complete = first_unanswered(dict(draft.answers)) is None
            kept = await apply(AskField(None, complete=complete))
            if not kept:
                return ""
            return _resume_offer(kept) if kept.state is DraftState.PAUSED else await _ask(db, kept)
        if draft.state is not DraftState.PAUSED:
            # A yes/no question must not trap a request for staff or a lookup.
            if text in reserved or _asks_for_staff(text, await _keywords(handoff_keywords)):
                return None
            return _confirm_cancel(draft)
        if text not in (_START_COMMAND, _CANCEL_COMMAND):
            return None

    if text == _CANCEL_COMMAND:
        if draft.state is DraftState.NOTICE:
            return IntakeReply(CANCELLED_TEXT) if await apply(CancelDraft(confirmed=True)) else ""
        asked = await apply(AskField(CONFIRM_CANCEL))
        return _confirm_cancel(asked) if asked else ""

    if draft.state in {DraftState.NOTICE, DraftState.PAUSED}:
        if text != _START_COMMAND:
            return None
        if draft.state is DraftState.NOTICE:
            action, opening = AcknowledgeNotice(), STARTED_TEXT
        else:
            complete = first_unanswered(dict(draft.answers)) is None
            action = ResumeIntake(agent_released=True, confirmed=True, complete=complete)
            opening = RESUMED_TEXT
        started = await apply(action)
        return with_lead(opening, await _ask(db, started)) if started else ""

    if text in reserved:
        return None
    return await _answer(db, draft, text, apply, handoff_keywords, is_command, picked)


def _token(draft: DraftSnapshot) -> Token:
    return Token(draft.draft_id, draft.version)


def _consent(draft: DraftSnapshot, text: str | None = None) -> IntakeReply:
    token = _token(draft)
    card = bubble(
        token,
        "แจ้งเรื่อง",
        "ก่อนเริ่ม",
        body=[paragraph("ระบบจะใช้บัญชี LINE ของท่านเพื่อบันทึกคำตอบ")],
        buttons=[Button("เริ่มแจ้งเรื่อง", "start", style="primary"), Button("ยกเลิก", "cancel")],
    )
    return IntakeReply(text or NOTICE_TEXT, bubble=card, alt="แจ้งเรื่อง")


def _resume_offer(draft: DraftSnapshot) -> IntakeReply:
    card = bubble(
        _token(draft),
        "มีเรื่องที่ทำค้างไว้",
        "ต้องการทำต่อหรือไม่",
        buttons=[Button("ทำต่อ", "start", style="primary"), Button("ยกเลิกเรื่อง", "cancel")],
    )
    return IntakeReply(CONTINUE_TEXT, bubble=card, alt="มีเรื่องที่ทำค้างไว้")


def _confirm_cancel(draft: DraftSnapshot) -> IntakeReply:
    card = bubble(
        _token(draft),
        "ยกเลิกเรื่องนี้?",
        "คำตอบจะถูกลบ",
        buttons=[Button("ทำต่อ", "no", style="primary"), Button("ใช่ ยกเลิก", "yes", style="danger")],
    )
    return IntakeReply(CONFIRM_CANCEL_TEXT, bubble=card, alt="ยืนยันยกเลิกเรื่อง")


async def _current(db: AsyncSession, draft: DraftSnapshot) -> str:
    """Redraw whatever the draft is waiting on."""
    if draft.pending_field == CONFIRM_CANCEL:
        return _confirm_cancel(draft)
    if draft.state is DraftState.NOTICE:
        return _consent(draft)
    if draft.state is DraftState.PAUSED:
        return _resume_offer(draft)
    return await _ask(db, draft)


async def _keywords(load: Callable[[], Awaitable[list[str]]] | None) -> list[str]:
    return await load() if load else []


def _asks_for_staff(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    return any(keyword in lowered for keyword in keywords)


def _nav(field: str | None) -> list[Button]:
    back = [] if field == FIELDS[0] else [Button("ย้อนกลับ", "back")]
    return [*back, Button("ยกเลิก", "cancel")]


def _choice_card(
    token: Token, field: str, shown: list[tuple[str, str]], subtitle: str | None = None
) -> dict:
    title, position = heading(field)
    return bubble(
        token,
        title,
        subtitle or position,
        buttons=[Button(label, "pick", value) for value, label in shown],
    )


async def _ask(db: AsyncSession, draft: DraftSnapshot) -> IntakeReply:
    """The question the draft is waiting on, or the review when none is left."""
    field, page = current_question(draft)
    answers = dict(draft.answers)
    token = _token(draft)
    if field is None:
        return await _review(db, token, answers)
    choices = await load_choices(db, field, answers) if is_choice(field) else []
    text = await question_text(db, field, answers, page, choices)
    buttons = _nav(field)
    if field == "email":
        buttons.insert(0, Button(SKIP, "skip"))
    if not choices:
        return IntakeReply(text, quick=quick_reply(token, *buttons))
    if field == "prefix":
        picks = [Button(label, "pick", value) for value, label in choices]
        return IntakeReply(text, quick=quick_reply(token, *picks, *buttons))
    pages = (len(choices) - 1) // PAGE_SIZE + 1
    start = page % pages * PAGE_SIZE
    if pages > 1:
        buttons = [Button(PREVIOUS_PAGE, "prev"), Button(NEXT_PAGE, "next"), *buttons]
    title, position = heading(field)
    if pages > 1:
        position = f"{position} · หน้า {page % pages + 1}/{pages} · พิมพ์ชื่อเพื่อค้นหา"
    card = _choice_card(token, field, choices[start : start + PAGE_SIZE], position)
    return IntakeReply(text, bubble=card, alt=title, quick=quick_reply(token, *buttons))


async def _review(db: AsyncSession, token: Token, answers: dict[str, str]) -> IntakeReply:
    # The submit button arrives with submission itself; a dead button helps no one.
    rows = await review_rows(db, answers)
    card = bubble(
        token,
        "ตรวจสอบข้อมูล",
        "ยังส่งเรื่องผ่านแชทไม่ได้",
        body=[
            edit_row(token, number, title, short_value(value))
            for number, title, value in rows
        ],
        buttons=[Button("ดูรายละเอียด", "details", "1"), Button("ยกเลิก", "cancel", style="link")],
        rows=True,
    )
    return IntakeReply(review_text(rows), bubble=card, alt="ตรวจสอบข้อมูล")


async def _answer(
    db: AsyncSession,
    draft: DraftSnapshot,
    text: str,
    apply: Callable[[TransitionAction], Awaitable[DraftSnapshot | None]],
    handoff_keywords: Callable[[], Awaitable[list[str]]] | None,
    is_command: Callable[[str], Awaitable[bool]] | None,
    picked: str | None,
) -> str | None:
    """Handle text while a draft is being filled in or reviewed."""
    keywords = [] if picked is not None else await _keywords(handoff_keywords)
    if text.lower() in keywords:
        return None
    field, page = current_question(draft)
    answers = dict(draft.answers)

    async def move(target: str | None) -> str:
        moved = await apply(AskField(target))
        return await _ask(db, moved) if moved else ""

    async def bot_command() -> bool:
        return picked is None and is_command is not None and await is_command(text)

    if picked is None and text == _BACK_COMMAND:
        index = len(FIELDS) if field is None else FIELDS.index(field)
        if index == 0:
            return await _ask(db, draft)
        return await move(FIELDS[index - 1])

    if field is None:
        edit = _EDIT_COMMAND.fullmatch(text)
        if edit and 1 <= int(edit.group(1)) <= len(FIELDS):
            return await move(FIELDS[int(edit.group(1)) - 1])
        if edit or text == "แก้ไข":
            return await _ask(db, draft)
        details = _DETAILS_COMMAND.fullmatch(text)
        if details:
            page = int(details.group(1) or 1)
            buttons = [Button("กลับหน้าสรุป", "summary")]
            if full_description(answers, page + 1) != full_description(answers, page):
                buttons.insert(0, Button("อ่านต่อ", "details", str(page + 1)))
            return IntakeReply(full_description(answers, page), quick=quick_reply(_token(draft), *buttons))
        if text == _SUBMIT_COMMAND:
            return IntakeReply(NOT_YET_TEXT)
        return None

    if picked is None and is_choice(field) and text in (NEXT_PAGE, PREVIOUS_PAGE):
        return await move(f"{field}@{max(page + (1 if text == NEXT_PAGE else -1), 0)}")

    token = _token(draft)
    # Names can collide with bot keywords; only the long description may be a command.
    if picked is None and field == "description" and await bot_command():
        return None
    choices = await load_choices(db, field, answers) if picked is None and is_choice(field) else []
    value, problem = (picked, "") if picked is not None else await parse_answer(db, field, text, answers, choices)
    if value is None:
        # Not an answer: a request for staff or a bot command still gets through.
        if not is_free_text(field) and (_asks_for_staff(text, keywords) or await bot_command()):
            return None
        if is_choice(field):
            matches = search_choices(choices, text)
            if matches:
                card = _choice_card(token, field, [(v, label) for _, v, label in matches], "ผลการค้นหา")
                return IntakeReply(problem, bubble=card, alt="ผลการค้นหา", quick=quick_reply(token, *_nav(field)))
        return IntakeReply(problem, quick=quick_reply(token, *_nav(field)))
    merged = dict(merge_answer(draft.answers, field, value))
    next_field = first_unanswered(merged)
    recorded = await apply(RecordAnswer(field, value, next_field=next_field, complete=next_field is None))
    return await _ask(db, recorded) if recorded else ""


async def pause_intake_for_staff(db: AsyncSession, *, user: User) -> None:
    """Park an open draft when staff take over the chat. Caller owns commit."""
    if settings.LINE_CHAT_INTAKE_ENABLED:
        await pause_open_draft(db, owner_id=user.id, channel=_CHANNEL, now=_utcnow())
