"""Add photos to a request the citizen already submitted.

A supplement draft reuses the intake draft row: its answers name the target
request and the new photos. It never asks an intake question.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import partial
from uuid import uuid4

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.service_request import RequestStatus, ServiceRequest
from app.models.user import User
from app.services import staff_alerts
from app.services.chat_intake.cards import (
    CANCEL_COMMAND,
    ENTRY_COMMANDS,
    REMOVE_PHOTO_COMMAND,
    RESUME_COMMAND,
    Button,
    IntakeReply,
    Token,
    bubble,
    message_quick_reply,
    paragraph,
    photo_quick_reply,
    with_lead,
)
from app.services.chat_intake.storage import (
    MAX_PHOTOS,
    create_draft,
    load_draft,
    photo_ids,
    transition_draft,
)
from app.services.chat_intake.submission import (
    CONSENT_CHANGED_TEXT,
    consent_to_show,
    shown_version,
    stored_images,
    submitted_request,
)
from app.services.chat_intake.transitions import (
    AskField,
    CancelDraft,
    DraftSnapshot,
    DraftState,
    RecordAnswer,
    ResumeIntake,
    SubmitDraft,
    TransitionAction,
)
from app.services.consent_text import load_consent
from app.services.service_request_intake import media_attachment

TARGET_FIELD = "supplement_target"
CLOSED_STATUSES = (RequestStatus.COMPLETED, RequestStatus.REJECTED)
ADD_COMMAND = "เพิ่มรูป"
CONFIRM_COMMAND = "ยืนยันเพิ่มรูป"
ADD_PATTERN = re.compile(rf"{ADD_COMMAND}(?: #?([0-9]{{1,9}}))?")
_LIST_LIMIT = 5

_STAFF_HINT = "หากต้องการความช่วยเหลือ พิมพ์ “ติดต่อเจ้าหน้าที่” ค่ะ"
NONE_TEXT = f"ไม่มีเรื่องที่เพิ่มรูปได้ในขณะนี้ค่ะ {_STAFF_HINT}"
NOT_FOUND_TEXT = f"ไม่พบเรื่องที่เพิ่มรูปได้ค่ะ {_STAFF_HINT}"
CLOSED_TEXT = f"เรื่องนี้ปิดแล้ว จึงเพิ่มรูปไม่ได้ค่ะ {_STAFF_HINT}"
NO_ROOM_TEXT = f"เรื่องนี้มีรูปแนบครบ {MAX_PHOTOS} รูปแล้วค่ะ {_STAFF_HINT}"
EXCESS_TEXT = f"เรื่องหนึ่งแนบได้รวมไม่เกิน {MAX_PHOTOS} รูป รูปล่าสุดไม่ได้ถูกแนบค่ะ"
LEFT_OUT_TEXT = f"เรื่องหนึ่งแนบได้รวมไม่เกิน {MAX_PHOTOS} รูป รูปที่ส่งก่อนหน้าบางรูปไม่ได้ถูกแนบค่ะ"
OVER_TEXT = "รูปรวมเกินจำนวนที่แนบได้ค่ะ พิมพ์ “ลบรูปล่าสุด” แล้วยืนยันอีกครั้งค่ะ"
EMPTY_TEXT = "ยังไม่มีรูป กรุณาส่งรูปก่อนยืนยันค่ะ"
GONE_TEXT = "รูปบางรูปใช้ไม่ได้แล้ว ระบบเอาออกให้ กรุณาตรวจสอบอีกครั้งค่ะ"
ACTIVE_TEXT = "มีการเพิ่มรูปที่ค้างอยู่ค่ะ พิมพ์ “ยกเลิก” หากต้องการทำรายการอื่นค่ะ"
RESUMED_TEXT = "กลับมาที่การเพิ่มรูปแล้วค่ะ"
CANCELLED_TEXT = "ยกเลิกการเพิ่มรูปแล้วค่ะ"
NOT_ATTACHED_TEXT = "รูปนี้ยังไม่ได้แนบ"


def photo_buffer():
    # Imported late: the message_intake package imports this package.
    from app.services.message_intake.pre_intake_photo_buffer import pre_intake_photo_buffer

    return pre_intake_photo_buffer


def target_of(draft: DraftSnapshot) -> int | None:
    value = dict(draft.answers).get(TARGET_FIELD)
    return int(value) if value else None


def is_add_command(text: str) -> bool:
    return ADD_PATTERN.fullmatch(text) is not None


def _file_count():
    files = ServiceRequest.attachments
    return case((func.jsonb_typeof(files) == "array", func.jsonb_array_length(files)), else_=0)


async def _owned(db: AsyncSession, owner_id: int, request_id: int, *, lock: bool = False) -> ServiceRequest | None:
    query = select(ServiceRequest).where(ServiceRequest.id == request_id, ServiceRequest.user_id == owner_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one_or_none()


def _refusal(request: ServiceRequest | None) -> str | None:
    """Why this request takes no more photos, or None when it does."""
    if request is None:
        return NOT_FOUND_TEXT
    if request.status in CLOSED_STATUSES:
        return CLOSED_TEXT
    if len(request.attachments or []) >= MAX_PHOTOS:
        return NO_ROOM_TEXT
    return None


def accepts_photos(request: ServiceRequest) -> bool:
    return _refusal(request) is None


async def room(db: AsyncSession, draft: DraftSnapshot) -> int:
    """How many new photos the target can still take."""
    request = await _owned(db, int(draft.owner_key), target_of(draft))
    return 0 if _refusal(request) else MAX_PHOTOS - len(request.attachments or [])


async def _close(
    apply: Callable[[TransitionAction], Awaitable[DraftSnapshot | None]], owner_key: str, refusal: str
) -> IntakeReply | str:
    """Drop a draft whose request takes no more photos and say why."""
    if not await apply(CancelDraft(confirmed=True)):
        return ""
    await photo_buffer().clear(f"user:{owner_key}")
    return IntakeReply(refusal)


def _applier(
    db: AsyncSession, draft: DraftSnapshot, *, now: datetime, event_id: str
) -> Callable[[TransitionAction], Awaitable[DraftSnapshot | None]]:
    async def apply(action: TransitionAction) -> DraftSnapshot | None:
        return await transition_draft(
            db,
            owner_id=int(draft.owner_key),
            channel=draft.channel,
            draft_id=draft.draft_id,
            expected_version=draft.version,
            action=action,
            now=now,
            event_id=event_id,
        )

    return apply


async def close_if_refused(
    db: AsyncSession, draft: DraftSnapshot, *, now: datetime, event_id: str
) -> IntakeReply | str | None:
    """Call before showing the draft's screen. None means the request still takes photos."""
    refusal = _refusal(await _owned(db, int(draft.owner_key), target_of(draft)))
    if refusal is None:
        return None
    return await _close(_applier(db, draft, now=now, event_id=event_id), draft.owner_key, refusal)


async def _offer_targets(db: AsyncSession, owner_id: int) -> IntakeReply:
    query = (
        select(ServiceRequest.id, ServiceRequest.topic_category)
        .where(
            ServiceRequest.user_id == owner_id,
            ServiceRequest.status.not_in(CLOSED_STATUSES),
            _file_count() < MAX_PHOTOS,
        )
        .order_by(ServiceRequest.id.desc())
        .limit(_LIST_LIMIT)
    )
    rows = (await db.execute(query)).all()
    if not rows:
        return IntakeReply(NONE_TEXT)
    labels = [(f"#{row.id} {row.topic_category or ''}".strip(), f"{ADD_COMMAND} {row.id}") for row in rows]
    return IntakeReply(
        "\n".join(["เลือกเรื่องที่ต้องการเพิ่มรูปค่ะ", *(label for label, _ in labels)]),
        quick=message_quick_reply(*((label[:20], command) for label, command in labels)),
    )


async def start(
    db: AsyncSession,
    *,
    user: User,
    text: str,
    channel: str,
    now: datetime,
    idle_timeout: timedelta,
    event_id: str,
) -> str:
    """An add command with no open draft. "" means a redelivery or a lost race."""
    named = ADD_PATTERN.fullmatch(text).group(1)
    if named is None:
        return await _offer_targets(db, user.id)
    request = await _owned(db, user.id, int(named))
    if refusal := _refusal(request):
        return IntakeReply(refusal)
    buffered = await photo_buffer().list_photos(f"user:{user.id}")
    kept = buffered[: MAX_PHOTOS - len(request.attachments or [])]
    left_out = await photo_buffer().has_left_out(f"user:{user.id}")
    draft = await create_draft(
        db,
        owner_id=user.id,
        channel=channel,
        draft_id=uuid4().hex,
        now=now,
        idle_timeout=idle_timeout,
        event_id=event_id,
        review_answers=((TARGET_FIELD, str(request.id)), ("media_ids", ",".join(kept))),
    )
    if draft is None:
        return ""
    await photo_buffer().clear(f"user:{user.id}")
    reply = await render(db, draft)
    return with_lead(LEFT_OUT_TEXT, reply) if left_out or len(buffered) > len(kept) else reply


async def render(db: AsyncSession, draft: DraftSnapshot) -> IntakeReply:
    request_id = target_of(draft)
    count = len(photo_ids(dict(draft.answers)))
    consent = []
    if count and draft.state is not DraftState.PAUSED:
        text, draft = await consent_to_show(db, draft)
        consent = [text]
    token = Token(draft.draft_id, draft.version)
    title = f"เพิ่มรูปในเรื่อง #{request_id}"
    cancel = Button(CANCEL_COMMAND, "cancel", style="link")
    if draft.state is DraftState.PAUSED:
        card = bubble(
            token,
            title,
            "มีรายการที่ทำค้างไว้ค่ะ",
            buttons=[Button("ทำต่อ", "start", style="primary"), cancel],
        )
        text = f"{title} ค้างอยู่ค่ะ พิมพ์ “{RESUME_COMMAND}” เพื่อทำต่อ หรือ “{CANCEL_COMMAND}” ค่ะ"
        return IntakeReply(text, bubble=card, alt=title)

    free = await room(db, draft)
    buttons = [cancel]
    if count:
        buttons = [
            Button(CONFIRM_COMMAND, "attach", style="primary"),
            Button(REMOVE_PHOTO_COMMAND, "remove", style="link"),
            cancel,
        ]
    summary = f"รูปใหม่ {count} รูป เพิ่มได้สูงสุด {free} รูปค่ะ"
    ask = (
        f"พิมพ์ “{CONFIRM_COMMAND}” เพื่อบันทึก หรือ “{CANCEL_COMMAND}” ค่ะ"
        if count
        else f"ส่งรูปได้เลย หรือพิมพ์ “{CANCEL_COMMAND}” ค่ะ"
    )
    return IntakeReply(
        "\n".join([title, summary, *consent, ask]),
        bubble=bubble(token, title, summary, body=[paragraph(line) for line in consent], buttons=buttons),
        alt=title,
        quick=photo_quick_reply() if count < free else (),
    )


async def _added_to(db: AsyncSession, owner_id: int, draft_id: str) -> int | None:
    """The request a supplement draft added its photos to."""
    query = select(ServiceRequest.id).where(
        ServiceRequest.user_id == owner_id,
        ServiceRequest.details.contains({"supplements": [{"draft_id": draft_id}]}),
    )
    return (await db.execute(query)).scalar_one_or_none()


async def saved_receipt(db: AsyncSession, *, owner_id: int, draft_id: str) -> IntakeReply | None:
    """The receipt for a draft that already added its photos."""
    request_id = await _added_to(db, owner_id, draft_id)
    return None if request_id is None else _receipt(request_id)


async def after_confirm(db: AsyncSession, *, owner_id: int, draft_id: str) -> IntakeReply | None:
    """For a photo that arrived after its draft was confirmed."""
    sent = await submitted_request(db, owner_id=owner_id, draft_id=draft_id)
    request_id = sent.id if sent else await _added_to(db, owner_id, draft_id)
    if request_id is None:
        return None
    if refusal := _refusal(await _owned(db, owner_id, request_id)):
        return IntakeReply(f"{NOT_ATTACHED_TEXT}ค่ะ\n{refusal}")
    command = f"{ADD_COMMAND} {request_id}"
    return IntakeReply(
        f"{NOT_ATTACHED_TEXT}กับเรื่อง #{request_id} ค่ะ พิมพ์ “{command}” เพื่อแนบค่ะ",
        quick=message_quick_reply((ADD_COMMAND, command)),
    )


def _receipt(request_id: int, after_commit: Callable[[], Awaitable[None]] | None = None) -> IntakeReply:
    return IntakeReply(
        f"เพิ่มรูปในเรื่อง #{request_id} แล้วค่ะ\nพิมพ์ “ติดตาม” เพื่อดูสถานะค่ะ",
        quick=message_quick_reply(("ติดตามสถานะ", "ติดตาม")),
        after_commit=after_commit,
    )


async def handle(
    db: AsyncSession, draft: DraftSnapshot, text: str, *, now: datetime, event_id: str
) -> str | None:
    """One text while a supplement draft is open. None leaves it to other handlers."""
    apply = _applier(db, draft, now=now, event_id=event_id)

    if text == CANCEL_COMMAND:
        if not await apply(CancelDraft(confirmed=True)):
            return ""
        await photo_buffer().clear(f"user:{draft.owner_key}")
        return IntakeReply(CANCELLED_TEXT)

    paused = draft.state is DraftState.PAUSED
    if text == CONFIRM_COMMAND and not paused:
        # Checks the target itself, under a row lock.
        return await _attach(db, draft, apply, now=now)
    restated = text in ENTRY_COMMANDS or is_add_command(text)
    if not restated and text != (RESUME_COMMAND if paused else REMOVE_PHOTO_COMMAND):
        return None
    if (closed := await close_if_refused(db, draft, now=now, event_id=event_id)) is not None:
        return closed

    if paused:
        if text == RESUME_COMMAND:
            resumed = await apply(ResumeIntake(agent_released=True, confirmed=True, complete=True))
            return with_lead(RESUMED_TEXT, await render(db, resumed)) if resumed else ""
        return await render(db, draft)

    if text == REMOVE_PHOTO_COMMAND:
        remaining = ",".join(photo_ids(dict(draft.answers))[:-1])
        removed = await apply(RecordAnswer("media_ids", remaining, complete=True))
        return await render(db, removed) if removed else ""
    reply = await render(db, draft)
    return reply if text == f"{ADD_COMMAND} {target_of(draft)}" else with_lead(ACTIVE_TEXT, reply)


async def _attach(
    db: AsyncSession,
    draft: DraftSnapshot,
    apply: Callable[[TransitionAction], Awaitable[DraftSnapshot | None]],
    *,
    now: datetime,
) -> str:
    """Append the draft's photos to its request and close the draft in one transaction."""
    owner_id = int(draft.owner_key)
    media_ids = photo_ids(dict(draft.answers))
    request = await _owned(db, owner_id, target_of(draft), lock=True)
    # Waiting for the lock may have let another confirm close this draft.
    current = await load_draft(db, owner_id=owner_id, channel=draft.channel, now=now)
    if current is None or (current.draft_id, current.version) != (draft.draft_id, draft.version):
        return ""
    if refusal := _refusal(request):
        return await _close(apply, draft.owner_key, refusal)
    if not media_ids:
        return with_lead(EMPTY_TEXT, await render(db, draft))
    existing = request.attachments or []
    if len(existing) + len(media_ids) > MAX_PHOTOS:
        return with_lead(OVER_TEXT, await render(db, draft))
    names = await stored_images(db, media_ids)
    if len(names) != len(media_ids):
        kept = ",".join(media_id for media_id in media_ids if media_id in names)
        moved = await apply(RecordAnswer("media_ids", kept, complete=True))
        return with_lead(GONE_TEXT, await render(db, moved)) if moved else ""
    if shown_version(draft) != (await load_consent(db)).version:
        moved = await apply(AskField(None, complete=True))
        return with_lead(CONSENT_CHANGED_TEXT, await render(db, moved)) if moved else ""
    if not await apply(SubmitDraft(confirmed=True)):
        return ""
    request.attachments = [*existing, *(media_attachment(media_id, names[media_id]) for media_id in media_ids)]
    details = request.details or {}
    at = now.isoformat()
    entry = {
        "draft_id": draft.draft_id,
        "at": at,
        "channel": draft.channel,
        "media_ids": media_ids,
        "consent": {"version": shown_version(draft), "action": CONFIRM_COMMAND, "at": at, "channel": draft.channel},
    }
    request.details = {**details, "supplements": [*details.get("supplements", []), entry]}
    await db.flush()
    return _receipt(request.id, partial(staff_alerts.notify_request_supplement, request.id, len(media_ids)))
