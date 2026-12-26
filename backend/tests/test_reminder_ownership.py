from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import admin_bookings
from app.models.booking import BookingStatus
from app.services import booking_notifications, booking_service
from app.services.delivery_outcome import DeliveryOutcome


def _booking(status=BookingStatus.CONFIRMED):
    return SimpleNamespace(
        id=7,
        service_type="ปรึกษากฎหมาย",
        service_topic=None,
        contact_name="สมชาย ใจดี",
        booking_date=(datetime.now(timezone.utc) + timedelta(days=2)).date(),
        booking_time=time(10, 0),
        status=status,
        email=None,
        queue_number="Q7",
        reminder_sent_at=None,
        reminder_failed_at=None,
        reminder_claimed_at=None,
        reminder_channels=[],
        user=SimpleNamespace(id=1),
    )


def _scalar_db(*sequence):
    seq = list(sequence)

    class _Result:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    async def _execute(_stmt):
        val = seq.pop(0) if seq else None
        return _Result(val)

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)
    return db


@pytest.mark.asyncio
async def test_cancelled_after_claim_does_not_reach_provider():
    token = datetime.now(timezone.utc)
    db = _scalar_db(None)
    with (
        patch.object(admin_bookings, "load_booking_config", new=AsyncMock(
            return_value=SimpleNamespace(resend_enabled=True, email_enabled=False, line_enabled=True))),
        patch.object(booking_service, "load_booking_for_reminder", new=AsyncMock(return_value=_booking())),
        patch.object(booking_service, "claim_reminder_for_staff", new=AsyncMock(return_value=token)),
        patch.object(booking_service, "clear_reminder_claim", new=AsyncMock()) as clear,
        patch.object(booking_notifications, "send_line_channel", new=AsyncMock()) as send,
    ):
        with pytest.raises(HTTPException) as exc:
            await admin_bookings.resend_booking_reminder(booking_id=7, db=db, staff=SimpleNamespace(id=1))

    assert exc.value.status_code == 409
    send.assert_not_awaited()
    clear.assert_awaited_once_with(db, 7, token)


@pytest.mark.asyncio
async def test_lost_lease_after_provider_is_reported_as_conflict():
    token = datetime.now(timezone.utc)
    db = _scalar_db(_booking(), None)
    with (
        patch.object(admin_bookings, "load_booking_config", new=AsyncMock(
            return_value=SimpleNamespace(resend_enabled=True, email_enabled=False, line_enabled=True))),
        patch.object(booking_service, "load_booking_for_reminder", new=AsyncMock(return_value=_booking())),
        patch.object(booking_service, "claim_reminder_for_staff", new=AsyncMock(return_value=token)),
        patch.object(booking_service, "_upsert_channel_row", new=AsyncMock()),
        patch.object(booking_service, "_encrypt_target", side_effect=lambda s: f"enc:{s}"),
        patch.object(booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U1")),
        patch.object(booking_notifications, "send_line_channel", new=AsyncMock(
            return_value=(DeliveryOutcome.SENT, None))),
    ):
        with pytest.raises(HTTPException) as exc:
            await admin_bookings.resend_booking_reminder(booking_id=7, db=db, staff=SimpleNamespace(id=1))

    assert exc.value.status_code == 409
