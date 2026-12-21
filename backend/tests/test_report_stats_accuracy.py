"""Tests for T3.2: Bangkok calendar-day continuity and explicit missing_days."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.core.date_windows import InvertedRangeError, day_bounds_utc
from app.services.report_service.helpers import (
    bangkok_day_bounds_for_window,
    build_bangkok_daily_series,
    find_missing_bangkok_days,
)


def test_build_bangkok_daily_series_surfaces_missing_days_across_midnight():
    # 2026-12-19T18:30:00Z is 2026-12-20 01:30 Asia/Bangkok.
    # 2026-12-21T16:59:59Z is 2026-12-21 23:59:59 Asia/Bangkok.
    records = [
        {"ts": datetime(2026, 12, 19, 18, 30, 0, tzinfo=timezone.utc), "sessions": 4},
        {"ts": datetime(2026, 12, 21, 16, 59, 59, tzinfo=timezone.utc), "sessions": 2},
    ]

    result = build_bangkok_daily_series(
        records,
        start_day=date(2026, 12, 19),
        end_day=date(2026, 12, 21),
    )

    assert result["missing_days"] == ["2026-12-19"]
    assert result["expected_days"] == 3
    assert result["observed_days"] == 2
    assert [row["day"] for row in result["series"]] == [
        "2026-12-19",
        "2026-12-20",
        "2026-12-21",
    ]
    assert result["series"][0]["is_missing"] is True
    assert result["series"][0]["sessions"] is None
    assert result["series"][1]["sessions"] == 4
    assert result["series"][2]["sessions"] == 2


def test_bangkok_day_bounds_for_window_matches_date_windows():
    start_day = date(2026, 12, 19)
    end_day = date(2026, 12, 21)

    start_utc, end_utc = bangkok_day_bounds_for_window(start_day, end_day)

    assert start_utc == day_bounds_utc(start_day)[0]
    assert end_utc == day_bounds_utc(end_day)[1]


def test_inverted_range_raises():
    with pytest.raises(InvertedRangeError):
        bangkok_day_bounds_for_window(date(2026, 12, 21), date(2026, 12, 19))
    with pytest.raises(InvertedRangeError):
        build_bangkok_daily_series([], date(2026, 12, 21), date(2026, 12, 19))


def test_find_missing_bangkok_days_returns_sorted_gaps():
    missing = find_missing_bangkok_days(
        {"2026-12-18", "2026-12-20"},
        start_day=date(2026, 12, 18),
        end_day=date(2026, 12, 21),
    )
    assert missing == ["2026-12-19", "2026-12-21"]
