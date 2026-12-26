"""Route exact LINE text commands to the intake draft, behind a default-off switch."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.services.chat_intake import supplement
from app.services.chat_intake.access import intake_open_for
from app.services.chat_intake.cards import (
    CANCEL_COMMAND,
    ENTRY_COMMANDS,
    FAQ_BUTTON,
    POSTBACK_PREFIX,
    REMOVE_PHOTO_COMMAND,
    RESUME_COMMAND,
    STAFF_BUTTON,
    Button,
    IntakeReply,
    LinkButton,
    Token,
    bubble,
    edit_row,
    message_quick_reply,
    paragraph,
    photo_quick_reply,
    quick_reply,
    with_lead,
)
from app.services.chat_intake.contract import ChatIntakeValidationError
from app.services.chat_intake.questions import (
    DONE,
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
from app.services.chat_intake.storage import (
    MAX_PHOTOS,
    append_photo,
    claim_notice,
    create_draft,
    load_draft,
    pause_open_draft,
    photo_ids,
    recently_expired,
    recently_submitted_draft_id,
    transition_draft,
)
from app.services.chat_intake.submission import (
    CONSENT_CHANGED_TEXT,
    SUBMIT_COMMAND,
    consent_to_show,
    shown_version,
    submit_draft,
    submitted_request,
    surviving_photos,
)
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
from app.services.consent_text import load_consent
from app.services.line_service import MAX_LINE_MEDIA_BYTES

_CHANNEL = "line"
_IDLE_TIMEOUT = timedelta(hours=24)
_BACK_COMMAND = "ย้อนกลับ"
_TRACK_COMMAND = "ติดตาม"
_YES_COMMANDS = frozenset({"ใช่", "ยืนยันยกเลิก"})
_NO_COMMANDS = frozenset({"ไม่", "ทำต่อ"})
_EDIT_COMMAND = re.compile(r"แก้ไข\s*([0-9]{1,2})")
_POSTBACK_COMMANDS = {
    "start": RESUME_COMMAND,
    "cancel": CANCEL_COMMAND,
    "yes": "ใช่",
    "no": "ไม่",
    "back": _BACK_COMMAND,
    "next": NEXT_PAGE,
    "prev": PREVIOUS_PAGE,
    "skip": SKIP,
    "summary": "แก้ไข",
    "done": DONE,
    "remove": REMOVE_PHOTO_COMMAND,
    "submit": SUBMIT_COMMAND,
    "attach": supplement.CONFIRM_COMMAND,
}
# Read however they are spelled. Answers to one step ("ข้าม", "ใช่", "เสร็จแล้ว") stay out:
# the reader runs before the draft is known, so it could rewrite what a citizen answers.
COMMANDS = ENTRY_COMMANDS | {RESUME_COMMAND, CANCEL_COMMAND, SUBMIT_COMMAND, STAFF_BUTTON, supplement.CONFIRM_COMMAND}
NUMBERED_COMMANDS = (supplement.ADD_PATTERN, _EDIT_COMMAND)
_USE_ONE = re.compile(r"ใช้รูปที่ ([1-3])")
USE_PHOTOS_TEXT = "พบรูปที่ส่งก่อนเริ่มค่ะ พิมพ์ “ใช้ทั้งหมด” หรือ “ไม่ใช้” ค่ะ"
ONLY_PHOTOS_TEXT = "รองรับเฉพาะรูปภาพค่ะ"
PHOTO_FAILED_TEXT = "รับรูปไม่สำเร็จ กรุณาส่งใหม่ค่ะ"
PHOTOS_FULL_TEXT = "แนบได้ไม่เกิน 3 รูปค่ะ พิมพ์ “ลบรูปล่าสุด” ก่อนจึงเพิ่มใหม่ได้ค่ะ"
PHOTO_TOO_LARGE_TEXT = (
    f"รูปมีขนาดใหญ่เกินไป (สูงสุด {MAX_LINE_MEDIA_BYTES // (1024 * 1024)} MB) กรุณาส่งรูปที่เล็กลงค่ะ"
)
PAUSED_PHOTO_TEXT = "รูปนี้ยังไม่ได้แนบ กรุณากด “ทำต่อ” ก่อน แล้วส่งรูปอีกครั้งค่ะ"
EXPIRED_PHOTO_TEXT = (
    "รายการที่ทำค้างไว้หมดอายุแล้ว รูปนี้ไม่ได้ถูกแนบ "
    "พิมพ์ “แจ้งเรื่อง” หรือ “เพิ่มรูป” เพื่อเริ่มใหม่ แล้วส่งรูปอีกครั้งค่ะ"
)
EARLY_DROPPED_TEXT = "ท่านส่งรูปมาเกิน 3 รูป ระบบเก็บไว้เฉพาะ 3 รูปล่าสุดค่ะ"
EXPIRED_TEXT = "ปุ่มนี้หมดอายุแล้วค่ะ พิมพ์ “แจ้งเรื่อง” เพื่อเริ่มใหม่ค่ะ"
STALE_TEXT = "ปุ่มนี้เป็นของข้อความก่อนหน้า นี่คือขั้นตอนปัจจุบันค่ะ"
GONE_TEXT = "ตัวเลือกนี้ปิดแล้ว กรุณาเลือกใหม่ค่ะ"
_DETAILS_COMMAND = re.compile(r"ดูรายละเอียด(?:\s*([0-9]{1,2}))?")

PRIVACY_NOTICE_URL = "https://www.moj.go.th/th/view/qjyfq3tjg63cq4y3niwbxe17"
NOTICE_TEXT = (
    "ก่อนเริ่มแจ้งเรื่อง/คำขอรับบริการ ระบบจะใช้บัญชี LINE ของท่านเพื่อบันทึกคำตอบค่ะ "
    f"อ่านประกาศความเป็นส่วนตัวได้ที่ {PRIVACY_NOTICE_URL} "
    "พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อดำเนินการต่อ หรือ “ยกเลิก” ค่ะ"
)
STARTED_TEXT = "เริ่มบันทึกเรื่องแล้วค่ะ พิมพ์ “ยกเลิก” ได้ทุกเมื่อค่ะ"
CONFIRM_CANCEL_TEXT = "ยืนยันยกเลิกเรื่องนี้และลบคำตอบทั้งหมดหรือไม่คะ พิมพ์ “ใช่” หรือ “ไม่” ค่ะ"
UNAVAILABLE_TEXT = "ข้อนี้ใช้ไม่ได้แล้ว กรุณาเลือกใหม่ค่ะ"
PHOTOS_GONE_TEXT = "รูปบางรูปใช้ไม่ได้แล้ว ระบบเอาออกให้ กรุณาตรวจสอบอีกครั้งค่ะ"
RESUMED_TEXT = "กลับมาที่เรื่องเดิมแล้วค่ะ"
PHOTOS_TO_DRAFT_TEXT = "รูปที่ส่งตอนนี้จะแนบกับเรื่องที่กำลังกรอกอยู่ค่ะ"
CANCELLED_TEXT = "ยกเลิกเรื่องที่กรอกค้างไว้แล้วค่ะ"
ACTIVE_TEXT = "มีเรื่องที่กรอกค้างอยู่ค่ะ พิมพ์ “ยกเลิก” หากต้องการเริ่มใหม่ค่ะ"
CONTINUE_TEXT = "มีเรื่องที่กรอกค้างอยู่ค่ะ พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อทำต่อ หรือ “ยกเลิก” เพื่อเริ่มใหม่ค่ะ"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _is_routable(db: AsyncSession, user: User, event_id: str | None) -> bool:
    return bool(event_id) and await intake_open_for(db, user.line_user_id_hash)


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
    if not await _is_routable(db, user, event_id):
        return None
    now = _utcnow()
    draft = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)

    if draft is None:
        if text == SUBMIT_COMMAND:
            # The first confirm saved, but its reply may never have arrived.
            done = await recently_submitted_draft_id(db, owner_id=user.id, channel=_CHANNEL, now=now)
            return await _saved_receipt(db, user, done) if done else None
        if text == supplement.CONFIRM_COMMAND:
            done = await recently_submitted_draft_id(db, owner_id=user.id, channel=_CHANNEL, now=now)
            return await supplement.saved_receipt(db, owner_id=user.id, draft_id=done) if done else None
        if supplement.is_add_command(text):
            return await supplement.start(
                db,
                user=user,
                text=text,
                channel=_CHANNEL,
                now=now,
                idle_timeout=_IDLE_TIMEOUT,
                event_id=event_id,
            )
        if text not in ENTRY_COMMANDS:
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
    if (user.chat_mode and user.chat_mode.value == "HUMAN") or not await _is_routable(db, user, event_id):
        return None
    parts = data.removeprefix(POSTBACK_PREFIX).split("|", 3)
    if len(parts) != 4:
        return None
    draft_id, version, command, arg = parts
    now = _utcnow()
    draft = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)
    if draft is None or draft.draft_id != draft_id:
        if repeated := await _repeated_confirm(db, user, command, draft_id):
            return repeated
        return "กดปุ่มเดิม", IntakeReply(EXPIRED_TEXT)
    if str(draft.version) != version:
        if supplement.target_of(draft) is not None:
            closed = await supplement.close_if_refused(db, draft, now=now, event_id=event_id)
            if closed is not None:
                return ("กดปุ่มเดิม", closed) if closed else None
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
    elif command == "use" and arg in {"all", "0", "1", "2", "3"}:
        text = said = {"all": "ใช้ทั้งหมด", "0": "ไม่ใช้"}.get(arg, f"ใช้รูปที่ {arg}")
    elif command == "details" and arg.isdecimal():
        text = said = f"ดูรายละเอียด {arg[:2]}"
    elif command in _POSTBACK_COMMANDS:
        text = said = _POSTBACK_COMMANDS[command]
    else:
        return None
    reply = await _handle(db, user, draft, text, now=now, event_id=event_id, picked=picked)
    if reply == "":
        # A photo moved the draft on between reading it and writing the tap.
        latest = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)
        if latest is None and (repeated := await _repeated_confirm(db, user, command, draft_id)):
            return repeated
        reply = with_lead(STALE_TEXT, await _current(db, latest)) if latest else IntakeReply(EXPIRED_TEXT)
    return (said, reply) if reply else None


async def _repeated_confirm(
    db: AsyncSession, user: User, command: str, draft_id: str
) -> tuple[str, str] | None:
    """The receipt again for a confirm button whose draft already closed."""
    if command == "submit" and (receipt := await _saved_receipt(db, user, draft_id)):
        return SUBMIT_COMMAND, receipt
    if command == "attach" and (receipt := await supplement.saved_receipt(db, owner_id=user.id, draft_id=draft_id)):
        return supplement.CONFIRM_COMMAND, receipt
    return None


async def route_intake_media(
    db: AsyncSession,
    *,
    user: User,
    message_type: str,
    media_id: str | None,
    event_id: str | None,
    skipped: str | None = None,
) -> str | None:
    """Handle a non-text message. None means intake has nothing to say about it."""
    if (user.chat_mode and user.chat_mode.value == "HUMAN") or not await _is_routable(db, user, event_id):
        return None
    now = _utcnow()
    draft = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)
    if draft is None:
        return await _stray_photo(db, user, now, skipped) if message_type == "image" else None
    if draft.state is DraftState.NOTICE:
        return None
    adding = supplement.target_of(draft) is not None
    if adding:
        closed = await supplement.close_if_refused(db, draft, now=now, event_id=event_id)
        if closed is not None:
            return closed
    too_large = skipped == "too_large"
    if draft.state is DraftState.PAUSED:
        if message_type != "image":
            return None
        # Not attached, and asked for again, so it must not come back on a later draft.
        await supplement.photo_buffer().clear(f"user:{user.id}")
        return with_lead(PHOTO_TOO_LARGE_TEXT if too_large else PAUSED_PHOTO_TEXT, await _current(db, draft))
    if message_type != "image":
        return with_lead(ONLY_PHOTOS_TEXT, await _current(db, draft))
    if not media_id:
        return with_lead(PHOTO_TOO_LARGE_TEXT if too_large else PHOTO_FAILED_TEXT, await _current(db, draft))
    updated, outcome = await append_photo(
        db,
        owner_id=user.id,
        channel=_CHANNEL,
        media_id=media_id,
        now=now,
        limit=await supplement.room(db, draft) if adding else MAX_PHOTOS,
    )
    if updated is None:
        # A confirm closed the draft while this photo was arriving.
        return await _stray_photo(db, user, now, skipped)
    # Attached here, so it must not be offered again to a later draft.
    await supplement.photo_buffer().clear(f"user:{user.id}")
    reply = await _current(db, updated)
    if adding:
        return with_lead(supplement.EXCESS_TEXT, reply) if outcome == "full" else reply
    if outcome == "full":
        return with_lead(PHOTOS_FULL_TEXT, reply)
    on_photo_step = (
        updated.pending_field != CONFIRM_CANCEL
        and not _offer_pending(updated)
        and current_question(updated)[0] == "photos"
    )
    if outcome == "duplicate" or on_photo_step:
        return reply
    return with_lead(_received(len(photo_ids(dict(updated.answers)))), reply)


async def _stray_photo(db: AsyncSession, user: User, now: datetime, skipped: str | None) -> IntakeReply | None:
    """A photo that just missed its draft. None for a photo intake never expected, or already answered."""
    if done := await recently_submitted_draft_id(db, owner_id=user.id, channel=_CHANNEL, now=now):
        reply = await supplement.after_confirm(db, owner_id=user.id, draft_id=done)
    elif await recently_expired(db, owner_id=user.id, channel=_CHANNEL, now=now):
        # Asked for again, so it must not come back on the next draft as well.
        await supplement.photo_buffer().clear(f"user:{user.id}")
        reply = IntakeReply(EXPIRED_PHOTO_TEXT)
    else:
        return None
    too_large = skipped == "too_large"
    # LINE sends an album as one event per photo, so each problem is told once per closed draft.
    notice = "too_large" if too_large else "stray"
    if not reply or not await claim_notice(db, owner_id=user.id, channel=_CHANNEL, notice=notice):
        return None
    return IntakeReply(PHOTO_TOO_LARGE_TEXT) if too_large else reply


def _received(count: int) -> str:
    return f"✓ รับรูปแล้ว {count} จาก {MAX_PHOTOS} รูปค่ะ"


def _offer_pending(draft: DraftSnapshot) -> bool:
    return "media_offer" in dict(draft.answers)


def _offer_photos(draft: DraftSnapshot) -> IntakeReply:
    offered = photo_ids(dict(draft.answers), "media_offer")
    singles = [Button(f"ใช้รูปที่ {n}", "use", str(n)) for n in range(1, len(offered) + 1)]
    card = bubble(
        _token(draft),
        "ใช้รูปที่เพิ่งส่งไหมคะ",
        f"พบ {len(offered)} รูปที่ส่งก่อนเริ่มค่ะ",
        buttons=[
            Button("ใช้ทั้งหมด", "use", "all", style="primary"),
            *(singles if len(offered) > 1 else []),
            Button("ไม่ใช้", "use", "0", style="link"),
        ],
    )
    return IntakeReply(USE_PHOTOS_TEXT, bubble=card, alt="ใช้รูปที่เพิ่งส่งไหมคะ")


def _chosen_photos(draft: DraftSnapshot, text: str) -> list[str] | None:
    """Attached plus chosen photos, uncapped, or None when text is no answer."""
    answers = dict(draft.answers)
    offered = photo_ids(answers, "media_offer")
    single = _USE_ONE.fullmatch(text)
    if text == "ใช้ทั้งหมด":
        picked = offered
    elif text == "ไม่ใช้":
        picked = []
    elif single and 1 <= int(single.group(1)) <= len(offered):
        picked = [offered[int(single.group(1)) - 1]]
    else:
        return None
    # Photos sent while the question was open are already attached.
    return list(dict.fromkeys([*photo_ids(answers), *picked]))


def _photo_step(token: Token, text: str, count: int) -> IntakeReply:
    if not count:
        skip = Button(SKIP, "skip")
        return IntakeReply(text, quick=[*photo_quick_reply(), *quick_reply(token, skip, *_nav("photos"))])
    quick = [] if count >= MAX_PHOTOS else photo_quick_reply()
    card = bubble(
        token,
        "✓ รับรูปแล้ว",
        f"{count} จาก {MAX_PHOTOS} รูป",
        buttons=[
            Button("ตรวจสอบข้อมูล", "done", style="primary"),
            Button(REMOVE_PHOTO_COMMAND, "remove", style="link"),
        ],
    )
    return IntakeReply(
        f"{_received(count)} พิมพ์ “{DONE}” เพื่อตรวจสอบข้อมูลค่ะ",
        bubble=card,
        alt="รับรูปแล้ว",
        quick=[*quick, *quick_reply(token, *_nav("photos"))],
    )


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

    if supplement.target_of(draft) is not None:
        return await supplement.handle(db, draft, text, now=now, event_id=event_id)

    if supplement.is_add_command(text) and picked is None:
        return with_lead(PHOTOS_TO_DRAFT_TEXT, await _current(db, draft))

    if text == SUBMIT_COMMAND and draft.state is DraftState.REVIEW and draft.pending_field is None:
        return await _submit(db, user, draft, apply, now=now, event_id=event_id)

    # A tapped choice is an answer even when its label reads like a command.
    if picked is not None:
        return await _answer(db, draft, text, apply, None, None, picked)

    if text in (STAFF_BUTTON, FAQ_BUTTON):
        return None

    async def cancel() -> str:
        if not await apply(CancelDraft(confirmed=True)):
            return ""
        await supplement.photo_buffer().clear(f"user:{user.id}")
        return IntakeReply(CANCELLED_TEXT)

    if text in ENTRY_COMMANDS:
        if draft.state is DraftState.NOTICE:
            return _consent(draft, CONTINUE_TEXT)
        if draft.state is DraftState.PAUSED:
            return _resume_offer(draft)
        return with_lead(ACTIVE_TEXT, await _current(db, draft))

    if draft.pending_field == CONFIRM_CANCEL:
        if text in _YES_COMMANDS:
            return await cancel()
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
        if text not in (RESUME_COMMAND, CANCEL_COMMAND):
            return None

    if text == CANCEL_COMMAND:
        if draft.state is DraftState.NOTICE:
            return await cancel()
        asked = await apply(AskField(CONFIRM_CANCEL))
        return _confirm_cancel(asked) if asked else ""

    if draft.state in {DraftState.NOTICE, DraftState.PAUSED}:
        if text != RESUME_COMMAND:
            return None
        if draft.state is DraftState.NOTICE:
            offered = await supplement.photo_buffer().list_photos(f"user:{user.id}")
            left_out = await supplement.photo_buffer().has_left_out(f"user:{user.id}")
            action = AcknowledgeNotice(",".join(offered[:MAX_PHOTOS]))
            opening = f"{STARTED_TEXT}\n{EARLY_DROPPED_TEXT}" if left_out else STARTED_TEXT
        else:
            complete = first_unanswered(dict(draft.answers)) is None
            action = ResumeIntake(agent_released=True, confirmed=True, complete=complete)
            opening = RESUMED_TEXT
        started = await apply(action)
        if started and _offer_pending(started):
            await supplement.photo_buffer().clear(f"user:{user.id}")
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
        body=[paragraph("ระบบจะใช้บัญชี LINE ของท่านเพื่อบันทึกคำตอบค่ะ")],
        buttons=[
            LinkButton("ประกาศความเป็นส่วนตัว", PRIVACY_NOTICE_URL),
            Button("เริ่มแจ้งเรื่อง", "start", style="primary"),
            Button("ยกเลิก", "cancel"),
        ],
    )
    return IntakeReply(text or NOTICE_TEXT, bubble=card, alt="แจ้งเรื่อง")


def _resume_offer(draft: DraftSnapshot) -> IntakeReply:
    card = bubble(
        _token(draft),
        "มีเรื่องที่ทำค้างไว้",
        "ต้องการทำต่อหรือไม่คะ",
        buttons=[Button("ทำต่อ", "start", style="primary"), Button("ยกเลิกเรื่อง", "cancel")],
    )
    return IntakeReply(CONTINUE_TEXT, bubble=card, alt="มีเรื่องที่ทำค้างไว้")


def _confirm_cancel(draft: DraftSnapshot) -> IntakeReply:
    card = bubble(
        _token(draft),
        "ยกเลิกเรื่องนี้?",
        "คำตอบจะถูกลบค่ะ",
        buttons=[Button("ทำต่อ", "no", style="primary"), Button("ใช่ ยกเลิก", "yes", style="danger")],
    )
    return IntakeReply(CONFIRM_CANCEL_TEXT, bubble=card, alt="ยืนยันยกเลิกเรื่อง")


async def _current(db: AsyncSession, draft: DraftSnapshot) -> str:
    """Redraw whatever the draft is waiting on."""
    if supplement.target_of(draft) is not None:
        return await supplement.render(db, draft)
    if draft.pending_field == CONFIRM_CANCEL:
        return _confirm_cancel(draft)
    if draft.state is DraftState.NOTICE:
        return _consent(draft)
    if draft.state is DraftState.PAUSED:
        return _resume_offer(draft)
    return await _ask(db, draft)


async def redraw_open_draft(db: AsyncSession, user: User, *, lead: str, event_id: str) -> str | None:
    """What an open draft is waiting on, to show again after a lookup. None with no draft.

    ``lead`` promises the draft goes on, so a draft closed here comes back without it.
    """
    now = _utcnow()
    draft = await load_draft(db, owner_id=user.id, channel=_CHANNEL, now=now)
    if draft is None:
        return None
    if supplement.target_of(draft) is not None:
        closed = await supplement.close_if_refused(db, draft, now=now, event_id=event_id)
        if closed is not None:
            return closed or None
    return with_lead(lead, await _current(db, draft))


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
    if _offer_pending(draft):
        return _offer_photos(draft)
    field, page = current_question(draft)
    answers = dict(draft.answers)
    token = _token(draft)
    if field is None:
        return await _review(db, draft)
    choices = await load_choices(db, field, answers) if is_choice(field) else []
    text = await question_text(db, field, answers, page, choices)
    if field == "photos":
        return _photo_step(token, text, len(photo_ids(answers)))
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
        position = f"{position} · หน้า {page % pages + 1}/{pages} · พิมพ์ชื่อเพื่อค้นหาค่ะ"
    card = _choice_card(token, field, choices[start : start + PAGE_SIZE], position)
    return IntakeReply(text, bubble=card, alt=title, quick=quick_reply(token, *buttons))


async def _review(db: AsyncSession, draft: DraftSnapshot) -> IntakeReply:
    rows = await review_rows(db, dict(draft.answers))
    consent, draft = await consent_to_show(db, draft)
    token = _token(draft)
    card = bubble(
        token,
        "ตรวจสอบข้อมูล",
        "ก่อนยืนยันส่งเรื่อง",
        body=[
            *(edit_row(token, number, title, short_value(value)) for number, title, value in rows),
            paragraph(consent),
        ],
        buttons=[
            Button(SUBMIT_COMMAND, "submit", style="primary"),
            Button("ดูรายละเอียด", "details", "1"),
            Button("ยกเลิก", "cancel", style="link"),
        ],
        rows=True,
    )
    text = f"{review_text(rows)}\n\n{consent}\nพิมพ์ “{SUBMIT_COMMAND}” เพื่อส่งค่ะ"
    return IntakeReply(text, bubble=card, alt="ตรวจสอบข้อมูล")


async def _saved_receipt(db: AsyncSession, user: User, draft_id: str) -> IntakeReply | None:
    sent = await submitted_request(db, owner_id=user.id, draft_id=draft_id)
    return _receipt(sent.id) if sent else None


def _receipt(request_id: int) -> IntakeReply:
    # Message actions, not postbacks: these start other flows after the draft is closed.
    return IntakeReply(
        f"รับเรื่องแล้วค่ะ เลขติดตาม #{request_id}\nพิมพ์ “{_TRACK_COMMAND}” เพื่อดูสถานะค่ะ",
        quick=message_quick_reply(
            ("ติดตามสถานะ", _TRACK_COMMAND),
            (supplement.ADD_COMMAND, f"{supplement.ADD_COMMAND} {request_id}"),
            ("แจ้งเรื่องใหม่", "แจ้งเรื่องใหม่"),
        ),
    )


async def _submit(
    db: AsyncSession,
    user: User,
    draft: DraftSnapshot,
    apply: Callable[[TransitionAction], Awaitable[DraftSnapshot | None]],
    *,
    now: datetime,
    event_id: str,
) -> str:
    if shown_version(draft) != (await load_consent(db)).version:
        # A new draft version: the old button goes stale and a redelivery does nothing.
        moved = await apply(AskField(None, complete=True))
        return with_lead(CONSENT_CHANGED_TEXT, await _ask(db, moved)) if moved else ""
    try:
        sent = await submit_draft(
            db, owner_id=user.id, channel=_CHANNEL, draft=draft, now=now, event_id=event_id
        )
    except ChatIntakeValidationError as error:
        return await _repair(db, draft, error, apply)
    return _receipt(sent.id) if sent else ""


async def _repair(
    db: AsyncSession,
    draft: DraftSnapshot,
    error: ChatIntakeValidationError,
    apply: Callable[[TransitionAction], Awaitable[DraftSnapshot | None]],
) -> str:
    """Send the citizen back to the first answer that no longer holds."""
    bad = next((field for field in FIELDS if field in error.field_errors), None)
    if bad:
        action, lead = AskField(bad), UNAVAILABLE_TEXT
    else:
        kept = ",".join(await surviving_photos(db, dict(draft.answers)))
        action, lead = RecordAnswer("media_ids", kept, next_field="photos"), PHOTOS_GONE_TEXT
    moved = await apply(action)
    return with_lead(lead, await _ask(db, moved)) if moved else ""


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

    if _offer_pending(draft):
        photos = _chosen_photos(draft, text)
        if photos is None:
            return None if _asks_for_staff(text, keywords) else _offer_photos(draft)
        chosen = ",".join(photos[:MAX_PHOTOS])
        next_field = first_unanswered({**answers, "media_ids": chosen})
        used = await apply(
            RecordAnswer("media_ids", chosen, next_field=next_field, complete=next_field is None)
        )
        if not used:
            return ""
        reply = await _ask(db, used)
        return with_lead(PHOTOS_FULL_TEXT, reply) if len(photos) > MAX_PHOTOS else reply

    # Photos can arrive at any question, so they can be removed from any of them.
    if text == REMOVE_PHOTO_COMMAND:
        # A repeated tap must not be read as the answer to the question.
        if not (attached := photo_ids(answers)):
            return await _ask(db, draft)
        remaining = ",".join(attached[:-1])
        asking = "photos" if field == "photos" else draft.pending_field
        complete = first_unanswered(answers) is None
        removed = await apply(RecordAnswer("media_ids", remaining, next_field=asking, complete=complete))
        return await _ask(db, removed) if removed else ""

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
    """Park an open draft when staff take over the chat. Caller owns commit.

    Also while the intake is closed: a draft left open would take the citizen's text once reopened.
    """
    if user.line_user_id_hash:
        await pause_open_draft(db, owner_id=user.id, channel=_CHANNEL, now=_utcnow())
