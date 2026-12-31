from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.endpoints import admin_bookings
from app.models.booking import BookingStatus
from app.schemas.booking import BookingCreate, BookingSettingsIn
from app.services import booking_email, booking_notifications, booking_service
from app.services.booking_email import (
    build_confirmation_email,
    build_reminder_email,
    send_booking_email,
)
from app.services.booking_service import ReminderUnit, local_now, update_booking_contact
from app.services.delivery_outcome import DeliveryOutcome


def _booking(**overrides):
    values = {
        "id": 42,
        "queue_number": "261019-002",
        "service_type": "ปรึกษากฎหมาย",
        "service_topic": None,
        "booking_date": date(2026, 8, 19),
        "booking_time": time(9, 30),
        "contact_name": "สมชาย ใจดี",
        "email": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _config(**overrides):
    values = {"email_enabled": True, "line_enabled": True}
    values.update(overrides)
    return SimpleNamespace(**values)


def _smtp_settings(**overrides):
    values = {
        "SMTP_HOST": "mail.example.com",
        "SMTP_PORT": 587,
        "SMTP_USERNAME": "",
        "SMTP_PASSWORD": "",
        "SMTP_FROM": "noreply@example.com",
        "SMTP_USE_TLS": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)



@pytest.mark.asyncio
async def test_confirmation_with_email_also_pushes_to_line():
    """Independent channels (operator decision 2026-10-21): email success no
    longer skips the LINE bubble — both go out."""
    db = AsyncMock()
    booking = _booking(email="citizen@example.com")
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config())
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(return_value=True)
    ) as mail, patch.object(
        booking_notifications, "_push_flex", new=AsyncMock(return_value=True)
    ) as push:
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace()) is True
    mail.assert_awaited_once()
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmation_without_email_pushes_to_line():
    db = AsyncMock()
    booking = _booking()
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config())
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock()
    ) as mail, patch.object(
        booking_notifications, "_push_flex", new=AsyncMock(return_value=True)
    ) as push:
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace()) is True
    mail.assert_not_awaited()
    push.assert_awaited_once()


def _fake_reminder_db(booking):
    class _Result:
        def scalar_one_or_none(self):
            return booking

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Result())
    return db


def _reminder_booking(**overrides):
    return _booking(
        id=41,
        booking_date=local_now().date() + timedelta(days=2),
        status=BookingStatus.CONFIRMED,
        reminder_sent_at=None,
        reminder_failed_at=None,
        reminder_claimed_at=datetime.now(timezone.utc),
        reminder_channels=[],
        user=SimpleNamespace(id=7),
        **overrides,
    )


@pytest.mark.asyncio
async def test_reminder_with_email_also_pushes_to_line():
    """Independent channels: email and LINE push both execute when both are enabled."""
    booking = _reminder_booking(email="citizen@example.com")
    db = _fake_reminder_db(booking)
    token = booking.reminder_claimed_at
    with patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_service, "_encrypt_target", side_effect=lambda s: f"enc:{s}"
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(return_value=True)
    ) as mail, patch.object(
        booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U-1")
    ), patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock(return_value=None)
    ) as push:
        res = await booking_service.execute_scheduled_reminder(
            db, booking_id=booking.id, token=token, config=_config()
        )
    assert res.overall_outcome is DeliveryOutcome.SENT
    mail.assert_awaited_once()
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_email_toggle_off_falls_back_to_push():
    booking = _reminder_booking(email="citizen@example.com")
    db = _fake_reminder_db(booking)
    token = booking.reminder_claimed_at
    with patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_service, "_encrypt_target", side_effect=lambda s: f"enc:{s}"
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock()
    ) as mail, patch.object(
        booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U-2")
    ), patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock(return_value=None)
    ) as push:
        res = await booking_service.execute_scheduled_reminder(
            db, booking_id=booking.id, token=token, config=_config(email_enabled=False)
        )
    assert res.overall_outcome is DeliveryOutcome.SENT
    mail.assert_not_awaited()
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_email_falls_back_to_line_push():
    booking = _reminder_booking(email="citizen@example.com")
    db = _fake_reminder_db(booking)
    token = booking.reminder_claimed_at
    with patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_service, "_encrypt_target", side_effect=lambda s: f"enc:{s}"
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(return_value=False)
    ) as mail, patch.object(
        booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U-3")
    ), patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock(return_value=None)
    ) as push:
        res = await booking_service.execute_scheduled_reminder(
            db, booking_id=booking.id, token=token, config=_config()
        )
    assert res.channel_outcomes["email"] is DeliveryOutcome.NOT_SENT
    assert res.channel_outcomes["line"] is DeliveryOutcome.SENT
    mail.assert_awaited_once()
    push.assert_awaited_once()



@pytest.mark.asyncio
async def test_unconfigured_smtp_is_a_clean_false():
    with patch.object(booking_email, "settings", _smtp_settings(SMTP_HOST="")):
        assert await send_booking_email("a@b.co", "s", "b") is False


@pytest.mark.asyncio
async def test_smtp_failure_is_a_clean_false():
    with patch.object(booking_email, "settings", _smtp_settings()), patch(
        "smtplib.SMTP", side_effect=OSError("down")
    ):
        assert await send_booking_email("a@b.co", "s", "b") is False


@pytest.mark.asyncio
async def test_broken_quit_after_a_good_send_still_reports_success():
    server = MagicMock()
    server.quit.side_effect = OSError("quit failed")
    with patch.object(booking_email, "settings", _smtp_settings()), patch(
        "smtplib.SMTP", return_value=server
    ):
        assert await send_booking_email("a@b.co", "s", "b") is True


@pytest.mark.asyncio
async def test_broken_quit_after_a_failed_send_reports_the_send_error():
    server = MagicMock()
    server.send_message.side_effect = OSError("send failed")
    server.quit.side_effect = OSError("quit failed")
    with patch.object(booking_email, "settings", _smtp_settings()), patch(
        "smtplib.SMTP", return_value=server
    ):
        assert await send_booking_email("a@b.co", "s", "b") is False


def test_templates_render_buddhist_era_dates():
    subject, body = build_confirmation_email(_booking())
    assert "261019-002" in subject
    assert "19/8/2569" in body
    reminder_subject, reminder_body = build_reminder_email(_booking())
    assert "261019-002" in reminder_subject
    assert "19/8/2569" in reminder_body



def _settings_payload(**overrides):
    values = {
        "enabled": True,
        "service_types": ["ปรึกษากฎหมาย"],
        "slot_minutes": 30,
        "slot_capacity": 3,
        "advance_days": 14,
        "blackout_dates": [],
        "reminder_enabled": False,
        "reminder_lead_value": 1,
        "reminder_lead_unit": ReminderUnit.DAY,
        "email_enabled": True,
    }
    values.update(overrides)
    return values


def test_settings_accepts_the_email_toggle():
    assert BookingSettingsIn(**_settings_payload()).email_enabled is True
    assert BookingSettingsIn(**_settings_payload(email_enabled=False)).email_enabled is False


def _create_payload(**overrides):
    values = {
        "service_type": "ปรึกษากฎหมาย",
        "booking_date": date(2026, 8, 19),
        "booking_time": time(9, 0),
    }
    values.update(overrides)
    return BookingCreate(**values)


def test_create_rejects_a_bad_email_with_422_shape():
    with pytest.raises(ValidationError):
        _create_payload(email="not-an-email")


SHARED_EMAIL_VECTORS = [
    ("citizen@example.com", True),
    ("first.last+tag@sub.example.co.th", True),
    ("USER@EXAMPLE.COM", True),
    ("a@b.co", True),
    ("not-an-email", False),
    ("a@b", False),
    ("a@b.c", False),
    ("a b@c.com", False),
]


def test_shared_email_vectors_match_the_frontend():
    for address, valid in SHARED_EMAIL_VECTORS:
        if valid:
            assert _create_payload(email=address).email == address
        else:
            with pytest.raises(ValidationError):
                _create_payload(email=address)


def test_create_trims_padding_around_a_good_email():
    assert _create_payload(email="  citizen@example.com\n").email == "citizen@example.com"


def test_create_passes_blank_email_through_for_service_semantics():
    assert _create_payload(email="  ").email == ""


def _editable_booking(**overrides):
    values = {
        "id": 11,
        "status": BookingStatus.CONFIRMED,
        "booking_date": local_now().date() + timedelta(days=30),
        "booking_time": time(9, 30),
        "contact_name": None,
        "phone_number": None,
        "note": None,
        "email": "old@example.com",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_update_with_blank_email_clears_the_channel():
    db = AsyncMock()
    booking = _editable_booking()
    await update_booking_contact(
        db, booking, contact_name=None, phone_number=None, note=None, email="",
        fields_set={"contact_name", "phone_number", "note", "email"},
    )
    assert booking.email is None


@pytest.mark.asyncio
async def test_update_without_email_keeps_the_channel():
    db = AsyncMock()
    booking = _editable_booking()
    await update_booking_contact(
        db, booking, contact_name=None, phone_number=None, note=None, email=None,
        fields_set={"contact_name", "phone_number", "note"},
    )
    assert booking.email == "old@example.com"


@pytest.mark.asyncio
async def test_update_with_blank_note_clears_it():
    db = AsyncMock()
    booking = _editable_booking(note="old note")
    await update_booking_contact(
        db, booking, contact_name=None, phone_number=None, note="", fields_set={"note"}
    )
    assert booking.note is None


@pytest.mark.asyncio
async def test_update_without_note_keeps_it():
    db = AsyncMock()
    booking = _editable_booking(note="old note")
    await update_booking_contact(
        db, booking, contact_name=None, phone_number=None, note=None,
        fields_set={"contact_name"},
    )
    assert booking.note == "old note"


@pytest.mark.asyncio
async def test_walkin_rejects_email_when_the_channel_is_off():
    db = AsyncMock()
    payload = _create_payload(email="citizen@example.com")
    with patch.object(
        admin_bookings,
        "load_booking_config",
        new=AsyncMock(return_value=SimpleNamespace(walkin_enabled=True, email_enabled=False)),
    ), pytest.raises(HTTPException) as exc:
        await admin_bookings.create_walkin_booking(
            payload, db=db, staff=SimpleNamespace(id=2)
        )
    assert exc.value.status_code == 422
