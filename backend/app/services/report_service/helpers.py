"""Shared date/bucketing helpers for report queries."""
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import func

from app.core.date_windows import BANGKOK, InvertedRangeError, day_bounds_utc


def parse_dates(
    start_date: Optional[str],
    end_date: Optional[str],
    default_days: int = 30,
) -> tuple[datetime, datetime]:
    now = datetime.now(timezone.utc)

    def _parse_value(value: str, is_end: bool) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            label = "end_date" if is_end else "start_date"
            raise HTTPException(status_code=422, detail=f"Invalid {label} format: {value}")

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)

        if "T" not in value:
            parsed = parsed.replace(hour=0, minute=0, second=0, microsecond=0)
            if is_end:
                parsed = parsed + timedelta(days=1)
        return parsed

    try:
        end = _parse_value(end_date, is_end=True) if end_date else now
        start = _parse_value(start_date, is_end=False) if start_date else end - timedelta(days=default_days)
    except HTTPException:
        raise
    return start, end


def time_range_for_day(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def bucket_expression(column, period: str):
    bucket = {"daily": "day", "weekly": "week", "monthly": "month"}[period]
    return func.date_trunc(bucket, column)


def format_bucket(bucket_value: datetime, period: str) -> str:
    normalized = bucket_value if bucket_value.tzinfo else bucket_value.replace(tzinfo=timezone.utc)
    normalized = normalized.astimezone(timezone.utc)
    if period == "monthly":
        return normalized.strftime("%Y-%m")
    if period == "weekly":
        iso = normalized.date().isocalendar()
        return f"{iso.year}-{iso.week:02d}"
    return normalized.strftime("%Y-%m-%d")


def bangkok_day_bounds_for_window(
    start_day: date,
    end_day: date,
) -> tuple[datetime, datetime]:
    """Half-open [start, end) UTC bounds spanning inclusive Bangkok calendar days."""
    if start_day > end_day:
        raise InvertedRangeError("start_day must be on or before end_day")
    start_utc, _ = day_bounds_utc(start_day)
    _, end_utc = day_bounds_utc(end_day)
    return start_utc, end_utc


def find_missing_bangkok_days(
    observed_days: set[str],
    start_day: date,
    end_day: date,
) -> list[str]:
    if start_day > end_day:
        raise InvertedRangeError("start_day must be on or before end_day")
    missing: list[str] = []
    cursor = start_day
    while cursor <= end_day:
        iso = cursor.isoformat()
        if iso not in observed_days:
            missing.append(iso)
        cursor += timedelta(days=1)
    return missing


def _record_bangkok_day(raw_ts: Any) -> str:
    if isinstance(raw_ts, datetime):
        ts = raw_ts.replace(tzinfo=timezone.utc) if raw_ts.tzinfo is None else raw_ts.astimezone(timezone.utc)
        return ts.astimezone(BANGKOK).date().isoformat()
    if isinstance(raw_ts, date):
        return raw_ts.isoformat()
    return str(raw_ts)[:10]


def build_bangkok_daily_series(
    records: Iterable[dict[str, Any]],
    start_day: date,
    end_day: date,
    *,
    ts_key: str = "ts",
    value_key: str = "sessions",
) -> dict[str, Any]:
    """Build contiguous Bangkok calendar-day series without silently zeroing missing days."""
    if start_day > end_day:
        raise InvertedRangeError("start_day must be on or before end_day")

    totals: dict[str, int] = {}
    for rec in records:
        day_iso = _record_bangkok_day(rec[ts_key])
        totals[day_iso] = totals.get(day_iso, 0) + int(rec[value_key])

    missing_days = find_missing_bangkok_days(set(totals.keys()), start_day, end_day)
    series: list[dict[str, Any]] = []
    cursor = start_day
    while cursor <= end_day:
        iso = cursor.isoformat()
        if iso in totals:
            series.append({"day": iso, value_key: totals[iso], "is_missing": False})
        else:
            series.append({"day": iso, value_key: None, "is_missing": True})
        cursor += timedelta(days=1)

    return {
        "series": series,
        "missing_days": missing_days,
        "expected_days": len(series),
        "observed_days": len(series) - len(missing_days),
    }
