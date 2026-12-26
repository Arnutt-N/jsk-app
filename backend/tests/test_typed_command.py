"""Reading a service command the way people really type it."""

from __future__ import annotations

import re

import pytest

from app.services.chat_intake.typed_command import command_reader

read = command_reader(
    {"เมนู", "สถานะ", "เช็กสถานะ", "เช็คสถานะ", "ติดตามเรื่อง", "คิว", "คิวของฉัน", "เช็กคิว", "เช็คคิว", "แจ้งเรื่อง", "ยกเลิก"},
    [re.compile(r"ติดตาม ?#?([0-9]{1,9})")],
)


@pytest.mark.parametrize(
    ("typed", "command"),
    [
        ("เช็คคิว", "เช็คคิว"),
        ("เช็กคิว", "เช็กคิว"),
        ("เช็ค คิว", "เช็คคิว"),
        ("เช็คคิวค่ะ", "เช็คคิว"),
        ("เช็คคิว ครับ", "เช็คคิว"),
        ("เชคคิว", "เช็คคิว"),
        ("เช๊คคิวคับ", "เช็คคิว"),
        ("เช็คคิิว", "เช็คคิว"),
        ("คิวของฉันนะคะ", "คิวของฉัน"),
        ("เมนู!!", "เมนู"),
        ("เมนู\u200b", "เมนู"),
        ("เเจ้งเรื่อง", "แจ้งเรื่อง"),
        ("แจ้ง เรื่อง ครับผม", "แจ้งเรื่อง"),
        ("ยกเลิกค่ะ", "ยกเลิก"),
        ("ติดตาม 12 ค่ะ", "ติดตาม 12"),
        ("ติดตาม #12ครับ", "ติดตาม #12"),
    ],
)
def test_a_small_slip_still_reads_as_the_command(typed, command):
    assert read(typed) == command


@pytest.mark.parametrize(("typed", "command"), [("สถานะ", "สถานะ"), ("สถานะคะ", "สถานะ"), ("สถานะ นะคะ", "สถานะ")])
def test_a_command_that_ends_like_a_polite_word_is_kept_whole(typed, command):
    assert read(typed) == command


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "ค่ะ",
        "สวัสดีค่ะ",
        "ขอยกเลิกค่ะ",
        "ยกเลิกคิวเดิมให้หน่อยค่ะ",
        "อยากทราบคิวของผมครับ",
        "คิ้ว",
        "เช็คคิวหน่อยนะคะ",
        "ติดตาม 1 2",
        "0812345678",
    ],
)
def test_anything_else_comes_back_untouched(typed):
    assert read(typed) == typed


def test_a_long_message_comes_back_untouched():
    typed = "คิว" + "ค่ะ" * 30

    assert read(typed) == typed
