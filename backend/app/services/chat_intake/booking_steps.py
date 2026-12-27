"""Questions, choices and answer checks for booking an appointment in the chat.

The steps and rules follow the web booking page: topic type, detail, day, time, then an
optional name and phone number.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.booking import ContactFields
from app.services import booking_service
from app.services.booking_service import BookingConfig
from app.services.chat_intake.contract import PREFIXES, max_length_of
from app.services.chat_intake.questions import EMAIL_PROBLEM, PAGE_SIZE, SKIP, parse_answer, split_page
from app.services.chat_intake.transitions import DraftSnapshot

_CONTACT = ("prefix", "firstname", "lastname", "phone_number")
# Offered on the review only: a booking is complete without them.
_EXTRAS = ("note", "email")
FIELDS = ("service_type", "service_topic", "booking_date", "booking_time", *_CONTACT, *_EXTRAS)
_CHOICE_FIELDS = frozenset({"service_type", "service_topic", "booking_date", "booking_time", "prefix"})
_FREE_TEXT_FIELDS = frozenset({"firstname", "lastname", "note"})
_SKIPPABLE = frozenset({"prefix", "phone_number", "note", "email"})

TITLES = {
    "service_type": "ประเภทเรื่อง",
    "service_topic": "รายละเอียดเรื่อง",
    "booking_date": "วันที่",
    "booking_time": "เวลา",
    "prefix": "ชื่อผู้จอง",
    "phone_number": "เบอร์โทรศัพท์",
    "note": "หมายเหตุ",
    "email": "อีเมล",
}
_WEEKDAYS = ("จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์")
_MONTHS = ("ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
_MONTH_STEMS = (
    "มกรา", "กุมภา", "มีนา", "เมษา", "พฤษภา", "มิถุนา", "กรกฎา", "สิงหา", "กันยา", "ตุลา", "พฤศจิกา", "ธันวา",
)
_BUDDHIST_YEARS = 543
_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

_NUMERIC_DAY = re.compile(r"(?:วันที่ ?)?([0-9]{1,2})(?:[/.-]([0-9]{1,2})(?:[/.-]([0-9]{2}|[0-9]{4}))?)?")
_NAMED_DAY = re.compile(r"(?:วันที่ ?)?([0-9]{1,2}) ?([ก-๙.]+?) ?([0-9]{2}|[0-9]{4})?")
_TIME = re.compile(r"([0-9]{1,2})(?:[:.]?([0-9]{2}))? ?(?:น\.?)?")
_RELATIVE_DAYS = {"วันนี้": 0, "พรุ่งนี้": 1}

_NOTE_LIMIT = max_length_of(ContactFields, "note")
_NAME_LIMIT = max_length_of(ContactFields, "contact_name")


@dataclass(frozen=True, slots=True)
class Choice:
    value: str
    label: str
    # Seats left on a day or at a time. None where seats do not apply.
    seats: int | None = None

    @property
    def is_open(self) -> bool:
        return self.seats != 0


@dataclass(frozen=True, slots=True)
class Reading:
    """What a typed answer means: a value, or why it is none and what comes close."""

    value: str | None = None
    problem: str = ""
    matches: tuple[Choice, ...] = ()


def is_bookable(config: BookingConfig) -> bool:
    return bool(config.enabled and config.service_types)


def is_choice(field: str) -> bool:
    return field in _CHOICE_FIELDS


def is_free_text(field: str) -> bool:
    return field in _FREE_TEXT_FIELDS


def is_skippable(field: str) -> bool:
    return field in _SKIPPABLE


def held_answers(answers: Mapping[str, str], config: BookingConfig) -> dict[str, str]:
    """The answers that still hold. A type or detail closed since is asked again."""
    if len(full_name(answers)) > _NAME_LIMIT:
        answers = {field: value for field, value in answers.items() if field != "lastname"}
    held = {field: value for field, value in answers.items() if field != "booking_time" or value}
    if held.get("service_type") not in config.service_types:
        gone = {"service_type", "service_topic", "booking_date", "booking_time"}
        return {field: value for field, value in held.items() if field not in gone}
    if held.get("service_topic") not in config.service_topics.get(held["service_type"], ()):
        held.pop("service_topic", None)
    return held


def _asked(held: Mapping[str, str], config: BookingConfig) -> list[str]:
    """The questions in order. A type without details has none, and a skipped name needs none."""
    has_topics = bool(config.service_topics.get(held.get("service_type", "")))
    skipped = set() if has_topics else {"service_topic"}
    if held.get("prefix") == "":
        skipped |= {"firstname", "lastname"}
    return [field for field in FIELDS if field not in skipped and field not in _EXTRAS]


def first_unanswered(held: Mapping[str, str], config: BookingConfig) -> str | None:
    return next((field for field in _asked(held, config) if field not in held), None)


def current_question(
    draft: DraftSnapshot, held: Mapping[str, str], config: BookingConfig
) -> tuple[str | None, int]:
    """Field being asked and its choice page. None means everything is answered."""
    name, page = split_page(draft.pending_field)
    missing = first_unanswered(held, config)
    if name not in (*_asked(held, config), *_EXTRAS):
        return missing, 0
    # An earlier answer that no longer holds is asked before whatever was pending.
    if missing and FIELDS.index(missing) < FIELDS.index(name):
        return missing, 0
    return name, page


def question_before(field: str | None, held: Mapping[str, str], config: BookingConfig) -> str | None:
    """The question to go back to. None is the review, for a field only offered there."""
    asked = _asked(held, config)
    if field in _EXTRAS:
        return None
    index = len(asked) if field is None else asked.index(field)
    return asked[max(index - 1, 0)]


def question_after(field: str, held: Mapping[str, str], config: BookingConfig) -> str | None:
    """The next question, or None for the review. The three parts of a name are asked together."""
    follows = {"prefix": "firstname", "firstname": "lastname"}
    if field in follows and held.get("prefix"):
        return follows[field]
    return first_unanswered(held, config)


def review_fields(held: Mapping[str, str], config: BookingConfig) -> list[str]:
    """One review row per field. Row numbers follow this order."""
    parts_of_name = {"firstname", "lastname"}
    fields = [field for field in _asked(held, config) if field not in parts_of_name]
    return [*fields, "note", *(["email"] if config.email_enabled else [])]


def thai_day(value: str) -> str:
    day = date.fromisoformat(value)
    return f"{_WEEKDAYS[day.weekday()]} {day.day} {_MONTHS[day.month - 1]} {day.year + _BUDDHIST_YEARS}"


def label_of(field: str, value: str) -> str:
    """A stored value the way people read it. Raises ValueError for a value no choice has."""
    if field == "booking_date":
        return thai_day(value)
    return f"{value} น." if field == "booking_time" else value


def full_name(held: Mapping[str, str]) -> str:
    if not held.get("prefix"):
        return ""
    return " ".join(held.get(field, "") for field in ("prefix", "firstname", "lastname"))


async def _days(db: AsyncSession, service_type: str, config: BookingConfig) -> list[Choice]:
    today = booking_service.local_now().date()
    days = await booking_service.get_availability_range(
        db,
        service_type=service_type,
        start_date=today,
        end_date=today + timedelta(days=booking_service.advance_cap(config.advance_days)),
        config=config,
    )
    return [
        Choice(day.date.isoformat(), thai_day(day.date.isoformat()), day.remaining) for day in days if day.is_open
    ]


async def _times(db: AsyncSession, held: Mapping[str, str], config: BookingConfig) -> list[Choice]:
    slots = await booking_service.get_availability(
        db,
        service_type=held["service_type"],
        target_date=date.fromisoformat(held["booking_date"]),
        config=config,
    )
    return [Choice(f"{slot.start:%H:%M}", f"{slot.start:%H:%M} น.", slot.remaining) for slot in slots]


async def load_choices(
    db: AsyncSession, field: str, held: Mapping[str, str], config: BookingConfig
) -> list[Choice]:
    """Current choices for a field, the full days and times among them."""
    if field == "booking_date":
        return await _days(db, held["service_type"], config)
    if field == "booking_time":
        return await _times(db, held, config)
    if field == "service_type":
        names: Sequence[str] = config.service_types
    elif field == "service_topic":
        names = config.service_topics.get(held["service_type"], ())
    else:
        names = PREFIXES
    # LINE rejects a whole message over one empty button label.
    return [Choice(name, name.strip()) for name in names if name.strip()]


def _month_named(text: str) -> int | None:
    plain = text.replace(".", "")
    for number, (short, long) in enumerate(zip(_MONTHS, _MONTH_STEMS, strict=True), 1):
        if plain == short.replace(".", "") or plain.startswith(long):
            return number
    return None


def _year_typed(typed: str, today: date) -> int:
    """2569, 69, 2026 and 26 all mean the same year."""
    number = int(typed)
    readings = (2500 + number - _BUDDHIST_YEARS, 2000 + number) if len(typed) == 2 else (number - _BUDDHIST_YEARS, number)
    return min(readings, key=lambda year: abs(year - today.year))


def _day_typed(text: str, today: date) -> tuple[bool, date | None]:
    """(whether the text is a day, that day). A part left out means the next such day."""
    if text in _RELATIVE_DAYS:
        return True, today + timedelta(days=_RELATIVE_DAYS[text])
    if numeric := _NUMERIC_DAY.fullmatch(text):
        day, month, year = numeric.groups()
        month = int(month) if month else None
    elif (named := _NAMED_DAY.fullmatch(text)) and (month := _month_named(named.group(2))):
        day, _, year = named.groups()
    else:
        return False, None
    months = ((today.year + (today.month - 1 + ahead) // 12, (today.month - 1 + ahead) % 12 + 1) for ahead in range(13))
    if year:
        months = ((_year_typed(year, today), month),)
    for on_year, on_month in months:
        if month not in (None, on_month):
            continue
        try:
            found = date(on_year, on_month, int(day))
        except ValueError:
            continue
        if year or found >= today:
            return True, found
    return True, None


def _read_day(text: str, choices: Sequence[Choice]) -> Reading:
    is_day, wanted = _day_typed(text, booking_service.local_now().date())
    if not is_day:
        matches = tuple(choice for choice in choices if choice.is_open and len(text) >= 2 and text in choice.label)
        if matches:
            return Reading(problem="พบวันที่ใกล้เคียง กรุณาเลือกค่ะ", matches=matches[:PAGE_SIZE])
        return Reading(problem="กรุณาเลือกวัน หรือพิมพ์วันที่ เช่น “28/12” ค่ะ")
    if wanted is None:
        return Reading(problem="ไม่มีวันที่นี้ในปฏิทิน กรุณาเลือกวันอื่นค่ะ")
    typed = wanted.isoformat()
    found = next((choice for choice in choices if choice.value == typed), None)
    if found and found.is_open:
        return Reading(value=typed)
    after = next((choice for choice in choices if choice.is_open and choice.value > typed), None)
    reason = "คิวเต็มแล้ว" if found else "ไม่เปิดให้จอง"
    hint = f" วันว่างถัดไปคือวัน{after.label} ค่ะ" if after else "ค่ะ"
    return Reading(problem=f"วัน{thai_day(typed)} {reason}{hint}")


def _read_time(text: str, choices: Sequence[Choice]) -> Reading:
    typed = _TIME.fullmatch(text)
    if typed is None:
        return Reading(problem="กรุณาเลือกเวลา หรือพิมพ์เวลา เช่น “09:00” ค่ะ")
    wanted = f"{int(typed.group(1)):02d}:{typed.group(2) or '00'}"
    slot = next((choice for choice in choices if choice.value == wanted), None)
    if slot is None:
        return Reading(problem="ไม่มีเวลานี้ให้จอง กรุณาเลือกเวลาอื่นค่ะ")
    if not slot.is_open:
        return Reading(problem=f"เวลา {slot.label} เต็มแล้ว กรุณาเลือกเวลาอื่นค่ะ")
    return Reading(value=slot.value)


def _read_listed(text: str, choices: Sequence[Choice]) -> Reading:
    # Length first: int() raises on very long digit strings.
    if len(text) <= 3 and text.isdecimal() and 1 <= int(text) <= len(choices):
        return Reading(value=choices[int(text) - 1].value)
    for choice in choices:
        if text in (choice.label, choice.value):
            return Reading(value=choice.value)
    matches = tuple(choice for choice in choices if len(text) >= 2 and text in choice.label)[:PAGE_SIZE]
    if matches:
        return Reading(problem="พบตัวเลือกที่ใกล้เคียง กรุณาเลือกค่ะ", matches=matches)
    return Reading(problem="ไม่พบตัวเลือกนี้ กรุณาเลือกจากรายการค่ะ")


def _is_bookable_email(value: str) -> bool:
    """The booking accepts fewer addresses than the report does."""
    try:
        ContactFields(email=value)
    except ValidationError:
        return False
    return True


async def read_answer(
    db: AsyncSession, field: str, text: str, held: Mapping[str, str], choices: Sequence[Choice]
) -> Reading:
    """Check one typed answer."""
    if field not in _FREE_TEXT_FIELDS:
        text = text.translate(_THAI_DIGITS)
    if text == SKIP and field in _SKIPPABLE:
        return Reading(value="")
    if field == "booking_date":
        return _read_day(text, choices)
    if field == "booking_time":
        return _read_time(text, choices)
    if is_choice(field):
        return _read_listed(text, choices)
    if field == "note":
        return Reading(value=text) if len(text) <= _NOTE_LIMIT else Reading(problem=f"กรุณาพิมพ์ไม่เกิน {_NOTE_LIMIT} ตัวอักษรค่ะ")
    value, problem = await parse_answer(db, field, text, held)
    if value is None:
        return Reading(problem=problem)
    if field == "email" and not _is_bookable_email(value):
        return Reading(problem=EMAIL_PROBLEM)
    if field == "lastname" and len(full_name({**held, "lastname": value})) > _NAME_LIMIT:
        return Reading(problem=f"ชื่อและนามสกุลรวมกันยาวเกิน {_NAME_LIMIT} ตัวอักษร กรุณาพิมพ์นามสกุลให้สั้นลงค่ะ")
    return Reading(value=value)
