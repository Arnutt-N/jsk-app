"""The service menu and read-only lookups of a citizen's own requests and bookings.

Every reply is built from the database at the moment of the tap or text, scoped
to the sender's account. Nothing here writes to a draft or a request.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.date_windows import BANGKOK
from app.models.service_request import RequestStatus, ServiceRequest
from app.models.user import User
from app.services.booking_service import list_user_bookings
from app.services.chat_intake import booking, supplement
from app.services.chat_intake.access import intake_open_for
from app.services.chat_intake.cards import (
    FAQ_BUTTON,
    STAFF_BUTTON,
    IntakeReply,
    joined,
    message_quick_reply,
)
from app.services.chat_intake.routing import redraw_open_draft
from app.services.flex_messages import (
    build_booking_list,
    build_card_line,
    build_case_row,
    build_service_card,
    message_action,
    postback_action,
)
from app.services.message_intake.intent_matching import is_exact_keyword
from app.services.rich_menu_service import RichMenuService
from app.services.user_identity_service import line_id_hash

POSTBACK_PREFIX = "svc|"
_OLD_TRACK_DATA = "action=track_requests"
PAGE_SIZE = 5

_MENU_COMMANDS = frozenset({"เมนู", "บริการ"})
_LIST_COMMANDS = frozenset({"ติดตาม", "สถานะ", "ติดตามงาน", "เช็กสถานะ", "เช็คสถานะ", "ติดตามเรื่อง"})
_PAGE_COMMAND = re.compile(r"(?:ติดตาม|สถานะ) ?หน้า ?([1-9][0-9]{0,2})")
_CASE_COMMAND = re.compile(r"(?:ติดตามเรื่อง|ติดตามงาน|ติดตาม) ?#?([0-9]{1,9})")
_NUMBER = re.compile(r"[1-9][0-9]{0,8}")
COMMANDS = _MENU_COMMANDS | _LIST_COMMANDS
NUMBERED_COMMANDS = (_PAGE_COMMAND, _CASE_COMMAND)

_TRACK = "ติดตามเรื่อง"
_NEW = "แจ้งเรื่องใหม่"
NOT_FOUND_TEXT = f"ไม่พบเรื่องตามเลขติดตามนี้ในบัญชี LINE ของท่านค่ะ หากต้องการความช่วยเหลือ พิมพ์ “{STAFF_BUTTON}” ค่ะ"
EMPTY_TEXT = (
    f"ยังไม่พบเรื่องที่ผูกกับบัญชี LINE นี้ค่ะ หากเคยยื่นเรื่องผ่านช่องทางอื่น พิมพ์ “{STAFF_BUTTON}” "
    f"หรือพิมพ์ “{_NEW}” เพื่อแจ้งเรื่องค่ะ"
)
NO_BOOKINGS_TEXT = "ไม่พบคิวนัดหมายของท่านค่ะ"
PENDING_LEAD = "รายการที่ทำค้างไว้ยังอยู่ค่ะ ทำต่อได้ด้านล่างค่ะ"


@dataclass(frozen=True, slots=True)
class Stage:
    label: str
    step: str | None
    next_action: str


_RECEIVED = Stage("รอดำเนินการ", "รับเรื่อง", "ได้รับเรื่องแล้ว กรุณารอเจ้าหน้าที่ตรวจสอบค่ะ")
_STAGES = {
    RequestStatus.PENDING: _RECEIVED,
    # Acknowledged by the assignee but not started: still waiting, to a citizen.
    RequestStatus.ACKNOWLEDGED: _RECEIVED,
    RequestStatus.IN_PROGRESS: Stage("กำลังดำเนินงาน", "กำลังดำเนินงาน", "เจ้าหน้าที่กำลังดำเนินการค่ะ"),
    RequestStatus.AWAITING_APPROVAL: Stage("รออนุมัติ", "รออนุมัติ", "อยู่ระหว่างรออนุมัติค่ะ"),
    RequestStatus.COMPLETED: Stage("เสร็จสิ้น", "เสร็จสิ้น", "เรื่องนี้ดำเนินการเสร็จสิ้นแล้วค่ะ"),
    RequestStatus.REJECTED: Stage("ยกเลิก/ปฏิเสธ", None, f"หากต้องการสอบถามเพิ่มเติม พิมพ์ “{STAFF_BUTTON}” ค่ะ"),
}
_UNKNOWN = Stage("ตรวจสอบสถานะอีกครั้ง", None, f"กรุณาลองใหม่ภายหลัง หรือพิมพ์ “{STAFF_BUTTON}” ค่ะ")


def _strip(status: RequestStatus | None) -> list[str]:
    """The normal path with the current step marked. Nothing is claimed as done."""
    current = _STAGES.get(status, _UNKNOWN).step
    if current is None:
        return []
    steps = ["รับเรื่อง", "กำลังดำเนินงาน", "รออนุมัติ", "เสร็จสิ้น"]
    if status is not RequestStatus.AWAITING_APPROVAL:
        steps.remove("รออนุมัติ")
    return [f"● {step} (ขั้นตอนปัจจุบัน)" if step == current else f"○ {step}" for step in steps]


def _thai_date(value: datetime | None, *, time: bool = False) -> str:
    if value is None:
        return "-"
    local = value.astimezone(BANGKOK)
    day = f"{local.day}/{local.month}/{local.year + 543}"
    return f"{day} {local:%H:%M} น." if time else day


def _topic(request: ServiceRequest) -> str:
    return request.topic_category or request.category or "ไม่ระบุหมวดหมู่"


async def _menu(db: AsyncSession, owner_id: int) -> IntakeReply:
    labels = [("แจ้งเรื่อง", "แจ้งเรื่อง"), (_TRACK, _TRACK)]
    if await booking.is_open(db):
        labels += [(command, command) for command in (booking.START_COMMAND, booking.LIST_COMMAND)]
    # Answered by the admin's own keyword, so offer it only when one exists.
    if await is_exact_keyword(db, FAQ_BUTTON):
        labels.append((FAQ_BUTTON, FAQ_BUTTON))
    labels.append((STAFF_BUTTON, STAFF_BUTTON))
    card = build_service_card(
        "บริการ", "เลือกบริการที่ต้องการค่ะ", actions=[(message_action(label, text), "secondary") for label, text in labels]
    )
    text = "\n".join(["บริการ พิมพ์ชื่อบริการที่ต้องการค่ะ", *(f"• {label}" for label, _ in labels)])
    picture = await RichMenuService.current_image_url(db, owner_id)
    return IntakeReply(text, bubble=card, alt="เมนูบริการ", image_url=picture)


async def _case_list(db: AsyncSession, owner_id: int, page: int) -> IntakeReply:
    query = (
        select(ServiceRequest)
        .where(ServiceRequest.user_id == owner_id)
        .order_by(ServiceRequest.created_at.desc(), ServiceRequest.id.desc())
        .limit(PAGE_SIZE + 1)
    )
    rows = (await db.execute(query.offset((page - 1) * PAGE_SIZE))).scalars().all()
    if not rows and page > 1:
        return await _case_list(db, owner_id, 1)
    if not rows:
        return IntakeReply(EMPTY_TEXT, quick=message_quick_reply((_NEW, _NEW), (STAFF_BUTTON, STAFF_BUTTON)))

    title = f"เรื่องของท่าน หน้า {page}"
    lines, body = [title], []
    for request in rows[:PAGE_SIZE]:
        heading = f"#{request.id} {_topic(request)}"
        detail = f"{_STAGES.get(request.status, _UNKNOWN).label} · แจ้งเมื่อ {_thai_date(request.created_at)}"
        lines.append(f"{heading}\n{detail}")
        action = postback_action(f"ดูความคืบหน้า #{request.id}", f"{POSTBACK_PREFIX}case|{request.id}")
        body.extend(build_case_row(heading, detail, action))
    lines.append(f"พิมพ์ “ติดตาม {rows[0].id}” (เลขติดตามของเรื่อง) เพื่อดูความคืบหน้าค่ะ")

    actions = []
    if len(rows) > PAGE_SIZE:
        lines.append(f"พิมพ์ “ติดตาม หน้า {page + 1}” เพื่อดูเรื่องเก่ากว่าค่ะ")
        actions.append((postback_action("ดูเรื่องเก่ากว่า", f"{POSTBACK_PREFIX}list|{page + 1}"), "secondary"))
    if page > 1:
        actions.append((postback_action("เรื่องใหม่กว่า", f"{POSTBACK_PREFIX}list|{page - 1}"), "secondary"))
    card = build_service_card(title, body=body, actions=actions)
    return IntakeReply("\n".join(lines), bubble=card, alt="เรื่องของท่าน")


async def _case(db: AsyncSession, owner_id: int, request_id: int) -> IntakeReply:
    # One owner-scoped query: a missing and a foreign number cannot differ.
    query = select(ServiceRequest).where(ServiceRequest.id == request_id, ServiceRequest.user_id == owner_id)
    request = (await db.execute(query)).scalar_one_or_none()
    if request is None:
        return IntakeReply(NOT_FOUND_TEXT, quick=message_quick_reply((_TRACK, _TRACK), (STAFF_BUTTON, STAFF_BUTTON)))

    stage = _STAGES.get(request.status, _UNKNOWN)
    title = f"เรื่อง #{request.id}"
    dates = [f"แจ้งเมื่อ {_thai_date(request.created_at, time=True)}"]
    if request.status is RequestStatus.COMPLETED and request.completed_at:
        dates.append(f"เสร็จสิ้นเมื่อ {_thai_date(request.completed_at, time=True)}")
    lines = [f"สถานะ: {stage.label}", *_strip(request.status), *dates, stage.next_action]

    actions = [(postback_action("รีเฟรช", f"{POSTBACK_PREFIX}case|{request.id}"), "primary")]
    hints = []
    if supplement.accepts_photos(request):
        command = f"{supplement.ADD_COMMAND} {request.id}"
        actions.append((message_action(supplement.ADD_COMMAND, command), "secondary"))
        hints.append(f"พิมพ์ “{command}” เพื่อเพิ่มรูปค่ะ")
    actions.append((message_action(STAFF_BUTTON), "secondary"))
    actions.append((postback_action("กลับไปรายการ", f"{POSTBACK_PREFIX}list|1"), "link"))
    card = build_service_card(
        title,
        _topic(request),
        body=[build_card_line(lines[0], strong=True), *(build_card_line(line) for line in lines[1:])],
        actions=actions,
    )
    return IntakeReply("\n".join([f"{title} {_topic(request)}", *lines, *hints]), bubble=card, alt=title)


async def _bookings(db: AsyncSession, owner_id: int) -> IntakeReply:
    bookings = await list_user_bookings(db, owner_id)
    if bookings:
        card = build_booking_list(bookings, intake_voice=True)
        return IntakeReply(f"คิวนัดหมายของท่าน {len(bookings)} รายการค่ะ", bubble=card, alt="คิวนัดหมายของท่าน")
    if not await booking.is_open(db):
        return IntakeReply(NO_BOOKINGS_TEXT)
    command = booking.START_COMMAND
    return IntakeReply(
        f"{NO_BOOKINGS_TEXT} พิมพ์ “{command}” เพื่อจองคิวค่ะ", quick=message_quick_reply((command, command))
    )


async def _with_pending(db: AsyncSession, user: User, answer: IntakeReply, *, event_id: str) -> IntakeReply:
    """The lookup, then whatever an open draft was waiting on."""
    pending = await redraw_open_draft(db, user, lead=PENDING_LEAD, event_id=event_id)
    return answer if pending is None else joined(answer, pending)


async def _is_open_to(db: AsyncSession, user: User, event_id: str | None) -> bool:
    """Staff own the chat in HUMAN mode."""
    human = user.chat_mode is not None and user.chat_mode.value == "HUMAN"
    return bool(event_id and not human) and await intake_open_for(db, user.line_user_id_hash)


async def route_service_text(
    db: AsyncSession, *, user: User, text: str, event_id: str | None, booking_commands: frozenset[str]
) -> IntakeReply | None:
    """One 1:1 text. None means it is not a service command. Caller owns commit."""
    if not await _is_open_to(db, user, event_id):
        return None
    command = " ".join(text.split())
    if command in _MENU_COMMANDS:
        answer = await _menu(db, user.id)
    elif command in _LIST_COMMANDS:
        answer = await _case_list(db, user.id, 1)
    elif page := _PAGE_COMMAND.fullmatch(command):
        answer = await _case_list(db, user.id, int(page.group(1)))
    elif reference := _CASE_COMMAND.fullmatch(command):
        answer = await _case(db, user.id, int(reference.group(1)))
    elif command in booking_commands and command != booking.START_COMMAND:
        # That one starts a booking here; elsewhere it still lists them.
        answer = await _bookings(db, user.id)
    else:
        return None
    return await _with_pending(db, user, answer, event_id=event_id)


async def handles_postback(db: AsyncSession, data: str, line_user_id: str | None) -> bool:
    """Senders the intake is closed to keep the original handlers, old status button included."""
    if not (data.startswith(POSTBACK_PREFIX) or data == _OLD_TRACK_DATA):
        return False
    return await intake_open_for(db, line_id_hash(line_user_id) if line_user_id else None)


async def route_service_postback(
    db: AsyncSession, *, user: User, data: str, event_id: str | None
) -> tuple[str, IntakeReply] | None:
    """One button tap in a 1:1 chat. Returns (what was chosen, reply), or None to ignore."""
    if not await _is_open_to(db, user, event_id):
        return None
    kind, _, arg = ("list|1" if data == _OLD_TRACK_DATA else data.removeprefix(POSTBACK_PREFIX)).partition("|")
    if not _NUMBER.fullmatch(arg):
        return None
    if kind == "list":
        said, answer = _TRACK, await _case_list(db, user.id, int(arg))
    elif kind == "case":
        said, answer = f"ดูความคืบหน้า #{arg}", await _case(db, user.id, int(arg))
    else:
        return None
    return said, await _with_pending(db, user, answer, event_id=event_id)
