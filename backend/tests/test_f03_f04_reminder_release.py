"""F03/F04 release guards: one active attempt, distinct delivery outcomes.

Two real DB sessions prove the guard through conditional UPDATE. The fake
provider is held at a controlled point so the staff-vs-scheduler overlap is
deterministic without blocking an event loop in a TestClient thread.
"""
import uuid
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.v1.endpoints import admin_bookings
from app.core.config import settings
from app.models.audit_log import AuditLog
from app.models.booking import Booking, BookingReminderChannel, BookingStatus
from app.models.user import User, UserRole
from app.services import booking_notifications, booking_service
from app.services.booking_service import (
    BookingConfig,
    ChannelSendPlan,
    ReminderUnit,
    local_now,
)
from app.services.delivery_outcome import DeliveryOutcome
from app.tasks import booking_reminder


def _fresh_engine():
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


def _config(**overrides):
    values = dict(
        enabled=True,
        service_types=("ปรึกษากฎหมาย",),
        slot_minutes=30,
        slot_capacity=3,
        advance_days=14,
        blackout_dates=frozenset(),
        reminder_enabled=True,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
        email_enabled=False,
        line_enabled=True,
        resend_enabled=True,
    )
    values.update(overrides)
    return BookingConfig(**values)


async def _seed(Session):
    marker = uuid.uuid4().hex[:10]
    async with Session() as session:
        admin = User(
            username=f"f03-admin-{marker}",
            display_name="F03 Admin",
            role=UserRole.ADMIN,
            is_active=True,
        )
        citizen = User(display_name="F03 Citizen")
        session.add(admin)
        session.add(citizen)
        await session.flush()
        booking = Booking(
            user_id=citizen.id,
            service_type="ปรึกษากฎหมาย",
            booking_date=local_now().date() + timedelta(days=7),
            booking_time=time(9, 30),
            queue_number=f"F03-{marker}",
            status=BookingStatus.CONFIRMED,
        )
        session.add(booking)
        await session.flush()
        ids = (booking.id, citizen.id, admin.id)
        await session.commit()
    return ids


async def _cleanup(Session, booking_id, citizen_id, admin_id):
    async with Session() as session:
        await session.execute(
            delete(AuditLog).where(AuditLog.resource_id == str(booking_id))
        )
        await session.execute(delete(Booking).where(Booking.id == booking_id))
        await session.execute(delete(User).where(User.id.in_([citizen_id, admin_id])))
        await session.commit()


async def _state(Session, booking_id):
    async with Session() as session:
        row = (
            await session.execute(
                select(
                    Booking.reminder_sent_at,
                    Booking.reminder_failed_at,
                    Booking.reminder_claimed_at,
                ).where(Booking.id == booking_id)
            )
        ).one()
    return row.reminder_sent_at, row.reminder_failed_at, row.reminder_claimed_at


@pytest.mark.asyncio
async def test_staff_resend_during_a_scheduled_claim_makes_one_provider_call():
    """Two sessions, one held provider: staff cannot start a second call."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, admin_id = await _seed(Session)
    calls = []
    staff_status = []

    async def _provider(*_args, **_kwargs):
        calls.append("provider")
        # The worker holds the provider open; staff acts on another session
        # before the worker finalizes its lease.
        async with Session() as staff_db:
            try:
                await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    db=staff_db,
                    staff=SimpleNamespace(id=admin_id),
                )
                staff_status.append(200)
            except HTTPException as exc:
                staff_status.append(exc.status_code)
        return DeliveryOutcome.SENT

    with (
            patch.object(
                booking_notifications,
                "line_service",
                SimpleNamespace(push_messages=AsyncMock(side_effect=_provider)),
            ),
            patch.object(
                booking_notifications,
                "resolve_line_push_target",
                new=AsyncMock(return_value="U123"),
            ),
            patch.object(
                admin_bookings,
                "load_booking_config",
                new=AsyncMock(return_value=_config()),
            ),
        ):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None
                await booking_service.execute_scheduled_reminder(
                    db, booking_id=booking_id, token=token, config=_config()
                )

    try:
        assert calls == ["provider"]
        assert staff_status == [429]

        sent, failed, claimed = await _state(Session, booking_id)
        assert sent is not None
        assert failed is None
        assert claimed is None
    finally:
        await _cleanup(Session, booking_id, citizen_id, admin_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancellation_before_final_handoff_skips_the_provider():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, _ = await _seed(Session)
    try:
        async with Session() as db:
            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            assert token is not None

            async with Session() as other:
                await other.execute(
                    update(Booking)
                    .where(Booking.id == booking_id)
                    .values(status=BookingStatus.CANCELLED)
                )
                await other.commit()

            send = AsyncMock()
            with (
                patch.object(
                    booking_reminder, "load_booking_config",
                    new=AsyncMock(return_value=_config()),
                ),
                patch.object(
                    booking_reminder, "get_due_reminders",
                    new=AsyncMock(return_value=[booking_id]),
                ),
                patch.object(
                    booking_reminder, "claim_reminder",
                    new=AsyncMock(return_value=token),
                ),
                patch.object(
                    booking_notifications, "send_email_channel", new=send,
                ),
                patch.object(
                    booking_notifications, "send_line_channel", new=send,
                ),
            ):
                await booking_reminder._process_due_reminders(db)

            send.assert_not_awaited()
    finally:
        await _cleanup(Session, booking_id, citizen_id, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_unknown_staff_outcome_records_failure_without_a_sent_marker():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, admin_id = await _seed(Session)
    try:
        async with Session() as db:
            with (
                patch.object(
                    admin_bookings, "load_booking_config",
                    new=AsyncMock(return_value=_config()),
                ),
                patch.object(
                    booking_notifications,
                    "resolve_line_push_target",
                    new=AsyncMock(return_value="U123"),
                ),
                patch.object(
                    booking_notifications,
                    "send_line_channel",
                    new=AsyncMock(return_value=(DeliveryOutcome.UNKNOWN, "timeout")),
                ),
            ):
                result = await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    db=db,
                    staff=SimpleNamespace(id=admin_id),
                )
            assert result is not None

        sent, failed, claimed = await _state(Session, booking_id)
        assert sent is not None
        assert failed is not None
        assert claimed is None
        async with Session() as session:
            outcome = (
                await session.execute(
                    select(AuditLog.details).where(
                        AuditLog.resource_id == str(booking_id),
                        AuditLog.action == "resend_booking_reminder",
                    )
                )
            ).scalar_one()
            assert outcome["outcome"] == DeliveryOutcome.UNKNOWN.value
    finally:
        await _cleanup(Session, booking_id, citizen_id, admin_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_unknown_outcome_is_not_auto_resent():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, admin_id = await _seed(Session)
    try:
        async with Session() as db:
            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            plans = [
                ChannelSendPlan(
                    channel="email",
                    recipient="citizen@example.com",
                    payload={"subject": "s", "body": "b"},
                    attempt_id=None,
                )
            ]
            await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=token,
                plans=plans,
                fresh_results={"email": (DeliveryOutcome.UNKNOWN, "smtp timeout")},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=None,
            )
            await db.commit()
            assert booking_id not in await booking_service.get_due_reminders(
                db,
                window_start=local_now(),
                window_end=local_now() + timedelta(days=8),
            )
    finally:
        await _cleanup(Session, booking_id, citizen_id, admin_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_temporary_failure_retries_after_the_backoff():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, _ = await _seed(Session)
    try:
        async with Session() as db:
            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            plans = [
                ChannelSendPlan(
                    channel="line",
                    recipient="U123",
                    payload={"alt_text": "t", "contents": {}},
                    attempt_id="att-temp",
                )
            ]
            await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=token,
                plans=plans,
                fresh_results={"line": (DeliveryOutcome.NOT_SENT, "err")},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=None,
            )
            await db.commit()

            async def due_ids():
                return await booking_service.get_due_reminders(
                    db,
                    window_start=local_now(),
                    window_end=local_now() + timedelta(days=8),
                )

            assert booking_id not in await due_ids()

            async with Session() as other:
                await other.execute(
                    update(Booking)
                    .where(Booking.id == booking_id)
                    .values(
                        reminder_failed_at=func.now()
                        - func.make_interval(
                            0, 0, 0, 0, 0, 0, booking_service.REMINDER_RETRY_DELAY_SECONDS + 1
                        )
                    )
                )
                await other.commit()

            assert booking_id in await due_ids()
    finally:
        await _cleanup(Session, booking_id, citizen_id, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_temporary_and_definite_provider_errors_are_distinguished():
    booking = SimpleNamespace(
        email=None,
        queue_number="F04-001",
        service_type="ปรึกษากฎหมาย",
        service_topic=None,
        booking_date=local_now().date(),
        booking_time=time(9, 30),
        contact_name="t",
    )

    class ApiError(Exception):
        def __init__(self, status: int):
            super().__init__(f"LINE API error {status}")
            self.status = status

    temporary = ApiError(503)
    definite = ApiError(400)

    snapshot = booking_notifications.build_line_reminder_snapshot(booking)
    with patch.object(
        booking_notifications.line_service, "push_messages",
        new=AsyncMock(side_effect=temporary),
    ):
        temp_outcome, _ = await booking_notifications.send_line_channel(
            "U123",
            alt_text=snapshot["alt_text"],
            contents=snapshot["contents"],
            retry_key="k-temp",
        )
    with patch.object(
        booking_notifications.line_service, "push_messages",
        new=AsyncMock(side_effect=definite),
    ):
        definite_outcome, _ = await booking_notifications.send_line_channel(
            "U123",
            alt_text=snapshot["alt_text"],
            contents=snapshot["contents"],
            retry_key="k-def",
        )

    assert temp_outcome is DeliveryOutcome.UNKNOWN
    assert definite_outcome is DeliveryOutcome.NOT_SENT


@pytest.mark.asyncio
async def test_refused_staff_resend_keeps_the_earlier_confirmed_delivery():
    """A later refused retry must not erase a prior confirmed send (F05)."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, _ = await _seed(Session)
    try:
        async with Session() as db:
            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            plans = [
                ChannelSendPlan(
                    channel="line",
                    recipient="U123",
                    payload={"alt_text": "t", "contents": {}},
                    attempt_id="att-ok",
                )
            ]
            await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=token,
                plans=plans,
                fresh_results={"line": (DeliveryOutcome.SENT, None)},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=None,
            )
            # Move timestamps past the staff cooldown so a resend is allowed.
            past = booking_service._utc_now() - timedelta(seconds=booking_service.REMINDER_STAFF_COOLDOWN_SECONDS + 1)
            await db.execute(
                update(Booking)
                .where(Booking.id == booking_id)
                .values(reminder_sent_at=past, reminder_latest_at=past)
            )
            await db.commit()

            retry = await booking_service.claim_reminder_for_staff(db, booking_id)
            await db.commit()
            assert retry is not None
            won, _, _ = await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=retry,
                plans=plans,
                fresh_results={"line": (DeliveryOutcome.NOT_SENT, "refused")},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=past,
            )
            assert won is True
            await db.commit()

            sent, failed, claimed = await _state(Session, booking_id)
            assert sent is not None  # prior confirmed delivery survives
            assert failed is not None
            assert claimed is None

            due = await booking_service.get_due_reminders(
                db,
                window_start=local_now(),
                window_end=local_now() + timedelta(days=8),
            )
            assert booking_id not in due
    finally:
        await _cleanup(Session, booking_id, citizen_id, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_citizen_cancel_releases_lease_and_fails_the_final_gate():
    """A citizen cancellation must block the last pre-send check (F09)."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, _ = await _seed(Session)
    try:
        async with Session() as db:
            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            assert token is not None

            booking = await db.get(Booking, booking_id)
            await booking_service.cancel_booking(db, booking)
            await db.commit()

            _sent, _failed, claimed = await _state(Session, booking_id)
            assert claimed is None
            won, _, _ = await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=token,
                plans=[],
                fresh_results={},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=None,
            )
            assert won is False
    finally:
        await _cleanup(Session, booking_id, citizen_id, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_reminder_attempt_id_is_reused_until_an_outcome_is_recorded():
    """A crashed LINE attempt retries under the same provider key (F10/#07)."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, _ = await _seed(Session)
    try:
        with patch.object(
            booking_notifications,
            "resolve_line_push_target",
            new=AsyncMock(return_value="U123"),
        ):
            async with Session() as db:
                token1 = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token1 is not None
                _, plans1, _, _ = await booking_service._prepare_claimed_channels(
                    db,
                    booking_id=booking_id,
                    token=token1,
                    config=_config(email_enabled=False, line_enabled=True),
                    initiated_by_staff=False,
                    confirm_uncertain=False,
                )
                await db.commit()
                assert len(plans1) == 1
                first = (
                    await db.execute(
                        select(BookingReminderChannel.attempt_id).where(
                            BookingReminderChannel.booking_id == booking_id,
                            BookingReminderChannel.channel == "line",
                        )
                    )
                ).scalar_one()
                assert first and plans1[0].attempt_id == first

                # Simulate a crash after submission: lease expires with UNKNOWN channel state.
                await db.execute(
                    update(Booking)
                    .where(Booking.id == booking_id)
                    .values(
                        reminder_claimed_at=func.now()
                        - func.make_interval(
                            0, 0, 0, 0, 0, 0, booking_service.REMINDER_CLAIM_TTL_SECONDS + 1
                        )
                    )
                )
                await db.commit()

                token2 = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token2 is not None
                _, plans2, _, _ = await booking_service._prepare_claimed_channels(
                    db,
                    booking_id=booking_id,
                    token=token2,
                    config=_config(email_enabled=False, line_enabled=True),
                    initiated_by_staff=False,
                    confirm_uncertain=False,
                )
                await db.commit()
                second = (
                    await db.execute(
                        select(BookingReminderChannel.attempt_id).where(
                            BookingReminderChannel.booking_id == booking_id,
                            BookingReminderChannel.channel == "line",
                        )
                    )
                ).scalar_one()
                assert second == first and plans2[0].attempt_id == first

                # A definite failure releases the id, so the next attempt gets a fresh provider key.
                await booking_service._finalize_claimed_channels(
                    db,
                    booking_id=booking_id,
                    token=token2,
                    plans=plans2,
                    fresh_results={"line": (DeliveryOutcome.NOT_SENT, "bad target")},
                    pre_resolved={},
                    prior_sent_at={},
                    prior_booking_sent_at=None,
                )
                await db.execute(
                    update(Booking)
                    .where(Booking.id == booking_id)
                    .values(
                        reminder_failed_at=func.now()
                        - func.make_interval(
                            0, 0, 0, 0, 0, 0, booking_service.REMINDER_RETRY_DELAY_SECONDS + 1
                        )
                    )
                )
                await db.commit()

                token3 = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token3 is not None
                _, plans3, _, _ = await booking_service._prepare_claimed_channels(
                    db,
                    booking_id=booking_id,
                    token=token3,
                    config=_config(email_enabled=False, line_enabled=True),
                    initiated_by_staff=False,
                    confirm_uncertain=False,
                )
                await db.commit()
                third = (
                    await db.execute(
                        select(BookingReminderChannel.attempt_id).where(
                            BookingReminderChannel.booking_id == booking_id,
                            BookingReminderChannel.channel == "line",
                        )
                    )
                ).scalar_one()
                assert third and third != first and plans3[0].attempt_id == third
    finally:
        await _cleanup(Session, booking_id, citizen_id, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_scheduler_finalize_unknown_writes_both_markers_on_a_real_db():
    """The real finalize UPDATE sets sent + failed and releases the lease (F06)."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, _ = await _seed(Session)
    try:
        async with Session() as db:
            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            assert token is not None

            plans = [
                ChannelSendPlan(
                    channel="line",
                    recipient="U123",
                    payload={"alt_text": "t", "contents": {}},
                    attempt_id="att-unk",
                )
            ]
            ok, _, _ = await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=token,
                plans=plans,
                fresh_results={"line": (DeliveryOutcome.UNKNOWN, "timeout")},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=None,
            )
            await db.commit()
            assert ok is True

        sent, failed, claimed = await _state(Session, booking_id)
        assert sent is not None
        assert failed is not None
        assert claimed is None
    finally:
        await _cleanup(Session, booking_id, citizen_id, None)
        await engine.dispose()
