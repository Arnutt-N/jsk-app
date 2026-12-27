"""Reading a typed day, time or list choice while booking in the chat."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from app.services import booking_service
from app.services.chat_intake.booking_steps import Choice, read_answer, thai_day

DAYS = [
    Choice(value, thai_day(value), seats)
    for value, seats in (("2026-12-28", 4), ("2026-12-29", 0), ("2026-12-31", 2), ("2027-01-04", 1), ("2027-01-28", 3))
]
TIMES = [Choice(value, f"{value} น.", seats) for value, seats in (("09:00", 1), ("09:30", 0), ("13:00", 2))]


@pytest.fixture(autouse=True)
def boxing_day(monkeypatch):
    monkeypatch.setattr(booking_service, "local_now", lambda: datetime(2026, 12, 27, 10, 0))


async def _read(field: str, text: str, choices: list[Choice]):
    return await read_answer(AsyncMock(), field, text, {}, choices)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("28/12", "2026-12-28"),
        ("28-12-2569", "2026-12-28"),
        ("28/12/69", "2026-12-28"),
        ("28.12.2026", "2026-12-28"),
        ("28", "2026-12-28"),
        ("วันที่ 28", "2026-12-28"),
        ("๒๘/๑๒", "2026-12-28"),
        ("28 ธ.ค.", "2026-12-28"),
        ("28 ธค", "2026-12-28"),
        ("28 ธันวาคม 2569", "2026-12-28"),
        ("พรุ่งนี้", "2026-12-28"),
        ("4/1", "2027-01-04"),
        ("4 มกราคม", "2027-01-04"),
        ("28/1", "2027-01-28"),
        ("28 ม.ค. 70", "2027-01-28"),
    ],
)
async def test_a_typed_day_means_one_date(typed, expected):
    assert (await _read("booking_date", typed, DAYS)).value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "said"),
    [
        # Never the 28th of the next month for a day that is full or closed in this one.
        ("29", "คิวเต็มแล้ว วันว่างถัดไปคือวันพฤหัสบดี 31 ธ.ค. 2569"),
        ("30", "ไม่เปิดให้จอง วันว่างถัดไปคือวันพฤหัสบดี 31 ธ.ค. 2569"),
        ("วันนี้", "วันอาทิตย์ 27 ธ.ค. 2569 ไม่เปิดให้จอง"),
        ("28/12/2568", "ไม่เปิดให้จอง"),
        ("29/1", "วันศุกร์ 29 ม.ค. 2570 ไม่เปิดให้จองค่ะ"),
        ("31/2", "ไม่มีวันที่นี้ในปฏิทิน"),
        ("45", "ไม่มีวันที่นี้ในปฏิทิน"),
        ("เร็วๆ นี้", "กรุณาเลือกวัน"),
        ("9" * 400, "กรุณาเลือกวัน"),
    ],
)
async def test_a_day_that_cannot_be_booked_says_why(typed, said):
    reading = await _read("booking_date", typed, DAYS)
    assert reading.value is None and said in reading.problem


@pytest.mark.asyncio
async def test_a_weekday_shows_its_open_days_to_choose_from():
    reading = await _read("booking_date", "พฤหัส", DAYS)
    assert reading.value is None and [choice.value for choice in reading.matches] == ["2026-12-31", "2027-01-28"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "expected"),
    [("09:00", "09:00"), ("9.00 น.", "09:00"), ("9", "09:00"), ("0900", "09:00"), ("900", "09:00"), ("๑๓:๐๐ น", "13:00")],
)
async def test_a_typed_time_is_read(typed, expected):
    assert (await _read("booking_time", typed, TIMES)).value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "said"),
    [("9:30", "09:30 น. เต็มแล้ว"), ("2", "ไม่มีเวลานี้"), ("99:99", "ไม่มีเวลานี้"), ("เช้า", "กรุณาเลือกเวลา")],
)
async def test_a_time_that_cannot_be_booked_says_why(typed, said):
    reading = await _read("booking_time", typed, TIMES)
    assert reading.value is None and said in reading.problem


@pytest.mark.asyncio
async def test_a_listed_choice_is_read_by_number_name_or_part():
    choices = [Choice("ปรึกษากฎหมาย", "ปรึกษากฎหมาย"), Choice("กองทุนยุติธรรม", "กองทุนยุติธรรม")]

    assert (await _read("service_type", "2", choices)).value == "กองทุนยุติธรรม"
    assert (await _read("service_type", "ปรึกษากฎหมาย", choices)).value == "ปรึกษากฎหมาย"
    assert (await _read("service_type", "กองทุน", choices)).matches == (choices[1],)
    for typed in ("0", "3", "9" * 400, "ไม่มี"):
        assert (await _read("service_type", typed, choices)).value is None
