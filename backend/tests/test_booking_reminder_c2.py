from __future__ import annotations

import uuid
from datetime import date, datetime, time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.models.booking import Booking, BookingReminderChannel, BookingStatus
from app.models.user import User, UserRole
from app.services import booking_notifications, booking_service
from app.services.booking_service import (
    CHANNEL_EMAIL,
    CHANNEL_LINE,
    BookingConfig,
    ChannelSendPlan,
    ReminderUnit,
)
from app.services.delivery_outcome import DeliveryOutcome
from app.services.user_identity_service import populate_surrogate


def _fresh_engine():
    assert not settings.is_remote_database, "Refusing to run against a remote database"
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


def _config(*, email_enabled: bool, line_enabled: bool) -> BookingConfig:
    return BookingConfig(
        enabled=True,
        service_types=("ปรึกษากฎหมาย",),
        slot_minutes=30,
        slot_capacity=3,
        advance_days=14,
        blackout_dates=frozenset(),
        reminder_enabled=True,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
        email_enabled=email_enabled,
        line_enabled=line_enabled,
    )


async def _seed_booking(
    Session,
    *,
    booking_date: date,
    booking_time: time,
    with_line: bool = True,
    email: str | None = "citizen@example.test",
):
    marker = uuid.uuid4().hex[:10]
    async with Session() as db:
        user = User(
            display_name=f"c2-{marker}",
            role=UserRole.USER,
            friend_status="ACTIVE",
            is_active=True,
        )
        if with_line:
            populate_surrogate(user, f"U{uuid.uuid4().hex}")
        db.add(user)
        await db.flush()
        booking = Booking(
            user_id=user.id,
            service_type="ปรึกษากฎหมาย",
            booking_date=booking_date,
            booking_time=booking_time,
            queue_number=f"C2-{marker}",
            status=BookingStatus.CONFIRMED,
            email=email,
            idempotency_key=f"C2-{marker}",
        )
        db.add(booking)
        await db.flush()
        ids = (booking.id, user.id)
        await db.commit()
    return ids


async def _cleanup(Session, booking_id: int, user_id: int) -> None:
    async with Session() as db:
        await db.execute(delete(Booking).where(Booking.id == booking_id))
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


@pytest.mark.asyncio
async def test_get_due_reminders_emits_sargable_date_bounds_across_midnight():
    captured_sql: list[str] = []

    class _FakeResult:
        def scalars(self):
            class _S:
                def all(self):
                    return []

            return _S()

    class _FakeDb:
        async def execute(self, stmt):
            captured_sql.append(str(stmt))
            return _FakeResult()

    window_start = datetime(2026, 12, 20, 23, 30)
    window_end = datetime(2026, 12, 21, 0, 30)
    await booking_service.get_due_reminders(
        _FakeDb(), window_start=window_start, window_end=window_end
    )
    sql = captured_sql[0]
    assert "bookings.booking_date >=" in sql
    assert "bookings.booking_date <=" in sql


@pytest.mark.asyncio
async def test_get_due_reminders_includes_midnight_boundary_rows():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    b1_id, u1_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(23, 45)
    )
    b2_id, u2_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 21), booking_time=time(0, 15)
    )
    try:
        async with Session() as db:
            due = await booking_service.get_due_reminders(
                db,
                window_start=datetime(2026, 12, 20, 23, 30),
                window_end=datetime(2026, 12, 21, 0, 30),
            )
            assert b1_id in due
            assert b2_id in due
    finally:
        await _cleanup(Session, b1_id, u1_id)
        await _cleanup(Session, b2_id, u2_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_claim_reminder_disables_orm_synchronize_session():
    captured_options: list[dict] = []

    class _FakeResult:
        def scalar_one_or_none(self):
            return None

    class _FakeDb:
        async def execute(self, stmt):
            captured_options.append(dict(stmt.get_execution_options()))
            return _FakeResult()

    await booking_service.claim_reminder(_FakeDb(), booking_id=1)
    assert captured_options[0].get("synchronize_session") is False


def _record_sql(engine):
    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.strip().lower().split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return statements, lambda: event.remove(
        engine.sync_engine, "before_cursor_execute", _listener
    )


@pytest.mark.asyncio
async def test_prepare_claimed_channels_never_emits_separate_user_select():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with patch.object(booking_service, "local_now", return_value=now):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                stmts, detach = _record_sql(engine)
                try:
                    booking, plans, _, _ = await booking_service._prepare_claimed_channels(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=False, line_enabled=True),
                        initiated_by_staff=False,
                        confirm_uncertain=False,
                    )
                finally:
                    detach()
                await db.commit()

                assert booking is not None
                assert len(plans) == 1 and plans[0].channel == CHANNEL_LINE
                assert not any("from users" in s for s in stmts), stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_prepare_claimed_channels_skips_user_join_when_line_disabled():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with patch.object(booking_service, "local_now", return_value=now):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                stmts, detach = _record_sql(engine)
                try:
                    booking, plans, _, _ = await booking_service._prepare_claimed_channels(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=True, line_enabled=False),
                        initiated_by_staff=False,
                        confirm_uncertain=False,
                    )
                finally:
                    detach()
                await db.commit()

                assert booking is not None
                assert len(plans) == 1 and plans[0].channel == CHANNEL_EMAIL
                assert not any("users" in s for s in stmts), stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_execute_scheduled_reminder_skips_channel_select_in_finalize():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with (
            patch.object(booking_service, "local_now", return_value=now),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
        ):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                stmts, detach = _record_sql(engine)
                try:
                    res = await booking_service.execute_scheduled_reminder(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=False, line_enabled=True),
                    )
                finally:
                    detach()

                assert res.overall_outcome is DeliveryOutcome.SENT
                channel_selects = [
                    s
                    for s in stmts
                    if s.startswith("select") and "from booking_reminder_channels" in s
                ]
                assert len(channel_selects) == 1, stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_preserves_other_channel_when_summaries_omitted():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    prior_time = datetime(2026, 12, 20, 8, 0, tzinfo=booking_service.timezone.utc)
    try:
        with patch.object(booking_service, "local_now", return_value=now):
            async with Session() as db:
                db.add(
                    BookingReminderChannel(
                        booking_id=booking_id,
                        channel=CHANNEL_EMAIL,
                        outcome="SENT",
                        delivered_at=prior_time,
                    )
                )
                await db.commit()

                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                plans = [
                    ChannelSendPlan(
                        channel=CHANNEL_LINE,
                        recipient="U1",
                        payload={"alt_text": "t", "contents": {}},
                        attempt_id="k1",
                    )
                ]
                won, _, _ = await booking_service._finalize_claimed_channels(
                    db,
                    booking_id=booking_id,
                    token=token,
                    plans=plans,
                    fresh_results={CHANNEL_LINE: (DeliveryOutcome.SENT, None)},
                    pre_resolved={},
                    prior_sent_at={},
                    prior_booking_sent_at=prior_time,
                )
                assert won is True
                await db.commit()

                row = (
                    await db.execute(
                        select(
                            Booking.reminder_email_outcome,
                            Booking.reminder_email_sent_at,
                            Booking.reminder_line_outcome,
                        ).where(Booking.id == booking_id)
                    )
                ).one()
                assert row.reminder_email_outcome == "SENT"
                assert row.reminder_email_sent_at == prior_time
                assert row.reminder_line_outcome == "SENT"
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_email_and_line_reminder_batches_channel_upserts_to_seven_sql():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with (
            patch.object(booking_service, "local_now", return_value=now),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
        ):
            async with Session() as db:
                stmts, detach = _record_sql(engine)
                try:
                    token = await booking_service.claim_reminder(db, booking_id)
                    await db.commit()
                    assert token is not None
                    res = await booking_service.execute_scheduled_reminder(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=True, line_enabled=True),
                    )
                finally:
                    detach()

                assert res.overall_outcome is DeliveryOutcome.SENT
                upserts = [
                    s
                    for s in stmts
                    if s.startswith("insert into booking_reminder_channels")
                ]
                assert len(upserts) == 2, stmts
                assert len(stmts) == 7, stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mixed_finalize_outcomes_keep_distinct_channel_semantics(caplog):
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with (
            patch.object(booking_service, "local_now", return_value=now),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.UNKNOWN, "timeout")),
            ),
        ):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None
                res = await booking_service.execute_scheduled_reminder(
                    db,
                    booking_id=booking_id,
                    token=token,
                    config=_config(email_enabled=True, line_enabled=True),
                )
                assert res.channel_outcomes == {
                    CHANNEL_EMAIL: DeliveryOutcome.SENT,
                    CHANNEL_LINE: DeliveryOutcome.UNKNOWN,
                }
                rows = (
                    await db.execute(
                        select(BookingReminderChannel).where(
                            BookingReminderChannel.booking_id == booking_id
                        )
                    )
                ).scalars().all()
                by_ch = {r.channel: r for r in rows}
                assert by_ch[CHANNEL_EMAIL].outcome == "SENT"
                assert by_ch[CHANNEL_EMAIL].delivered_at is not None
                assert by_ch[CHANNEL_EMAIL].attempt_id is None
                assert by_ch[CHANNEL_LINE].outcome == "UNKNOWN"
                assert by_ch[CHANNEL_LINE].delivered_at is None
                assert by_ch[CHANNEL_LINE].attempt_id is not None
                assert by_ch[CHANNEL_LINE].last_error == "timeout"
                events = [r.getMessage() for r in caplog.records if "booking.reminder." in r.getMessage()]
                assert events == [
                    f"booking.reminder.channel_failed booking={booking_id} channel={CHANNEL_LINE} "
                    "outcome=UNKNOWN err=timeout"
                ]
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


def test_partial_due_active_index_matches_migration_spec():
    import importlib.util
    from pathlib import Path

    idx = next(
        (i for i in Booking.__table__.indexes if i.name == "ix_bookings_reminder_due_active"),
        None,
    )
    assert idx is not None
    assert [c.name for c in idx.columns] == ["booking_date", "booking_time"]
    assert idx.unique is False

    # Existing index must stay intact for test_booking_model.py and alembic parity.
    assert any(i.name == "ix_bookings_reminder_due" for i in Booking.__table__.indexes)

    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "20261220_01_booking_reminder_due_partial_idx.py"
    )
    spec = importlib.util.spec_from_file_location("_bk_rem_idx_mig", mig_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "20261220_01_bk_rem_idx"
    assert module.down_revision == "20261129_03_bk_rem"
