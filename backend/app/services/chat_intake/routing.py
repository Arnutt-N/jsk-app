"""Route exact LINE text commands to the intake draft, behind a default-off switch."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.user import User
from app.services.chat_intake.questions import (
    FIELDS,
    NEXT_PAGE,
    PREVIOUS_PAGE,
    current_question,
    first_unanswered,
    full_description,
    is_choice,
    is_free_text,
    parse_answer,
    question_text,
    review_text,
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
) -> str | None:
    """Handle one citizen text. Caller owns commit.

    Returns None when the message is not for intake, "" when intake consumed it
    without a reply (redelivery or lost race), otherwise the reply text.
    ``reserved`` and ``handoff_keywords`` stay with their own handlers.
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
        return NOTICE_TEXT if created else ""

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

    if text in _ENTRY_COMMANDS:
        return CONTINUE_TEXT if draft.state in {DraftState.NOTICE, DraftState.PAUSED} else ACTIVE_TEXT

    if draft.pending_field == CONFIRM_CANCEL:
        if text in _YES_COMMANDS:
            return CANCELLED_TEXT if await apply(CancelDraft(confirmed=True)) else ""
        if text in _NO_COMMANDS:
            complete = first_unanswered(dict(draft.answers)) is None
            kept = await apply(AskField(None, complete=complete))
            if not kept:
                return ""
            return CONTINUE_TEXT if kept.state is DraftState.PAUSED else await _ask(db, kept)
        if draft.state is not DraftState.PAUSED:
            # A yes/no question must not trap a request for staff or a lookup.
            if text in reserved or _asks_for_staff(text, await _keywords(handoff_keywords)):
                return None
            return CONFIRM_CANCEL_TEXT
        if text not in (_START_COMMAND, _CANCEL_COMMAND):
            return None

    if text == _CANCEL_COMMAND:
        if draft.state is DraftState.NOTICE:
            return CANCELLED_TEXT if await apply(CancelDraft(confirmed=True)) else ""
        return CONFIRM_CANCEL_TEXT if await apply(AskField(CONFIRM_CANCEL)) else ""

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
        return f"{opening}\n\n{await _ask(db, started)}" if started else ""

    if text in reserved:
        return None
    return await _answer(db, draft, text, apply, handoff_keywords)


async def _keywords(load: Callable[[], Awaitable[list[str]]] | None) -> list[str]:
    return await load() if load else []


def _asks_for_staff(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    return any(keyword in lowered for keyword in keywords)


async def _ask(db: AsyncSession, draft: DraftSnapshot) -> str:
    """The question the draft is waiting on, or the review when none is left."""
    field, page = current_question(draft)
    answers = dict(draft.answers)
    if field is None:
        return await review_text(db, answers)
    return await question_text(db, field, answers, page)


async def _answer(
    db: AsyncSession,
    draft: DraftSnapshot,
    text: str,
    apply: Callable[[TransitionAction], Awaitable[DraftSnapshot | None]],
    handoff_keywords: Callable[[], Awaitable[list[str]]] | None,
) -> str | None:
    """Handle text while a draft is being filled in or reviewed."""
    keywords = await _keywords(handoff_keywords)
    if text.lower() in keywords:
        return None
    field, page = current_question(draft)
    answers = dict(draft.answers)

    async def move(target: str | None) -> str:
        moved = await apply(AskField(target))
        return await _ask(db, moved) if moved else ""

    if text == _BACK_COMMAND:
        index = len(FIELDS) if field is None else FIELDS.index(field)
        if index == 0:
            return await question_text(db, FIELDS[0], answers, page)
        return await move(FIELDS[index - 1])

    if field is None:
        edit = _EDIT_COMMAND.fullmatch(text)
        if edit and 1 <= int(edit.group(1)) <= len(FIELDS):
            return await move(FIELDS[int(edit.group(1)) - 1])
        if edit or text == "แก้ไข":
            return await review_text(db, answers)
        details = _DETAILS_COMMAND.fullmatch(text)
        if details:
            return full_description(answers, int(details.group(1) or 1))
        if text == _SUBMIT_COMMAND:
            return NOT_YET_TEXT
        return None

    if is_choice(field) and text in (NEXT_PAGE, PREVIOUS_PAGE):
        return await move(f"{field}@{max(page + (1 if text == NEXT_PAGE else -1), 0)}")

    value, problem = await parse_answer(db, field, text, answers)
    if value is None:
        # Not an answer: a sentence asking for staff still reaches the handoff.
        if not is_free_text(field) and _asks_for_staff(text, keywords):
            return None
        return problem
    merged = dict(merge_answer(draft.answers, field, value))
    next_field = first_unanswered(merged)
    recorded = await apply(RecordAnswer(field, value, next_field=next_field, complete=next_field is None))
    return await _ask(db, recorded) if recorded else ""


async def pause_intake_for_staff(db: AsyncSession, *, user: User) -> None:
    """Park an open draft when staff take over the chat. Caller owns commit."""
    if settings.LINE_CHAT_INTAKE_ENABLED:
        await pause_open_draft(db, owner_id=user.id, channel=_CHANNEL, now=_utcnow())
