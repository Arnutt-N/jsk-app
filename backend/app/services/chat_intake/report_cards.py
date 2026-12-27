"""What the citizen sees while filling in a report. Nothing here reads the database."""

from __future__ import annotations

import re

from app.services.chat_intake.cards import (
    ADD_COMMAND,
    PRIVACY_NOTICE_URL,
    REMOVE_PHOTO_COMMAND,
    Button,
    IntakeReply,
    LinkButton,
    Token,
    bubble,
    message_quick_reply,
    paragraph,
    photo_quick_reply,
    quick_reply,
    token_of,
)
from app.services.chat_intake.questions import DONE, FIELDS, SKIP, heading
from app.services.chat_intake.storage import MAX_PHOTOS, photo_ids
from app.services.chat_intake.transitions import DraftSnapshot

_TRACK_COMMAND = "ติดตาม"
_USE_ONE = re.compile(r"ใช้รูปที่ ([1-3])")
USE_PHOTOS_TEXT = "พบรูปที่ส่งก่อนเริ่มค่ะ พิมพ์ “ใช้ทั้งหมด” หรือ “ไม่ใช้” ค่ะ"
NOTICE_TEXT = (
    "ก่อนเริ่มแจ้งเรื่อง/คำขอรับบริการ ระบบจะใช้บัญชี LINE ของท่านเพื่อบันทึกคำตอบค่ะ "
    f"อ่านประกาศความเป็นส่วนตัวได้ที่ {PRIVACY_NOTICE_URL} "
    "พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อดำเนินการต่อ หรือ “ยกเลิก” ค่ะ"
)
CONFIRM_CANCEL_TEXT = "ยืนยันยกเลิกเรื่องนี้และลบคำตอบทั้งหมดหรือไม่คะ พิมพ์ “ใช่” หรือ “ไม่” ค่ะ"
CONTINUE_TEXT = "มีเรื่องที่กรอกค้างอยู่ค่ะ พิมพ์ “เริ่มแจ้งเรื่อง” เพื่อทำต่อ หรือ “ยกเลิก” เพื่อเริ่มใหม่ค่ะ"


def consent(draft: DraftSnapshot, text: str | None = None) -> IntakeReply:
    token = token_of(draft)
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


def resume_offer(draft: DraftSnapshot) -> IntakeReply:
    card = bubble(
        token_of(draft),
        "มีเรื่องที่ทำค้างไว้",
        "ต้องการทำต่อหรือไม่คะ",
        buttons=[Button("ทำต่อ", "start", style="primary"), Button("ยกเลิกเรื่อง", "cancel")],
    )
    return IntakeReply(CONTINUE_TEXT, bubble=card, alt="มีเรื่องที่ทำค้างไว้")


def confirm_cancel(draft: DraftSnapshot) -> IntakeReply:
    card = bubble(
        token_of(draft),
        "ยกเลิกเรื่องนี้?",
        "คำตอบจะถูกลบค่ะ",
        buttons=[Button("ทำต่อ", "no", style="primary"), Button("ใช่ ยกเลิก", "yes", style="danger")],
    )
    return IntakeReply(CONFIRM_CANCEL_TEXT, bubble=card, alt="ยืนยันยกเลิกเรื่อง")


def photos_received(count: int) -> str:
    return f"✓ รับรูปแล้ว {count} จาก {MAX_PHOTOS} รูปค่ะ"


def is_offering_photos(draft: DraftSnapshot) -> bool:
    return "media_offer" in dict(draft.answers)


def offer_photos(draft: DraftSnapshot) -> IntakeReply:
    offered = photo_ids(dict(draft.answers), "media_offer")
    singles = [Button(f"ใช้รูปที่ {n}", "use", str(n)) for n in range(1, len(offered) + 1)]
    card = bubble(
        token_of(draft),
        "ใช้รูปที่เพิ่งส่งไหมคะ",
        f"พบ {len(offered)} รูปที่ส่งก่อนเริ่มค่ะ",
        buttons=[
            Button("ใช้ทั้งหมด", "use", "all", style="primary"),
            *(singles if len(offered) > 1 else []),
            Button("ไม่ใช้", "use", "0", style="link"),
        ],
    )
    return IntakeReply(USE_PHOTOS_TEXT, bubble=card, alt="ใช้รูปที่เพิ่งส่งไหมคะ")


def chosen_photos(draft: DraftSnapshot, text: str) -> list[str] | None:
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


def photo_step(token: Token, text: str, count: int) -> IntakeReply:
    if not count:
        skip = Button(SKIP, "skip")
        return IntakeReply(text, quick=[*photo_quick_reply(), *quick_reply(token, skip, *nav("photos"))])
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
        f"{photos_received(count)} พิมพ์ “{DONE}” เพื่อตรวจสอบข้อมูลค่ะ",
        bubble=card,
        alt="รับรูปแล้ว",
        quick=[*quick, *quick_reply(token, *nav("photos"))],
    )


def nav(field: str | None) -> list[Button]:
    back = [] if field == FIELDS[0] else [Button("ย้อนกลับ", "back")]
    return [*back, Button("ยกเลิก", "cancel")]


def choice_card(
    token: Token, field: str, shown: list[tuple[str, str]], subtitle: str | None = None
) -> dict:
    title, position = heading(field)
    return bubble(
        token,
        title,
        subtitle or position,
        buttons=[Button(label, "pick", value) for value, label in shown],
    )


def receipt(request_id: int) -> IntakeReply:
    # Message actions, not postbacks: these start other flows after the draft is closed.
    return IntakeReply(
        f"รับเรื่องแล้วค่ะ เลขติดตาม #{request_id}\nพิมพ์ “{_TRACK_COMMAND}” เพื่อดูสถานะค่ะ",
        quick=message_quick_reply(
            ("ติดตามสถานะ", _TRACK_COMMAND),
            (ADD_COMMAND, f"{ADD_COMMAND} {request_id}"),
            ("แจ้งเรื่องใหม่", "แจ้งเรื่องใหม่"),
        ),
    )
