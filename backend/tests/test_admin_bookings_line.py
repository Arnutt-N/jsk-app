"""LINE channel toggle + quota readout for booking notifications.

Operator decisions 2026-10-21: channels send independently (both go out when
both are on), `line_enabled` defaults OFF (explicit opt-in from the settings
menu), quota display is read-only.
"""
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import admin_bookings
from app.models.booking import BookingStatus
from app.schemas.booking import BookingSettingsIn
from app.services import booking_email, booking_notifications, booking_service, booking_settings
from app.services.booking_service import BookingConfig, ReminderUnit, local_now
from app.services.delivery_outcome import DeliveryOutcome
from app.services.line_service import line_service


def _fake_reminder_db(booking):
    class _Result:
        def scalar_one_or_none(self):
            return booking

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Result())
    return db


def _booking(**overrides):
    values = {
        "id": 42,
        "queue_number": "261019-002",
        "service_type": "ปรึกษากฎหมาย",
        "service_topic": None,
        "booking_date": date(2026, 10, 21),
        "booking_time": time(9, 30),
        "contact_name": "สมชาย ใจดี",
        "email": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _config(**overrides):
    values = {"email_enabled": False, "line_enabled": True}
    values.update(overrides)
    return SimpleNamespace(**values)


def _full_config(**overrides):
    values = {
        "enabled": True,
        "service_types": ("ปรึกษากฎหมาย",),
        "slot_minutes": 30,
        "slot_capacity": 3,
        "advance_days": 14,
        "blackout_dates": frozenset(),
        "reminder_enabled": False,
        "reminder_lead_value": 1,
        "reminder_lead_unit": ReminderUnit.DAY,
        "walkin_enabled": True,
        "calendar_enabled": True,
        "resend_enabled": True,
        "assign_enabled": False,
        "email_enabled": False,
    }
    values.update(overrides)
    return BookingConfig(**values)


def test_line_toggle_defaults_off():
    assert _full_config().line_enabled is False


def test_settings_schema_accepts_the_line_toggle():
    assert BookingSettingsIn(**_settings_payload()).line_enabled is False
    assert BookingSettingsIn(**_settings_payload(line_enabled=True)).line_enabled is True


def test_settings_schema_omitted_line_toggle_stays_none():
    payload = _settings_payload()
    del payload["line_enabled"]
    assert BookingSettingsIn(**payload).line_enabled is None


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
        "email_enabled": False,
        "line_enabled": False,
    }
    values.update(overrides)
    return values


@pytest.mark.asyncio
async def test_line_toggle_off_skips_push_without_calling_line():
    db = AsyncMock()
    booking = _booking()
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config(line_enabled=False))
    ), patch.object(
        booking_notifications, "resolve_raw_for_push", new=AsyncMock(return_value="U1")
    ), patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock()
    ) as push:
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace(id=7)) is False
    push.assert_not_called()


@pytest.mark.asyncio
async def test_both_channels_on_sends_both():
    db = AsyncMock()
    booking = _booking(email="citizen@example.com")
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config(email_enabled=True, line_enabled=True))
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(return_value=True)
    ) as mail, patch.object(
        booking_notifications, "_push_flex", new=AsyncMock(return_value=True)
    ) as push:
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace()) is True
    mail.assert_awaited_once()
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_both_channels_off_sends_nothing():
    db = AsyncMock()
    booking = _booking(email="citizen@example.com")
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config(email_enabled=False, line_enabled=False))
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock()
    ) as mail, patch.object(
        booking_notifications, "_push_flex", new=AsyncMock()
    ) as push:
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace()) is False
    mail.assert_not_awaited()
    push.assert_not_called()


@pytest.mark.asyncio
async def test_reminder_line_off_skips_push_but_email_still_goes():
    booking = _resend_stored_booking(email="citizen@example.com")
    db = _fake_reminder_db(booking)
    token = datetime.now(timezone.utc)
    with patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_service, "_encrypt_target", side_effect=lambda s: f"enc:{s}"
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(return_value=True)
    ) as mail, patch.object(
        booking_notifications, "resolve_line_push_target", new=AsyncMock()
    ) as resolve, patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock()
    ) as push:
        res = await booking_service.execute_scheduled_reminder(
            db,
            booking_id=booking.id,
            token=token,
            config=_config(email_enabled=True, line_enabled=False),
        )
    assert res.overall_outcome is DeliveryOutcome.SENT
    mail.assert_awaited_once()
    resolve.assert_not_called()
    push.assert_not_called()


@pytest.mark.asyncio
async def test_update_settings_omitted_line_toggle_keeps_stored_value():
    db = AsyncMock()
    payload = BookingSettingsIn(**{k: v for k, v in _settings_payload().items() if k != "line_enabled"})
    assert payload.line_enabled is None
    captured = {}

    async def _save(_db, update_payload, **_kw):
        captured["update"] = update_payload
        return _full_config(line_enabled=True)

    with patch.object(
        admin_bookings, "load_booking_config", new=AsyncMock(return_value=_full_config(line_enabled=True))
    ), patch.object(
        admin_bookings, "save_booking_config", new=AsyncMock(side_effect=_save)
    ), patch.object(
        admin_bookings, "create_audit_log", new=AsyncMock()
    ):
        result = await admin_bookings.update_booking_settings(payload, db=db, admin=SimpleNamespace(id=2))
    assert captured["update"].line_enabled is None
    assert result.line_enabled is True


@pytest.mark.asyncio
async def test_update_settings_explicit_line_toggle_is_honoured():
    db = AsyncMock()
    payload = BookingSettingsIn(**_settings_payload(line_enabled=True))
    captured = {}
    with patch.object(
        admin_bookings, "load_booking_config", new=AsyncMock(return_value=_full_config(line_enabled=False))
    ), patch.object(
        admin_bookings, "save_booking_config", new=AsyncMock(side_effect=lambda db, config, **_kw: captured.update(config=config) or config)
    ), patch.object(
        admin_bookings, "create_audit_log", new=AsyncMock()
    ):
        result = await admin_bookings.update_booking_settings(payload, db=db, admin=SimpleNamespace(id=2))
    assert captured["config"].line_enabled is True
    assert result.line_enabled is True


def _reset_quota_cache():
    admin_bookings._cached_quota = None
    admin_bookings._cached_quota_at = 0.0


@pytest.mark.asyncio
async def test_line_quota_endpoint_returns_numbers_and_caches():
    _reset_quota_cache()
    quota_resp = SimpleNamespace(value=500)
    consumption_resp = SimpleNamespace(total_usage=120)
    with patch.object(
        line_service, "_call_with_quota_circuit", new=AsyncMock(side_effect=[quota_resp, consumption_resp])
    ) as circuit:
        first = await admin_bookings.get_line_quota(_staff=SimpleNamespace(id=2))
        second = await admin_bookings.get_line_quota(_staff=SimpleNamespace(id=2))
    assert (first.quota, first.consumption, first.remaining) == (500, 120, 380)
    assert (second.quota, second.consumption, second.remaining) == (500, 120, 380)
    assert circuit.await_count == 2
    _reset_quota_cache()


@pytest.mark.asyncio
async def test_line_quota_unlimited_plan_reports_none():
    _reset_quota_cache()
    with patch.object(
        line_service, "_call_with_quota_circuit", new=AsyncMock(side_effect=[SimpleNamespace(value=None), SimpleNamespace(total_usage=7)])
    ):
        result = await admin_bookings.get_line_quota(_staff=SimpleNamespace(id=2))
    assert result.quota is None
    assert result.consumption == 7
    assert result.remaining is None
    _reset_quota_cache()


@pytest.mark.asyncio
async def test_line_quota_upstream_failure_is_a_thai_502():
    _reset_quota_cache()
    with patch.object(
        line_service, "_call_with_quota_circuit", new=AsyncMock(side_effect=OSError("LINE down"))
    ), pytest.raises(HTTPException) as exc:
        await admin_bookings.get_line_quota(_staff=SimpleNamespace(id=2))
    assert exc.value.status_code == 502
    assert "LINE" in exc.value.detail
    _reset_quota_cache()


@pytest.mark.asyncio
async def test_line_raise_after_email_success_still_reports_success():
    db = AsyncMock()
    booking = _booking(email="citizen@example.com")
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config(email_enabled=True, line_enabled=True))
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(return_value=True)
    ) as mail, patch.object(
        booking_notifications, "resolve_raw_for_push", new=AsyncMock(side_effect=RuntimeError("decrypt down"))
    ):
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace(id=7)) is True
    mail.assert_awaited_once()


@pytest.mark.asyncio
async def test_email_raise_does_not_block_line_push():
    db = AsyncMock()
    booking = _booking(email="citizen@example.com")
    with patch.object(
        booking_notifications, "load_booking_config", new=AsyncMock(return_value=_config(email_enabled=True, line_enabled=True))
    ), patch.object(
        booking_notifications, "send_booking_email", new=AsyncMock(side_effect=RuntimeError("smtp down"))
    ), patch.object(
        booking_notifications, "resolve_raw_for_push", new=AsyncMock(return_value="U1")
    ), patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock(return_value=None)
    ) as push:
        assert await booking_notifications.notify_booking_confirmed(db, booking, SimpleNamespace(id=7)) is True
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_remind_uses_the_real_line_gate():
    booking = _resend_stored_booking(email=None)
    db = _fake_reminder_db(booking)
    token = datetime.now(timezone.utc)
    with patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_service, "_encrypt_target", side_effect=lambda s: f"enc:{s}"
    ), patch.object(
        booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U1")
    ), patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock(return_value=None)
    ) as push:
        res = await booking_service.execute_scheduled_reminder(
            db, booking_id=booking.id, token=token, config=_config(line_enabled=True)
        )
    assert res.overall_outcome is DeliveryOutcome.SENT
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_remind_line_off_never_resolves_the_line_id():
    booking = _resend_stored_booking(email=None)
    db = _fake_reminder_db(booking)
    token = datetime.now(timezone.utc)
    with patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U1")
    ) as resolve, patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock()
    ) as push:
        res = await booking_service.execute_scheduled_reminder(
            db, booking_id=booking.id, token=token, config=_config(line_enabled=False)
        )
    assert res.overall_outcome is DeliveryOutcome.NOT_SENT
    resolve.assert_not_called()
    push.assert_not_called()


@pytest.mark.asyncio
async def test_missing_line_row_reads_off():
    async def _get_many(_db, keys):
        return {key: "" for key in keys}

    with patch.object(booking_settings.SettingsService, "get_many", new=staticmethod(_get_many)):
        config = await booking_settings._read_booking_config(AsyncMock())
    assert config.line_enabled is False


@pytest.mark.asyncio
async def test_malformed_line_row_reads_off():
    async def _get_many(_db, keys):
        return {key: ("bogus" if key == booking_settings.KEY_LINE_ENABLED else "") for key in keys}

    with patch.object(booking_settings.SettingsService, "get_many", new=staticmethod(_get_many)):
        config = await booking_settings._read_booking_config(AsyncMock())
    assert config.line_enabled is False


@pytest.mark.asyncio
async def test_truthy_line_row_reads_on():
    async def _get_many(_db, keys):
        return {key: ("yes" if key == booking_settings.KEY_LINE_ENABLED else "") for key in keys}

    with patch.object(booking_settings.SettingsService, "get_many", new=staticmethod(_get_many)):
        config = await booking_settings._read_booking_config(AsyncMock())
    assert config.line_enabled is True


@pytest.mark.asyncio
async def test_settings_audit_logs_both_channel_toggles():
    db = AsyncMock()
    payload = BookingSettingsIn(**_settings_payload(line_enabled=True))
    with patch.object(
        admin_bookings, "load_booking_config", new=AsyncMock(return_value=_full_config(line_enabled=False))
    ), patch.object(
        admin_bookings, "save_booking_config", new=AsyncMock(return_value=_full_config(line_enabled=True))
    ), patch.object(
        admin_bookings, "create_audit_log", new=AsyncMock()
    ) as audit:
        await admin_bookings.update_booking_settings(payload, db=db, admin=SimpleNamespace(id=2))
    assert audit.await_args.kwargs["details"]["line_enabled"] is True
    assert audit.await_args.kwargs["details"]["email_enabled"] is False


@pytest.mark.asyncio
async def test_line_quota_over_consumption_clamps_to_zero():
    _reset_quota_cache()
    with patch.object(
        line_service, "_call_with_quota_circuit",
        new=AsyncMock(side_effect=[SimpleNamespace(value=500), SimpleNamespace(total_usage=600)]),
    ):
        result = await admin_bookings.get_line_quota(_staff=SimpleNamespace(id=2))
    assert (result.quota, result.consumption, result.remaining) == (500, 600, 0)
    _reset_quota_cache()


def _resend_stored_booking(**overrides):
    values = {
        "id": 11,
        "service_type": "ปรึกษากฎหมาย",
        "service_topic": None,
        "booking_date": local_now().date() + timedelta(days=7),
        "booking_time": time(9, 30),
        "queue_number": "261019-002",
        "status": BookingStatus.CONFIRMED,
        "contact_name": "สมชาย ใจดี",
        "phone_number": "0812345678",
        "note": None,
        "email": "citizen@example.com",
        "reminder_sent_at": None,
        "reminder_failed_at": None,
        "reminder_claimed_at": None,
        "reminder_channels": [],
        "user": SimpleNamespace(id=7),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_resend_with_both_channels_off_records_failed_outcome():
    booking = _resend_stored_booking()
    db = _fake_reminder_db(booking)
    with patch.object(
        admin_bookings,
        "load_booking_config",
        new=AsyncMock(
            return_value=SimpleNamespace(
                resend_enabled=True, email_enabled=False, line_enabled=False
            )
        ),
    ), patch.object(
        admin_bookings.booking_service, "load_booking_for_reminder", new=AsyncMock(return_value=booking)
    ), patch.object(
        admin_bookings.booking_service,
        "claim_reminder_for_staff",
        new=AsyncMock(return_value=datetime(2026, 10, 26, 8, 30)),
    ), patch.object(
        booking_service, "_upsert_channel_row", new=AsyncMock()
    ), patch.object(
        booking_email, "send_booking_email", new=AsyncMock()
    ) as mail, patch.object(
        booking_notifications.line_service, "push_messages", new=AsyncMock()
    ) as push, patch.object(
        admin_bookings, "create_audit_log", new=AsyncMock()
    ) as audit, pytest.raises(HTTPException) as exc:
        await admin_bookings.resend_booking_reminder(booking_id=11, db=db, staff=SimpleNamespace(id=2))
    assert exc.value.status_code == 502
    mail.assert_not_awaited()
    push.assert_not_called()
    assert audit.await_args.kwargs["details"]["outcome"] == "FAILED"
    db.commit.assert_awaited()
