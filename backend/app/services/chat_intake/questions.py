"""Thai questions, choices and answer checks for text-mode intake."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.geography import District, Province, SubDistrict
from app.models.taxonomy import TaxonomyCategory, TaxonomyTopic
from app.services.chat_intake.contract import (
    AGENCY_LABELS,
    PREFIXES,
    ChatIntakeDraft,
    is_email,
    max_length_of,
    normalize_phone,
)
from app.services.chat_intake.storage import photo_ids
from app.services.chat_intake.transitions import DraftSnapshot

# Question order. The review list numbers follow it.
FIELDS = (
    "topic_category_id",
    "topic_subcategory_id",
    "description",
    "agency",
    "province_id",
    "district_id",
    "sub_district_id",
    "prefix",
    "firstname",
    "lastname",
    "phone_number",
    "email",
    "photos",
)

_SECTIONS = {
    "เรื่อง": FIELDS[:4],
    "พื้นที่": FIELDS[4:7],
    "ผู้แจ้ง": FIELDS[7:12],
    "หลักฐาน": FIELDS[12:],
}
_TITLES = {
    "topic_category_id": "ประเภทเรื่อง",
    "topic_subcategory_id": "รายละเอียดเรื่อง",
    "description": "รายละเอียด",
    "agency": "หน่วยงาน",
    "province_id": "จังหวัด",
    "district_id": "อำเภอ/เขต",
    "sub_district_id": "ตำบล/แขวง",
    "prefix": "คำนำหน้า",
    "firstname": "ชื่อ",
    "lastname": "นามสกุล",
    "phone_number": "เบอร์โทรศัพท์",
    "email": "อีเมล",
    "photos": "รูปแนบ",
}
_PROMPTS = {
    "topic_category_id": "เลือกประเภทเรื่อง",
    "topic_subcategory_id": "เลือกรายละเอียดเรื่อง",
    "description": "กรุณาเล่ารายละเอียดเพิ่มเติม (สั้นๆ)",
    "agency": "เลือกหน่วยงาน",
    "province_id": "เลือกจังหวัด",
    "district_id": "เลือกอำเภอ/เขต",
    "sub_district_id": "เลือกตำบล/แขวง",
    "prefix": "เลือกคำนำหน้า",
    "firstname": "กรุณาพิมพ์ชื่อ",
    "lastname": "กรุณาพิมพ์นามสกุล",
    "phone_number": "กรุณาพิมพ์เบอร์โทรศัพท์",
    "email": "กรุณาพิมพ์อีเมล หรือพิมพ์ “ข้าม”",
    "photos": "ส่งรูปภาพได้ไม่เกิน 3 รูป หรือพิมพ์ “ข้าม”",
}
_MAX_LENGTHS = {
    field: max_length_of(ChatIntakeDraft, field)
    for field in ("description", "firstname", "lastname", "email")
}
_CHOICE_FIELDS = frozenset(
    {"topic_category_id", "topic_subcategory_id", "agency", "province_id", "district_id", "sub_district_id", "prefix"}
)
_FREE_TEXT_FIELDS = frozenset({"description", "firstname", "lastname"})

PAGE_SIZE = 6
NEXT_PAGE = "ถัดไป"
PREVIOUS_PAGE = "ก่อนหน้า"
SKIP = "ข้าม"
DONE = "เสร็จแล้ว"
_REVIEW_DESCRIPTION_LIMIT = 300
_CARD_DESCRIPTION_LIMIT = 40
EMAIL_PROBLEM = "อีเมลไม่ถูกต้อง กรุณาพิมพ์ใหม่ หรือพิมพ์ “ข้าม” ค่ะ"
NO_CHOICES_TEXT = "ขณะนี้ไม่มีตัวเลือกให้เลือกค่ะ พิมพ์ “ย้อนกลับ” เพื่อแก้ข้อก่อนหน้า หรือ “ยกเลิก” ค่ะ"
# LINE limits a text message to 5000 UTF-16 units; an emoji takes two.
_DETAIL_PAGE_SIZE = 2400


def is_free_text(field: str) -> bool:
    return field in _FREE_TEXT_FIELDS


def is_choice(field: str) -> bool:
    return field in _CHOICE_FIELDS


def first_unanswered(answers: Mapping[str, str]) -> str | None:
    return next((field for field in FIELDS if field not in answers), None)


def split_page(pending_field: str | None) -> tuple[str, int]:
    """A pending field is stored as "field" or "field@page"."""
    name, _, page = (pending_field or "").partition("@")
    return name, int(page or 0)


def turned_page(field: str, page: int, text: str) -> str:
    """The pending field for the next or previous page of choices."""
    return f"{field}@{max(page + (1 if text == NEXT_PAGE else -1), 0)}"


def current_question(draft: DraftSnapshot) -> tuple[str | None, int]:
    """Field being asked and its choice page. None means everything is answered."""
    name, page = split_page(draft.pending_field)
    if name in FIELDS:
        return name, page
    return first_unanswered(dict(draft.answers)), 0


async def load_choices(db: AsyncSession, field: str, answers: Mapping[str, str]) -> list[tuple[str, str]]:
    """Current choices for a field as (stored value, shown label)."""
    if field == "prefix":
        return [(value, value) for value in PREFIXES]
    if field == "agency":
        return list(AGENCY_LABELS.items())
    if field == "topic_category_id":
        query = (
            select(TaxonomyCategory.id, TaxonomyCategory.name)
            .where(TaxonomyCategory.is_active.is_(True))
            .order_by(TaxonomyCategory.sort_order, TaxonomyCategory.id)
        )
    elif field == "topic_subcategory_id":
        query = (
            select(TaxonomyTopic.id, TaxonomyTopic.name)
            .where(
                TaxonomyTopic.category_id == int(answers["topic_category_id"]),
                TaxonomyTopic.is_active.is_(True),
            )
            .order_by(TaxonomyTopic.sort_order, TaxonomyTopic.id)
        )
    elif field == "province_id":
        query = select(Province.id, Province.name_th).order_by(Province.name_th)
    elif field == "district_id":
        query = (
            select(District.id, District.name_th)
            .where(District.province_id == int(answers["province_id"]))
            .order_by(District.name_th)
        )
    else:
        query = (
            select(SubDistrict.id, SubDistrict.name_th)
            .where(SubDistrict.district_id == int(answers["district_id"]))
            .order_by(SubDistrict.name_th)
        )
    # LINE rejects a whole message over one empty button label.
    rows = (await db.execute(query)).all()
    return [(str(row_id), name.strip()) for row_id, name in rows if name.strip()]


def polite(prompt: str) -> str:
    """The question as a message. Card headers use the bare prompt."""
    # Thai puts a space before the particle after a closing quote or bracket.
    return f"{prompt} ค่ะ" if prompt.endswith(("”", ")")) else f"{prompt}ค่ะ"


def heading(field: str) -> tuple[str, str]:
    """Card title and its one-line subtitle."""
    section, fields = next(item for item in _SECTIONS.items() if field in item[1])
    return _PROMPTS[field], f"{section} {fields.index(field) + 1}/{len(fields)}"


def title_of(field: str) -> str:
    return _TITLES[field]


def search_choices(choices: list[tuple[str, str]], text: str) -> list[tuple[int, str, str]]:
    """(number, value, label) of the choices containing the typed text."""
    if len(text) < 2:
        return []
    return [
        (number, value, label)
        for number, (value, label) in enumerate(choices, 1)
        if text in label
    ][:PAGE_SIZE]


def _numbered(choices: list[tuple[str, str]], start: int) -> list[str]:
    return [f"{number}. {label}" for number, (_, label) in enumerate(choices, start)]


async def question_text(
    db: AsyncSession,
    field: str,
    answers: Mapping[str, str],
    page: int = 0,
    choices: list[tuple[str, str]] | None = None,
) -> str:
    section, fields = next(item for item in _SECTIONS.items() if field in item[1])
    lines = [f"{section} ({fields.index(field) + 1}/{len(fields)})", polite(_PROMPTS[field])]
    if is_choice(field):
        if choices is None:
            choices = await load_choices(db, field, answers)
        if not choices:
            return NO_CHOICES_TEXT
        # Prefixes all fit as quick replies, so their text is never paged.
        size = len(choices) if field == "prefix" else PAGE_SIZE
        pages = (len(choices) - 1) // size + 1
        page %= pages
        start = page * size
        lines += _numbered(choices[start : start + size], start + 1)
        if pages > 1:
            lines.append(f"หน้า {page + 1}/{pages} พิมพ์ “{NEXT_PAGE}” หรือ “{PREVIOUS_PAGE}” หรือพิมพ์ชื่อเพื่อค้นหาค่ะ")
    if field != FIELDS[0]:
        lines.append("พิมพ์ “ย้อนกลับ” เพื่อแก้ข้อก่อนหน้าค่ะ")
    return "\n".join(lines)


async def parse_answer(
    db: AsyncSession,
    field: str,
    text: str,
    answers: Mapping[str, str],
    choices: list[tuple[str, str]] | None = None,
) -> tuple[str | None, str]:
    """Return (value, "") when accepted, else (None, explanation)."""
    if is_choice(field):
        if choices is None:
            choices = await load_choices(db, field, answers)
        # Length first: int() raises on very long digit strings.
        if len(text) <= 6 and text.isdecimal() and 1 <= int(text) <= len(choices):
            return choices[int(text) - 1][0], ""
        for value, label in choices:
            if text == label or (field == "agency" and text == value):
                return value, ""
        if not choices:
            return None, NO_CHOICES_TEXT
        matches = [f"{number}. {label}" for number, _, label in search_choices(choices, text)]
        if matches:
            return None, "พบตัวเลือกที่ใกล้เคียง พิมพ์เลขข้อที่ต้องการค่ะ\n" + "\n".join(matches)
        return None, "ไม่พบตัวเลือกนี้ กรุณาพิมพ์เลขข้อหรือชื่อตามรายการค่ะ"
    if field == "phone_number":
        phone = normalize_phone(text)
        return (phone, "") if phone else (None, "เบอร์โทรศัพท์ไม่ถูกต้อง กรุณาพิมพ์ใหม่ค่ะ")
    if field == "photos":
        if text in (SKIP, DONE):
            return "done", ""
        return None, "ส่งรูปภาพ หรือพิมพ์ “ข้าม” ค่ะ"
    if field == "email":
        if text == SKIP:
            return "", ""
        if len(text) > _MAX_LENGTHS[field] or not is_email(text):
            return None, EMAIL_PROBLEM
        return text, ""
    if field in {"firstname", "lastname"}:
        text = " ".join(text.split())
    if not text or len(text) > _MAX_LENGTHS[field]:
        return None, f"กรุณาพิมพ์ 1 ถึง {_MAX_LENGTHS[field]} ตัวอักษรค่ะ"
    return text, ""


def masked(field: str, value: str) -> str:
    if field == "phone_number":
        return "•" * max(len(value) - 3, 0) + value[-3:]
    local, _, domain = value.partition("@")
    return f"{local[:1]}•••@{domain}"


async def review_rows(db: AsyncSession, answers: Mapping[str, str]) -> list[tuple[int, str, str]]:
    """(number, title, shown value) per answer, contacts masked."""
    rows = []
    for number, field in enumerate(FIELDS, 1):
        value = answers.get(field, "")
        if field == "photos":
            count = len(photo_ids(answers))
            value = f"✓ {count} รูป" if count else "ไม่มี"
        elif is_choice(field):
            labels = dict(await load_choices(db, field, answers))
            value = labels.get(value, "ตัวเลือกนี้ปิดแล้ว กรุณาแก้ไขค่ะ")
        elif not value:
            value = "-"
        elif field in {"phone_number", "email"}:
            value = masked(field, value)
        elif len(value) > _REVIEW_DESCRIPTION_LIMIT:
            value = value[:_REVIEW_DESCRIPTION_LIMIT] + "… (พิมพ์ “ดูรายละเอียด” เพื่ออ่านทั้งหมดค่ะ)"
        rows.append((number, _TITLES[field], value))
    return rows


def short_value(value: str) -> str:
    if len(value) <= _CARD_DESCRIPTION_LIMIT:
        return value
    return value[:_CARD_DESCRIPTION_LIMIT] + "…"


def review_text(rows: list[tuple[int, str, str]]) -> str:
    lines = ["ตรวจสอบข้อมูลก่อนส่งค่ะ"]
    lines += [f"{number}. {title}: {value}" for number, title, value in rows]
    lines.append("พิมพ์ “แก้ไข” ตามด้วยเลขข้อ เช่น “แก้ไข 11” หรือ “ยกเลิก” ค่ะ")
    return "\n".join(lines)


def full_description(answers: Mapping[str, str], page: int = 1) -> str:
    description = answers.get("description", "-")
    pages = (len(description) - 1) // _DETAIL_PAGE_SIZE + 1
    page = min(max(page, 1), pages)
    start = (page - 1) * _DETAIL_PAGE_SIZE
    body = description[start : start + _DETAIL_PAGE_SIZE]
    if pages == 1:
        return body
    hint = f"พิมพ์ “ดูรายละเอียด {page % pages + 1}” เพื่ออ่านต่อค่ะ"
    return f"รายละเอียด หน้า {page}/{pages}\n{body}\n{hint}"
