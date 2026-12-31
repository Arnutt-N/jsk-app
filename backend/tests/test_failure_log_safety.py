"""A05/A13: operational failure events must stay readable without carrying personal data."""

import asyncio
import logging
import smtplib
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from linebot.v3.messaging.exceptions import ApiException
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps
from app.api.v1.endpoints import admin_bookings
from app.core.config import settings
from app.core.logging_utils import correlation_ref, describe_error
from app.main import app
from app.models.booking import Booking, BookingStatus
from app.models.user import User, UserRole
from app.services import booking_email, booking_notifications
from app.services.delivery_outcome import DeliveryOutcome
from app.services.settings_service import SettingsService
from app.tasks import booking_reminder

MARKER = "r2safemarker"
CONTACT_NAME = f"{MARKER}-contact-name"
PHONE = "9" * 20
EMAIL = f"{MARKER}@example.invalid"
NOTE = f"{MARKER}-note"
SERVICE_TYPE = f"{MARKER}-service"
TOPIC = f"{MARKER}-topic"
QUEUE = f"{MARKER}-queue"
RAW_KEY = f"{MARKER}-idempotency-key"
LINE_ID = f"U{MARKER}rawlineid"
TARGET_DATE = date(2031, 3, 4)
TARGET_TIME = time(9, 0)

RAW_MARKERS = (CONTACT_NAME, PHONE, EMAIL, NOTE, SERVICE_TYPE, TOPIC, QUEUE, RAW_KEY, LINE_ID)


def _captured(caplog) -> str:
    formatter = logging.Formatter("%(levelname)s %(name)s %(message)s")
    return "\n".join(formatter.format(record) for record in caplog.records)


def _booking_with_contact() -> SimpleNamespace:
    return SimpleNamespace(
        id=4242,
        queue_number=QUEUE,
        service_type=SERVICE_TYPE,
        service_topic=TOPIC,
        booking_date=TARGET_DATE,
        booking_time=TARGET_TIME,
        contact_name=CONTACT_NAME,
        phone_number=PHONE,
        note=NOTE,
        email=EMAIL,
    )


class _FakeDriverError(Exception):
    def __init__(self, sqlstate: str, constraint_name: str) -> None:
        super().__init__("driver text with values")
        self.sqlstate = sqlstate
        self.constraint_name = constraint_name


def test_describe_error_keeps_codes_and_drops_values():
    kept = describe_error(_FakeDriverError("23505", "uq_bookings_idempotency_key"))
    assert "sqlstate=23505" in kept
    assert "constraint=uq_bookings_idempotency_key" in kept

    dropped = describe_error(_FakeDriverError(PHONE, PHONE))
    assert PHONE not in dropped
    assert "driver text with values" not in dropped


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (smtplib.SMTPRecipientsRefused({EMAIL: (550, f"<{EMAIL}> unknown".encode())}), "SMTPRecipientsRefused"),
        (smtplib.SMTPDataError(554, f"rejected for {EMAIL}".encode()), "SMTPDataError smtp=554"),
    ],
)
async def test_refused_email_is_logged_without_the_address(caplog, monkeypatch, error, code):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(booking_email.settings, "SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setattr(booking_email.settings, "SMTP_FROM", "desk@example.invalid")

    with patch.object(booking_email, "_send_sync", side_effect=error):
        assert await booking_email.send_booking_email(EMAIL, "s", "b") is False

    text = _captured(caplog)
    assert EMAIL not in text
    assert f"email.send_failed corr={correlation_ref(EMAIL)} err={code}" in text


def _database_error() -> IntegrityError:
    """SQLAlchemy prints the statement's bound values in str(exc)."""
    error = IntegrityError(
        "INSERT INTO booking_reminder_channels ...",
        {"payload_snapshot": f"{CONTACT_NAME} {PHONE}"},
        _FakeDriverError("23505", "uq_booking_channel"),
    )
    assert CONTACT_NAME in str(error)
    return error


@pytest.mark.asyncio
async def test_reminder_failure_names_the_booking_but_not_the_values(caplog):
    caplog.set_level(logging.DEBUG)
    config = SimpleNamespace(enabled=True, reminder_enabled=True, email_enabled=True, line_enabled=True)

    with (
        patch.object(booking_reminder, "load_booking_config", AsyncMock(return_value=config)),
        patch.object(booking_reminder, "reminder_window", return_value=(None, None)),
        patch.object(booking_reminder, "get_due_reminders", AsyncMock(return_value=[4242])),
        patch.object(booking_reminder, "claim_reminder", AsyncMock(side_effect=_database_error())),
    ):
        await booking_reminder._process_due_reminders(AsyncMock())

    text = _captured(caplog)
    assert sum(text.count(marker) for marker in RAW_MARKERS) == 0
    assert "booking.reminder.failed booking=4242 err=_FakeDriverError sqlstate=23505" in text


@pytest.mark.asyncio
async def test_reminder_scheduler_error_logs_no_values(caplog):
    caplog.set_level(logging.DEBUG)

    with (
        patch.object(booking_reminder, "AsyncSessionLocal", side_effect=_database_error()),
        patch.object(booking_reminder.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await booking_reminder.run_booking_reminders()

    text = _captured(caplog)
    assert sum(text.count(marker) for marker in RAW_MARKERS) == 0
    assert "booking.reminder.scheduler_failed" in text


@pytest.mark.asyncio
async def test_confirmation_that_no_channel_delivered_names_the_booking(caplog):
    """send_booking_email swallows the provider error, so only this line ties it to a booking."""
    caplog.set_level(logging.DEBUG)
    config = SimpleNamespace(line_enabled=False, email_enabled=True)
    booking = _booking_with_contact()
    with (
        patch.object(booking_notifications, "load_booking_config", AsyncMock(return_value=config)),
        patch.object(booking_notifications, "send_booking_email", AsyncMock(return_value=DeliveryOutcome.UNKNOWN)),
    ):
        assert await booking_notifications.notify_booking_confirmed(AsyncMock(), booking, None) is False

    text = _captured(caplog)
    assert sum(text.count(marker) for marker in RAW_MARKERS) == 0
    assert "booking.notify.email_failed booking=4242 err=unknown" in text


async def _cleanup(Session, admin_id, walkin_before, email_before) -> None:
    async with Session() as session:
        user_ids = (
            (await session.execute(select(Booking.user_id).where(Booking.idempotency_key == RAW_KEY))).scalars().all()
        )
        await session.execute(delete(Booking).where(Booking.idempotency_key == RAW_KEY))
        ids = [i for i in user_ids if i is not None]
        if admin_id is not None:
            ids.append(admin_id)
        if ids:
            await session.execute(delete(User).where(User.id.in_(ids)))
        if walkin_before is not None:
            await SettingsService.set_setting(session, "booking_walkin_enabled", walkin_before)
        if email_before is not None:
            await SettingsService.set_setting(session, "booking_email_enabled", email_before)
        await session.commit()


@pytest.mark.asyncio
async def test_walkin_integrity_failure_logs_no_raw_values(caplog):
    caplog.set_level(logging.DEBUG)
    engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    saved_overrides = dict(app.dependency_overrides)
    walkin_before = email_before = admin_id = None

    try:
        async with Session() as session:
            walkin_before = await SettingsService.get_setting(session, "booking_walkin_enabled", "")
            email_before = await SettingsService.get_setting(session, "booking_email_enabled", "")
            await SettingsService.set_setting(session, "booking_walkin_enabled", "true")
            await SettingsService.set_setting(session, "booking_email_enabled", "true")
            admin = User(
                username=f"{MARKER}-admin",
                display_name="R2 Admin",
                role=UserRole.ADMIN,
                is_active=True,
            )
            session.add(admin)
            await session.commit()
            admin_id = admin.id
    except BaseException:
        await _cleanup(Session, admin_id, walkin_before, email_before)
        await engine.dispose()
        raise

    winner_id = None

    async def _conflicting_create(db, **kwargs):
        """A concurrent counter submit wins the key; our insert then fails on it."""
        nonlocal winner_id
        async with Session() as winner:
            winner_user = User(display_name=f"{MARKER}-winner")
            winner.add(winner_user)
            await winner.flush()
            won = Booking(
                user_id=winner_user.id,
                service_type=SERVICE_TYPE,
                service_topic=TOPIC,
                booking_date=TARGET_DATE,
                booking_time=TARGET_TIME,
                queue_number=QUEUE,
                status=BookingStatus.CONFIRMED,
                contact_name=CONTACT_NAME,
                phone_number=PHONE,
                note=NOTE,
                email=EMAIL,
                idempotency_key=RAW_KEY,
            )
            winner.add(won)
            await winner.commit()
        winner_id = won.id

        db.add(
            Booking(
                user_id=kwargs["user_id"],
                service_type=kwargs["service_type"],
                service_topic=kwargs["service_topic"],
                booking_date=kwargs["booking_date"],
                booking_time=kwargs["booking_time"],
                queue_number=QUEUE,
                status=BookingStatus.CONFIRMED,
                contact_name=kwargs["contact_name"],
                phone_number=kwargs["phone_number"],
                note=kwargs["note"],
                email=kwargs["email"],
                idempotency_key=kwargs["idempotency_key"],
            )
        )
        await db.flush()
        raise AssertionError("the unique key did not reject the duplicate insert")

    async def _fresh_get_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[deps.get_db] = _fresh_get_db
    app.dependency_overrides[deps.get_current_staff] = lambda: SimpleNamespace(
        id=admin_id, username="r2", display_name="R2", role=UserRole.ADMIN
    )
    try:
        client = TestClient(app, raise_server_exceptions=False)
        try:
            with patch.object(
                admin_bookings.booking_service,
                "create_booking",
                AsyncMock(side_effect=_conflicting_create),
            ):
                response = client.post(
                    "/api/v1/admin/bookings",
                    json={
                        "service_type": SERVICE_TYPE,
                        "service_topic": TOPIC,
                        "booking_date": TARGET_DATE.isoformat(),
                        "booking_time": TARGET_TIME.isoformat(),
                        "contact_name": CONTACT_NAME,
                        "phone_number": PHONE,
                        "note": NOTE,
                        "email": EMAIL,
                        "idempotency_key": RAW_KEY,
                    },
                )
        finally:
            client.close()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)

    try:
        assert response.status_code == 201, response.text
        assert response.json()["id"] == winner_id
        text = _captured(caplog)
        assert sum(text.count(marker) for marker in RAW_MARKERS) == 0
        assert "Traceback" not in text
        assert "booking.walkin.integrity_failure" in text
        assert correlation_ref(RAW_KEY) in text
        assert "sqlstate=23505 constraint=ix_bookings_idempotency_key" in text
        async with Session() as session:
            keys = (await session.execute(select(Booking.id).where(Booking.idempotency_key == RAW_KEY))).scalars().all()
            assert keys == [winner_id]
            rolled_back = (
                (await session.execute(select(User.id).where(User.display_name == CONTACT_NAME))).scalars().all()
            )
            assert rolled_back == []
    finally:
        await _cleanup(Session, admin_id, walkin_before, email_before)
        await engine.dispose()


@pytest.mark.asyncio
async def test_delivery_failure_events_log_no_contact_values(caplog):
    caplog.set_level(logging.DEBUG)
    booking = _booking_with_contact()
    user = SimpleNamespace(id=777)
    config = SimpleNamespace(line_enabled=True, email_enabled=True)

    async def _email_failure(*args, **kwargs):
        raise RuntimeError(f"550 5.1.1 <{EMAIL}>: recipient {CONTACT_NAME} rejected")

    async def _line_failure(*args, **kwargs):
        error = ApiException(status=429, reason="Too Many Requests")
        error.body = f'{{"to":"{LINE_ID}","messages":[{{"altText":"{QUEUE}"}}]}}'
        raise error

    async def _telegram_failure(*args, **kwargs):
        raise RuntimeError(f"telegram rejected: {CONTACT_NAME} {PHONE}")

    class _FailingSession:
        async def __aenter__(self):
            raise RuntimeError(f"pool exhausted for {CONTACT_NAME}")

        async def __aexit__(self, *args):
            return False

    with (
        patch.object(booking_notifications, "load_booking_config", AsyncMock(return_value=config)),
        patch.object(booking_notifications, "send_booking_email", AsyncMock(side_effect=_email_failure)),
        patch.object(booking_notifications, "resolve_raw_for_push", AsyncMock(return_value=LINE_ID)),
        patch.object(booking_notifications.line_service, "push_messages", AsyncMock(side_effect=_line_failure)),
        patch.object(
            booking_notifications.telegram_service, "send_alert_message", AsyncMock(side_effect=_telegram_failure)
        ),
    ):
        assert await booking_notifications.notify_booking_confirmed(AsyncMock(), booking, user) is False
        await booking_notifications.notify_staff_new_booking(AsyncMock(), booking)
        email_outcome, email_reason = await booking_notifications.send_email_channel(EMAIL, subject="s", body="b")
        snapshot = booking_notifications.build_line_reminder_snapshot(booking)
        line_outcome, line_reason = await booking_notifications.send_line_channel(
            LINE_ID,
            alt_text=snapshot["alt_text"],
            contents=snapshot["contents"],
        )

    with (
        patch.object(booking_notifications, "load_booking_config", AsyncMock(return_value=config)),
        patch.object(booking_notifications, "send_booking_email", AsyncMock(side_effect=_email_failure)),
        patch.object(booking_notifications, "resolve_raw_for_push", AsyncMock(return_value=None)),
    ):
        assert await booking_notifications.notify_booking_confirmed(AsyncMock(), booking, user) is False

    with patch.object(
        booking_notifications,
        "load_booking_config",
        AsyncMock(side_effect=RuntimeError(f"config down {CONTACT_NAME}")),
    ):
        assert await booking_notifications.notify_booking_confirmed(AsyncMock(), booking, user) is False

    with patch.object(booking_notifications, "AsyncSessionLocal", lambda: _FailingSession()):
        await booking_notifications.notify_chat_booking(booking.id)

    assert email_reason is not None
    assert line_reason is not None
    assert email_outcome is not None
    # The reason is stored in booking_reminder_channels.last_error, so it must
    # stay as safe as the log line.
    for reason in (email_reason, line_reason):
        assert sum(reason.count(marker) for marker in RAW_MARKERS) == 0

    text = _captured(caplog)
    assert sum(text.count(marker) for marker in RAW_MARKERS) == 0
    assert "Traceback" not in text
    for event in (
        "booking.notify.email_failed",
        "booking.notify.line_push_failed",
        "booking.notify.failed",
        "booking.notify.no_line_target",
        "booking.notify.chat_announce_failed",
        "booking.notify.telegram_failed",
    ):
        # One reference for the whole trail, the same one the booking task logs.
        assert f"{event} booking={booking.id}" in text, event
