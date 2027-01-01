"""What the citizen sees while booking an appointment in the chat."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from app.models.booking import ARRIVE_EARLY_TEXT, Booking, BookingStatus, service_label
from app.services.booking_service import BookingConfig
from app.services.chat_intake.booking_steps import (
    TITLES,
    Choice,
    full_name,
    is_choice,
    is_skippable,
    label_of,
    review_fields,
    thai_day,
)
from app.services.chat_intake.cards import (
    BACK_COMMAND,
    CANCEL_COMMAND,
    CONTINUE_COMMAND,
    PRIVACY_LINK,
    STAFF_BUTTON,
    Button,
    IntakeReply,
    Token,
    bubble,
    edit_row,
    message_quick_reply,
    notice_line,
    paragraph,
    quick_reply,
    tile_rows,
)
from app.services.chat_intake.questions import (
    NEXT_PAGE,
    PAGE_SIZE,
    PREVIOUS_PAGE,
    SKIP,
    masked,
    polite,
    short_value,
)
from app.services.flex_messages import build_booking_confirmation

START_COMMAND = "จองคิว"
CONFIRM_COMMAND = "ยืนยันจองคิว"
LIST_COMMAND = "คิวของฉัน"

_PROMPTS = {
    "service_type": "เลือกประเภทเรื่อง",
    "service_topic": "เลือกรายละเอียดเรื่อง",
    "booking_date": "เลือกวันที่",
    "booking_time": "เลือกเวลา",
    "prefix": "เลือกคำนำหน้าชื่อผู้จอง",
    "firstname": "กรุณาพิมพ์ชื่อ",
    "lastname": "กรุณาพิมพ์นามสกุล",
    "phone_number": f"กรุณาพิมพ์เบอร์โทรศัพท์ หรือพิมพ์ “{SKIP}”",
    "note": f"กรุณาพิมพ์หมายเหตุ หรือพิมพ์ “{SKIP}”",
    "email": f"กรุณาพิมพ์อีเมล หรือพิมพ์ “{SKIP}”",
}
_HINTS = {
    "booking_date": "พิมพ์วันที่ก็ได้ เช่น “28/12” ค่ะ",
    "booking_time": "พิมพ์เวลาก็ได้ เช่น “09:00” ค่ะ",
    "prefix": f"เจ้าหน้าที่ใช้ข้อมูลนี้ติดต่อเรื่องนัดหมายค่ะ หากไม่ต้องการระบุ กด “{SKIP}” ค่ะ",
}
_NONE_LEFT = {
    "booking_date": "ขณะนี้ยังไม่มีวันว่างให้จองค่ะ",
    "booking_time": "วันที่เลือกไม่มีเวลาว่างแล้วค่ะ",
}
# The four steps of the web booking page.
_STEPS = {
    "service_type": "ขั้นที่ 1 จาก 4 · เรื่อง",
    "service_topic": "ขั้นที่ 1 จาก 4 · เรื่อง",
    "booking_date": "ขั้นที่ 2 จาก 4 · วันเวลา",
    "booking_time": "ขั้นที่ 2 จาก 4 · วันเวลา",
}
_CONTACT_STEP = "ขั้นที่ 3 จาก 4 · ผู้จอง"
_REVIEW_STEP = "ขั้นที่ 4 จาก 4 · ยืนยัน"
_NOT_GIVEN = "ไม่ระบุ"
_TIMES_PER_PAGE = 24
_NOTE_IN_TEXT = 300


def _nav(field: str, *, pages: int = 1) -> list[Button]:
    paging = [Button(PREVIOUS_PAGE, "prev"), Button(NEXT_PAGE, "next")] if pages > 1 else []
    skip = [Button(SKIP, "skip")] if is_skippable(field) else []
    back = [] if field == "service_type" else [Button(BACK_COMMAND, "back")]
    return [*paging, *skip, *back, Button(CANCEL_COMMAND, "cancel")]


def _seats(choice: Choice) -> str:
    return "" if choice.seats is None else f"ว่าง {choice.seats}"


def _named(choice: Choice) -> str:
    return " · ".join(part for part in (choice.label, _seats(choice)) if part)


def _time_tiles(token: Token, choices: Sequence[Choice]) -> list[dict]:
    body = []
    for title, half in (
        ("ช่วงเช้า", [choice for choice in choices if choice.value < "12:00"]),
        ("ช่วงบ่าย", [choice for choice in choices if choice.value >= "12:00"]),
    ):
        if half:
            tiles = [(Button(choice.value, "pick", choice.value), _seats(choice)) for choice in half]
            body += [paragraph(title), *tile_rows(token, tiles)]
    return body


def _typed_question(token: Token, field: str) -> IntakeReply:
    text = f"{_CONTACT_STEP}\n{polite(_PROMPTS[field])}"
    return IntakeReply(text, quick=quick_reply(token, *_nav(field)))


def _prefix_question(token: Token, choices: Sequence[Choice], notice: str) -> IntakeReply:
    card = bubble(
        token,
        TITLES["prefix"],
        _CONTACT_STEP,
        body=[paragraph(polite(_PROMPTS["prefix"])), paragraph(_HINTS["prefix"]), paragraph(notice)],
        buttons=[PRIVACY_LINK],
    )
    picks = [Button(choice.label, "pick", choice.value) for choice in choices]
    text = "\n".join(
        [
            _CONTACT_STEP,
            polite(_PROMPTS["prefix"]),
            " / ".join(choice.label for choice in choices),
            _HINTS["prefix"],
            notice_line(notice),
        ]
    )
    return IntakeReply(text, bubble=card, alt=TITLES["prefix"], quick=quick_reply(token, *picks, *_nav("prefix")))


def question(
    token: Token, field: str, held: Mapping[str, str], choices: Sequence[Choice], page: int, notice: str
) -> IntakeReply:
    """One question. ``choices`` may hold full days and times, which are not offered.

    ``notice`` is the privacy sentence, shown where the contact details start.
    """
    if not is_choice(field):
        return _typed_question(token, field)
    if field == "prefix":
        return _prefix_question(token, choices, notice)
    available = [choice for choice in choices if choice.is_open]
    if not available:
        text = f"{_NONE_LEFT.get(field, 'ขณะนี้ไม่มีตัวเลือกให้เลือกค่ะ')}\nพิมพ์ “{BACK_COMMAND}” เพื่อเลือกใหม่ หรือ “{CANCEL_COMMAND}” ค่ะ"
        return IntakeReply(text, quick=quick_reply(token, *_nav(field)))

    size = _TIMES_PER_PAGE if field == "booking_time" else PAGE_SIZE
    pages = (len(available) - 1) // size + 1
    start = page % pages * size
    shown = available[start : start + size]
    chosen_day = [thai_day(held["booking_date"])] if field == "booking_time" else []
    page_note = [f"หน้า {page % pages + 1}/{pages}"] if pages > 1 else []
    hint = [_HINTS[field]] if field in _HINTS else []
    lines = [_named(choice) for choice in shown]
    if not hint:
        lines = [f"{number}. {line}" for number, line in enumerate(lines, start + 1)]
    text = "\n".join([_STEPS[field], polite(_PROMPTS[field]), *chosen_day, *lines, *page_note, *hint])

    body = [paragraph(line) for line in (*chosen_day, *hint)]
    buttons = [Button(_named(choice), "pick", choice.value) for choice in shown]
    if field == "booking_time":
        body, buttons = [*body, *_time_tiles(token, shown)], []
    card = bubble(token, _PROMPTS[field], " · ".join([_STEPS[field], *page_note]), body=body, buttons=buttons)
    return IntakeReply(
        text, bubble=card, alt=_PROMPTS[field], quick=quick_reply(token, *_nav(field, pages=pages))
    )


def close_matches(token: Token, field: str, problem: str, matches: Sequence[Choice]) -> IntakeReply:
    buttons = [Button(_named(choice), "pick", choice.value) for choice in matches]
    return IntakeReply(
        "\n".join([problem, *(_named(choice) for choice in matches)]),
        bubble=bubble(token, _PROMPTS[field], "ผลการค้นหา", buttons=buttons),
        alt="ผลการค้นหา",
        quick=quick_reply(token, *_nav(field)),
    )


def _shown(field: str, held: Mapping[str, str]) -> str:
    """One answer on the review, contacts masked."""
    value = full_name(held) if field == "prefix" else held.get(field, "")
    if not value:
        return _NOT_GIVEN
    if field in ("phone_number", "email"):
        return masked(field, value)
    return label_of(field, value)


def review(token: Token, held: Mapping[str, str], config: BookingConfig) -> IntakeReply:
    rows = [
        (number, TITLES[field], _shown(field, held)) for number, field in enumerate(review_fields(held, config), 1)
    ]
    promise = f"คิวจะจองสำเร็จเมื่อกด “{CONFIRM_COMMAND}” ค่ะ"
    card = bubble(
        token,
        "ตรวจสอบการจอง",
        _REVIEW_STEP,
        body=[*(edit_row(token, number, title, short_value(value)) for number, title, value in rows), paragraph(promise)],
        buttons=[Button(CONFIRM_COMMAND, "book", style="primary"), Button(CANCEL_COMMAND, "cancel", style="link")],
        rows=True,
    )
    lines = [f"{number}. {title}: {value[:_NOTE_IN_TEXT]}" for number, title, value in rows]
    text = "\n".join(
        ["ตรวจสอบการจองก่อนยืนยันค่ะ", *lines, "พิมพ์ “แก้ไข” ตามด้วยเลขข้อ เช่น “แก้ไข 3” ค่ะ", promise]
    )
    return IntakeReply(text, bubble=card, alt="ตรวจสอบการจอง")


def confirm_cancel(token: Token) -> IntakeReply:
    detail = "ข้อมูลที่กรอกไว้จะถูกลบ คิวที่จองสำเร็จแล้วไม่ถูกยกเลิกค่ะ"
    card = bubble(
        token,
        "ยกเลิกการจองที่กรอกอยู่?",
        "ยังไม่ได้จองคิวค่ะ",
        body=[paragraph(detail)],
        buttons=[Button(CONTINUE_COMMAND, "no", style="primary"), Button("ใช่ ยกเลิก", "yes", style="danger")],
    )
    text = f"ยกเลิกการจองที่กรอกอยู่หรือไม่คะ {detail}\nพิมพ์ “ใช่” หรือ “ไม่” ค่ะ"
    return IntakeReply(text, bubble=card, alt="ยกเลิกการจองที่กรอกอยู่?")


def resume_offer(token: Token) -> IntakeReply:
    card = bubble(
        token,
        "มีการจองคิวที่กรอกค้างไว้",
        "ต้องการทำต่อหรือไม่คะ",
        buttons=[Button(CONTINUE_COMMAND, "resume", style="primary"), Button(CANCEL_COMMAND, "cancel")],
    )
    text = f"มีการจองคิวที่กรอกค้างไว้ค่ะ พิมพ์ “{CONTINUE_COMMAND}” หรือ “{CANCEL_COMMAND}” ค่ะ"
    return IntakeReply(text, bubble=card, alt="มีการจองคิวที่กรอกค้างไว้")


def not_open(text: str) -> IntakeReply:
    return IntakeReply(text, quick=message_quick_reply((LIST_COMMAND, LIST_COMMAND), (STAFF_BUTTON, STAFF_BUTTON)))


def receipt(booking: Booking, after_commit: Callable[[], Awaitable[None]] | None = None) -> IntakeReply:
    # Message actions, not postbacks: these start other flows after the draft is closed.
    quick = message_quick_reply((LIST_COMMAND, LIST_COMMAND), ("เมนู", "เมนู"))
    if booking.status is not BookingStatus.CONFIRMED:
        return IntakeReply(
            f"คิว {booking.queue_number} มีการเปลี่ยนแปลงหลังจากจองค่ะ พิมพ์ “{LIST_COMMAND}” เพื่อดูคิวปัจจุบันค่ะ",
            quick=quick,
        )
    text = "\n".join(
        [
            f"จองคิวสำเร็จค่ะ หมายเลขคิว {booking.queue_number}",
            service_label(booking),
            f"วัน{thai_day(booking.booking_date.isoformat())} เวลา {booking.booking_time:%H:%M} น.",
            f"{ARRIVE_EARLY_TEXT}ค่ะ",
        ]
    )
    return IntakeReply(
        text,
        bubble=build_booking_confirmation(booking),
        alt=f"จองคิวสำเร็จ {booking.queue_number}",
        quick=quick,
        after_commit=after_commit,
    )
