"""Route exact LINE text commands to the intake draft, behind a default-off switch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.user import User
from app.services.chat_intake.storage import create_draft, load_draft, pause_open_draft, transition_draft
from app.services.chat_intake.transitions import (
    AcknowledgeNotice,
    CancelDraft,
    DraftState,
    ResumeIntake,
)

_CHANNEL = "line"
_IDLE_TIMEOUT = timedelta(hours=24)
_ENTRY_COMMANDS = frozenset({"แจ้งเรื่อง", "แจ้งเรื่องใหม่"})
_START_COMMAND = "เริ่มแจ้งเรื่อง"
_CANCEL_COMMAND = "ยกเลิก"

# Provisional copy: the service owner still has to approve the privacy wording
# before LINE_CHAT_INTAKE_ENABLED is switched on anywhere citizens can reach.
NOTICE_TEXT = (
    "ก่อนเริ่มแจ้งเรื่อง ระบบจะใช้บัญชี LINE ของท่านเพื่อบันทึกคำตอบ "
    "พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อดำเนินการต่อ หรือ “ยกเลิก”"
)
STARTED_TEXT = "เริ่มบันทึกเรื่องแล้ว พิมพ์ “ยกเลิก” ได้ทุกเมื่อ"
RESUMED_TEXT = "กลับมาที่เรื่องเดิมแล้ว"
CANCELLED_TEXT = "ยกเลิกเรื่องที่กรอกค้างไว้แล้ว"
ACTIVE_TEXT = "มีเรื่องที่กรอกค้างอยู่ พิมพ์ “ยกเลิก” หากต้องการเริ่มใหม่"
CONTINUE_TEXT = "มีเรื่องที่กรอกค้างอยู่ พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อทำต่อ หรือ “ยกเลิก” เพื่อเริ่มใหม่"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_routable(user: User, event_id: str | None) -> bool:
    return bool(settings.LINE_CHAT_INTAKE_ENABLED and event_id and user.line_user_id_hash)


async def route_intake_text(
    db: AsyncSession, *, user: User, text: str, event_id: str | None
) -> str | None:
    """Handle one citizen text. Caller owns commit.

    Returns None when the message is not for intake, "" when intake consumed it
    without a reply (redelivery or lost race), otherwise the reply text.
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

    if text in _ENTRY_COMMANDS:
        return CONTINUE_TEXT if draft.state in {DraftState.NOTICE, DraftState.PAUSED} else ACTIVE_TEXT
    if text == _CANCEL_COMMAND:
        action, reply_text = CancelDraft(confirmed=True), CANCELLED_TEXT
    elif text == _START_COMMAND and draft.state is DraftState.NOTICE:
        action, reply_text = AcknowledgeNotice(), STARTED_TEXT
    elif text == _START_COMMAND and draft.state is DraftState.PAUSED:
        action, reply_text = ResumeIntake(agent_released=True, confirmed=True), RESUMED_TEXT
    else:
        return None
    applied = await transition_draft(
        db,
        owner_id=user.id,
        channel=_CHANNEL,
        draft_id=draft.draft_id,
        expected_version=draft.version,
        action=action,
        now=now,
        event_id=event_id,
    )
    return reply_text if applied else ""


async def pause_intake_for_staff(db: AsyncSession, *, user: User) -> None:
    """Park an open draft when staff take over the chat. Caller owns commit."""
    if settings.LINE_CHAT_INTAKE_ENABLED:
        await pause_open_draft(db, owner_id=user.id, channel=_CHANNEL, now=_utcnow())
