"""Real PostgreSQL 16 + Redis 7 verification suite for Unit 3 fixes (#06, #07, #10, #11, perf)."""
import asyncio
import hashlib
import uuid
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.v1.endpoints import admin_bookings, admin_users
from app.api.v1.endpoints import auth as auth_endpoints
from app.core.config import settings
from app.core.redis_client import redis_client
from app.core.security import get_password_hash_async, verify_token
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.booking import Booking, BookingReminderChannel, BookingStatus
from app.models.password_reset_token import PasswordResetToken
from app.models.system_setting import SystemSetting
from app.models.user import User, UserRole
from app.schemas.auth import ForgotPasswordRequest, ResetPasswordConfirm
from app.schemas.booking import BookingSettingsIn
from app.services import (
    auth_session_service,
    booking_notifications,
    booking_service,
    booking_settings,
)
from app.services.booking_service import (
    LINE_RETRY_KEY_MAX_AGE_SECONDS,
    BookingConfig,
    ReminderUnit,
    local_now,
)
from app.services.delivery_outcome import DeliveryOutcome


def _fresh_engine():
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


def _settings_payload(**overrides) -> dict:
    payload = {
        "enabled": True,
        "service_types": ["ปรึกษากฎหมาย"],
        "slot_minutes": 30,
        "slot_capacity": 3,
        "advance_days": 14,
        "blackout_dates": [],
        "reminder_enabled": True,
        "reminder_lead_value": 1,
        "reminder_lead_unit": ReminderUnit.DAY,
        "walkin_enabled": True,
        "calendar_enabled": True,
        "resend_enabled": True,
        "assign_enabled": False,
        "email_enabled": True,
        "line_enabled": True,
    }
    payload.update(overrides)
    return payload


def _full_config(**overrides) -> BookingConfig:
    defaults = dict(
        enabled=True,
        service_types=("ปรึกษากฎหมาย",),
        slot_minutes=30,
        slot_capacity=3,
        advance_days=14,
        blackout_dates=frozenset(),
        reminder_enabled=True,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
        walkin_enabled=True,
        calendar_enabled=True,
        resend_enabled=True,
        assign_enabled=False,
        email_enabled=True,
        line_enabled=True,
    )
    defaults.update(overrides)
    return BookingConfig(**defaults)


async def _seed_booking_fixture(Session, *, email="citizen@example.com", with_admin=True):
    marker = uuid.uuid4().hex[:8]
    target = local_now().date() + timedelta(days=5)
    async with Session() as session:
        citizen = User(display_name=f"U3 Citizen {marker}")
        session.add(citizen)
        admin_id = None
        if with_admin:
            admin = User(
                username=f"u3-admin-{marker}",
                display_name="U3 Admin",
                role=UserRole.ADMIN,
                is_active=True,
            )
            session.add(admin)
            await session.flush()
            admin_id = admin.id
        else:
            await session.flush()
        booking = Booking(
            user_id=citizen.id,
            service_type="ปรึกษากฎหมาย",
            booking_date=target,
            booking_time=time(10, 0),
            contact_name="สมชาย ใจดี",
            phone_number="0812345678",
            email=email,
            queue_number=f"U3-{marker}",
            status=BookingStatus.CONFIRMED,
        )
        session.add(booking)
        await session.flush()
        booking_id = booking.id
        citizen_id = citizen.id
        await session.commit()
    return booking_id, citizen_id, admin_id


async def _cleanup_booking_fixture(Session, booking_id, citizen_id, admin_id=None):
    user_ids = [uid for uid in (citizen_id, admin_id) if uid is not None]
    async with Session() as session:
        await session.execute(
            delete(AuditLog).where(AuditLog.resource_id == str(booking_id))
        )
        await session.execute(delete(Booking).where(Booking.id == booking_id))
        if user_ids:
            await session.execute(delete(User).where(User.id.in_(user_ids)))
        await session.commit()


async def _snapshot_booking_settings(Session) -> dict[str, str]:
    keys = list(booking_settings.ALL_KEYS)
    async with Session() as session:
        rows = (
            await session.execute(
                select(SystemSetting.key, SystemSetting.value).where(
                    SystemSetting.key.in_(keys)
                )
            )
        ).all()
    return {k: v for k, v in rows}


async def _restore_booking_settings(Session, snapshot: dict[str, str]) -> None:
    keys = list(booking_settings.ALL_KEYS)
    async with Session() as session:
        await session.execute(delete(SystemSetting).where(SystemSetting.key.in_(keys)))
        for k, v in snapshot.items():
            session.add(SystemSetting(key=k, value=v))
        await session.commit()
    booking_settings._invalidate_booking_config_cache()


def _fake_request(host: str = "127.0.0.1"):
    return SimpleNamespace(client=SimpleNamespace(host=host), headers={})


@pytest.mark.asyncio
async def test_06_concurrent_first_saves_use_atomic_upsert_without_integrity_error():
    """#06: Two concurrent first-time saves against empty settings keys hit zero IntegrityError."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    snapshot = await _snapshot_booking_settings(Session)
    try:
        async with Session() as session:
            await session.execute(
                delete(SystemSetting).where(SystemSetting.key.in_(booking_settings.ALL_KEYS))
            )
            await session.commit()

        gate = asyncio.Event()
        entered = 0

        async def _worker(enabled: bool):
            nonlocal entered
            async with Session() as db:
                entered += 1
                if entered == 2:
                    gate.set()
                await gate.wait()
                cfg = await booking_settings.save_booking_config(
                    db, _full_config(enabled=enabled)
                )
                await db.commit()
                return cfg.enabled

        res = await asyncio.gather(_worker(True), _worker(False))
        assert set(res) <= {True, False}
        async with Session() as check_db:
            rows = (
                await check_db.execute(
                    select(SystemSetting.key).where(
                        SystemSetting.key.in_(booking_settings.ALL_KEYS)
                    )
                )
            ).scalars().all()
        assert len(rows) == len(booking_settings.ALL_KEYS)
    finally:
        await _restore_booking_settings(Session, snapshot)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("_attempt", range(30))
async def test_06_precommit_barrier_omitted_toggles_and_redis_cluster_invalidation(_attempt):
    """#06: Uncommitted writes never leak; stale readers never overwrite; Redis invalidates Worker 2; omitted toggles stay put."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    snapshot = await _snapshot_booking_settings(Session)
    await redis_client.connect()
    admin_id = None
    try:
        marker = uuid.uuid4().hex[:8]
        async with Session() as admin_seed:
            admin_user = User(
                username=f"u3cfg-{marker}",
                display_name="Config Admin",
                role=UserRole.ADMIN,
                is_active=True,
            )
            admin_seed.add(admin_user)
            await admin_seed.flush()
            admin_id = admin_user.id
            await admin_seed.commit()
        booking_settings._invalidate_booking_config_cache()
        async with Session() as seed_db:
            await booking_settings.save_booking_config(
                seed_db, _full_config(enabled=True, email_enabled=True, line_enabled=True)
            )
            await seed_db.commit()
        await booking_settings.invalidate_booking_config_cluster()

        # Worker 2 warms its cache with committed enabled=True and remote version v1.
        async with Session() as warm_db:
            warm = await booking_settings.load_booking_config(warm_db)
        assert warm.enabled is True
        w2_config = booking_settings._cached_config
        w2_at = booking_settings._cached_at
        w2_ver = booking_settings._cached_version

        # In-flight reader inside Worker 1 starts BEFORE commit/invalidation and pauses after DB read.
        reader_started = asyncio.Event()
        allow_reader_store = asyncio.Event()
        real_read = booking_settings._read_booking_config
        paused_once = False

        async def _slow_read(db):
            nonlocal paused_once
            cfg = await real_read(db)
            if not paused_once:
                paused_once = True
                reader_started.set()
                await asyncio.wait_for(allow_reader_store.wait(), timeout=5.0)
            return cfg

        # Start slow reader holding old state before commit
        async def _stale_reader():
            booking_settings._invalidate_booking_config_cache()
            async with Session() as r_db:
                with patch.object(booking_settings, "_read_booking_config", side_effect=_slow_read):
                    return await booking_settings.load_booking_config(r_db)

        stale_task = asyncio.create_task(_stale_reader())
        await asyncio.wait_for(reader_started.wait(), timeout=5.0)

        # Writer saves enabled=False with omitted email_enabled/line_enabled, BEFORE committing.
        async with Session() as w_db:
            omitted_payload = BookingSettingsIn(
                enabled=False,
                service_types=["ปรึกษากฎหมาย"],
                slot_minutes=30,
                slot_capacity=3,
                advance_days=14,
                blackout_dates=[],
                reminder_enabled=True,
                reminder_lead_value=1,
                reminder_lead_unit=ReminderUnit.DAY,
                walkin_enabled=True,
                calendar_enabled=True,
                resend_enabled=True,
                assign_enabled=False,
            )
            assert omitted_payload.email_enabled is None
            assert omitted_payload.line_enabled is None
            admin_res = await admin_bookings.update_booking_settings(
                omitted_payload,
                db=w_db,
                admin=SimpleNamespace(id=admin_id),
            )
            assert admin_res.enabled is False
            # Omitted toggles preserved committed values!
            assert admin_res.email_enabled is True
            assert admin_res.line_enabled is True

        # Now commit already happened inside update_booking_settings, and cluster invalidation fired!
        # Let slow reader finish: it MUST NOT repopulate stale enabled=True into cache!
        allow_reader_store.set()
        stale_cfg = await stale_task
        assert stale_cfg.enabled is True

        async with Session() as verify_db:
            current = await booking_settings.load_booking_config(verify_db)
        assert current.enabled is False
        assert current.email_enabled is True
        assert current.line_enabled is True

        # Restore simulated Worker 2 stale local cache (v1 + enabled=True) and confirm version mismatch clears it!
        booking_settings._cached_config = w2_config
        booking_settings._cached_at = w2_at
        booking_settings._cached_version = w2_ver
        async with Session() as worker2_db:
            refreshed = await booking_settings.load_booking_config(worker2_db)
        assert refreshed.enabled is False

        # Remote Pub/Sub invalidation handler clears cache when origin differs, ignores self origin.
        await booking_settings.handle_booking_config_invalidation(
            {"origin": booking_settings._WORKER_ORIGIN, "version": "self"}
        )
        assert booking_settings._cached_config is not None
        await booking_settings.handle_booking_config_invalidation(
            {"origin": "peer-worker-2", "version": "v2"}
        )
        assert booking_settings._cached_config is None
    finally:
        await redis_client.delete(booking_settings.BOOKING_CONFIG_VERSION_KEY)
        if admin_id is not None:
            async with Session() as clean_admin:
                await clean_admin.execute(
                    delete(AuditLog).where(
                        AuditLog.admin_id == admin_id,
                        AuditLog.resource_type == "booking_settings",
                    )
                )
                await clean_admin.execute(delete(User).where(User.id == admin_id))
                await clean_admin.commit()
        await _restore_booking_settings(Session, snapshot)
        await engine.dispose()


@pytest.mark.asyncio
async def test_07_and_perf_per_channel_retry_preserves_sent_email_freezes_snapshot_and_handles_expiry():
    """#07 + Perf: Email SENT is skipped on retry, LINE retries with frozen attempt_id/payload, expiry requires 409 confirmation."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, admin_id = await _seed_booking_fixture(Session, email="first@example.com")
    seen_stmts: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _params, _ctx, _many):
        seen_stmts.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _capture_sql)
    try:
        cfg = _full_config()
        email_mock = AsyncMock(return_value=(DeliveryOutcome.SENT, None))
        line_calls: list[dict] = []

        async def _line_first_503(raw_line_id, *, alt_text, contents, retry_key=None):
            line_calls.append(
                {
                    "raw_line_id": raw_line_id,
                    "retry_key": retry_key,
                    "contents": contents,
                }
            )
            return DeliveryOutcome.UNKNOWN, "line_503"

        with (
            patch.object(booking_notifications, "send_email_channel", email_mock),
            patch.object(booking_notifications, "send_line_channel", side_effect=_line_first_503),
            patch.object(booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U-ORIG-LINE")),
        ):
            async with Session() as db:
                token1 = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token1 is not None
                seen_stmts.clear()
                res1 = await booking_service.execute_scheduled_reminder(
                    db, booking_id=booking_id, token=token1, config=cfg
                )

        # Perf check: single-query prepare + upsert/update finalize, zero redundant verify_lease queries!
        booking_selects = [s for s in seen_stmts if s.startswith("SELECT bookings.")]
        assert len(booking_selects) == 2
        assert len(seen_stmts) <= 10
        assert res1.overall_outcome is DeliveryOutcome.UNKNOWN
        assert res1.channel_outcomes["email"] is DeliveryOutcome.SENT
        assert res1.channel_outcomes["line"] is DeliveryOutcome.UNKNOWN
        assert email_mock.await_count == 1
        assert len(line_calls) == 1
        first_key = line_calls[0]["retry_key"]
        assert first_key

        # Citizen edits booking email & contact_name while LINE retry key is active,
        # and move backoff past REMINDER_RETRY_DELAY_SECONDS so scheduler retries LINE cleanly!
        async with Session() as edit_db:
            await edit_db.execute(
                update(Booking)
                .where(Booking.id == booking_id)
                .values(
                    booking_date=local_now().date() + timedelta(days=1),
                    email="edited@example.com",
                    contact_name="ชื่อใหม่ หลังส่งครั้งแรก",
                    reminder_failed_at=datetime.now(timezone.utc)
                    - timedelta(seconds=booking_service.REMINDER_RETRY_DELAY_SECONDS + 5),
                )
            )
            await edit_db.commit()

        # Retry 2: Email must NEVER be called again; LINE must reuse exact frozen attempt_id & original payload!
        class _Api409Accepted(Exception):
            status = 409
            headers = {"X-Line-Accepted-Request-Id": "req-123"}

        real_send_line = booking_notifications.send_line_channel

        async def _line_retry_ok(raw_line_id, *, alt_text, contents, retry_key=None):
            line_calls.append(
                {
                    "raw_line_id": raw_line_id,
                    "retry_key": retry_key,
                    "contents": contents,
                }
            )
            return await real_send_line(
                raw_line_id, alt_text=alt_text, contents=contents, retry_key=retry_key
            )

        with (
            patch.object(booking_notifications, "send_email_channel", email_mock),
            patch.object(booking_notifications, "send_line_channel", side_effect=_line_retry_ok),
            patch.object(
                booking_notifications,
                "resolve_line_push_target",
                new=AsyncMock(return_value="U-CHANGED-SHOULD-NOT-WIN"),
            ),
            patch.object(
                booking_notifications.line_service,
                "push_messages",
                new=AsyncMock(side_effect=_Api409Accepted()),
            ),
        ):
            async with Session() as db2:
                due = await booking_service.get_due_reminders(
                    db2,
                    window_start=local_now(),
                    window_end=local_now() + timedelta(days=7),
                    limit=1000,
                )
                assert booking_id in due
                token2 = await booking_service.claim_reminder(db2, booking_id)
                await db2.commit()
                assert token2 is not None
                res2 = await booking_service.execute_scheduled_reminder(
                    db2, booking_id=booking_id, token=token2, config=cfg
                )

        assert email_mock.await_count == 1
        assert len(line_calls) == 2
        assert line_calls[1]["retry_key"] == first_key
        assert line_calls[1]["raw_line_id"] == "U-ORIG-LINE"
        assert line_calls[1]["contents"] == line_calls[0]["contents"]
        assert res2.channel_outcomes["email"] is DeliveryOutcome.SENT
        assert res2.channel_outcomes["line"] is DeliveryOutcome.SENT
        assert res2.overall_outcome is DeliveryOutcome.SENT

        # Simulate LINE expiring >= 23h55m on UNKNOWN: requires 409 confirmation before minting fresh key!
        async with Session() as exp_db:
            await exp_db.execute(
                update(BookingReminderChannel)
                .where(
                    BookingReminderChannel.booking_id == booking_id,
                    BookingReminderChannel.channel == "line",
                )
                .values(
                    outcome="UNKNOWN",
                    attempt_id=first_key,
                    first_submitted_at=datetime.now(timezone.utc)
                    - timedelta(seconds=LINE_RETRY_KEY_MAX_AGE_SECONDS + 10),
                )
            )
            await exp_db.execute(
                update(Booking)
                .where(Booking.id == booking_id)
                .values(
                    reminder_line_outcome="UNKNOWN",
                    reminder_latest_outcome="UNKNOWN",
                    reminder_latest_at=datetime.now(timezone.utc) - timedelta(hours=2),
                )
            )
            await exp_db.commit()

        # Staff resend without confirm_uncertain -> HTTP 409 and NO LINE call
        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            patch.object(booking_notifications, "send_line_channel", new=AsyncMock()) as blocked_line,
            pytest.raises(HTTPException) as exc_409,
        ):
            async with Session() as staff_db:
                await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    confirm_uncertain=False,
                    db=staff_db,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert exc_409.value.status_code == 409
        blocked_line.assert_not_awaited()

        # Staff resend WITH confirm_uncertain=True -> generates NEW attempt_id != first_key!
        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            patch.object(booking_notifications, "resolve_line_push_target", new=AsyncMock(return_value="U-ORIG-LINE")),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ) as confirmed_line,
        ):
            async with Session() as staff_db2:
                out = await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    confirm_uncertain=True,
                    db=staff_db2,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert out.reminder_latest_outcome == "SENT"
        assert confirmed_line.await_args.kwargs["retry_key"] != first_key
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture_sql)
        await _cleanup_booking_fixture(Session, booking_id, citizen_id, admin_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_07_and_11_walkin_outcome_preservation_and_cooldown_rules():
    """#07 + #11: Walk-in no_line_identity stays NOT_SENT without downgrading Email SENT; later refused resend preserves t1 and cooldowns behave accurately."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, citizen_id, admin_id = await _seed_booking_fixture(Session, email="walkin@example.com")
    try:
        cfg = _full_config()
        # Walk-in (no LINE identity): Email SENT, LINE explicitly NOT_SENT ("no_line_identity")
        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
            patch.object(
                booking_notifications,
                "resolve_line_push_target",
                new=AsyncMock(return_value=None),
            ),
        ):
            async with Session() as db:
                out = await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    db=db,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert out.reminder_sent_at is not None
        assert out.reminder_latest_outcome == "SENT"
        assert out.reminder_email_outcome == "SENT"
        assert out.reminder_line_outcome == "NOT_SENT"
        t1 = out.reminder_sent_at

        # Immediate resend right after SENT hits 429 cooldown!
        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            pytest.raises(HTTPException) as exc_cd,
        ):
            async with Session() as cd_db:
                await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    db=cd_db,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert exc_cd.value.status_code == 429

        # Move past cooldown, reset email to NOT_SENT so next resend runs Email which is REFUSED (400 / NOT_SENT).
        past = t1 - timedelta(seconds=booking_service.REMINDER_STAFF_COOLDOWN_SECONDS + 5)
        async with Session() as shift_db:
            await shift_db.execute(
                update(BookingReminderChannel)
                .where(BookingReminderChannel.booking_id == booking_id)
                .values(outcome="NOT_SENT")
            )
            await shift_db.execute(
                update(Booking)
                .where(Booking.id == booking_id)
                .values(reminder_sent_at=t1, reminder_latest_at=past)
            )
            await shift_db.commit()

        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.NOT_SENT, "refused")),
            ),
            patch.object(
                booking_notifications,
                "resolve_line_push_target",
                new=AsyncMock(return_value=None),
            ),
            pytest.raises(HTTPException) as exc_502,
        ):
            async with Session() as db_refused:
                await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    db=db_refused,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert exc_502.value.status_code == 502

        async with Session() as check_db:
            row = await check_db.get(Booking, booking_id)
        assert row.reminder_sent_at == t1
        assert row.reminder_latest_outcome == "NOT_SENT"
        assert row.reminder_latest_at > t1
        assert row.reminder_failed_at is not None

        # Resend after NOT_SENT is allowed immediately without burning cooldown;
        # next one finishes UNKNOWN and DOES hold the 60s cooldown!
        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.UNKNOWN, "timeout")),
            ),
            patch.object(
                booking_notifications,
                "resolve_line_push_target",
                new=AsyncMock(return_value=None),
            ),
        ):
            async with Session() as db_unk:
                out_unk = await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    db=db_unk,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert out_unk.reminder_latest_outcome == "UNKNOWN"

        with (
            patch.object(admin_bookings, "load_booking_config", new=AsyncMock(return_value=cfg)),
            pytest.raises(HTTPException) as exc_unk_cd,
        ):
            async with Session() as db_unk_cd:
                await admin_bookings.resend_booking_reminder(
                    booking_id=booking_id,
                    confirm_uncertain=True,
                    db=db_unk_cd,
                    staff=SimpleNamespace(id=admin_id),
                )
        assert exc_unk_cd.value.status_code == 429
    finally:
        await _cleanup_booking_fixture(Session, booking_id, citizen_id, admin_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_10_concurrent_password_reset_issuance_completion_update_and_refresh_no_deadlock():
    """#10: Account-first FOR NO KEY UPDATE order prevents PG16 deadlocks across forgot/reset/update/refresh."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    marker = uuid.uuid4().hex[:8]
    raw_valid_token = f"valid-tok-{marker}"
    valid_hash = hashlib.sha256(raw_valid_token.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    user_id = None
    super_id = None

    try:
        pw_hash = await get_password_hash_async("InitialPass123!")
        async with Session() as seed_db:
            user = User(
                username=f"u3lock-{marker}",
                display_name="Lock Target",
                email=f"u3lock-{marker}@example.com",
                hashed_password=pw_hash,
                role=UserRole.ADMIN,
                is_active=True,
            )
            super_admin = User(
                username=f"u3super-{marker}",
                display_name="Lock Super",
                role=UserRole.SUPER_ADMIN,
                is_active=True,
            )
            seed_db.add_all([user, super_admin])
            await seed_db.flush()
            user_id = user.id
            super_id = super_admin.id

            # Seed expired token + valid token + active refresh session
            seed_db.add(
                PasswordResetToken(
                    user_id=user_id,
                    token_hash=hashlib.sha256(f"exp-{marker}".encode()).hexdigest(),
                    expires_at=now - timedelta(minutes=10),
                )
            )
            seed_db.add(
                PasswordResetToken(
                    user_id=user_id,
                    token_hash=valid_hash,
                    expires_at=now + timedelta(minutes=30),
                )
            )
            refresh_jwt, _family_id = await auth_session_service.create_session_family(
                seed_db, user_id
            )
            await seed_db.commit()

        refresh_payload = verify_token(refresh_jwt)
        assert refresh_payload is not None

        email_calls: list[str] = []

        async def _fake_email(to_addr, _subj, _body):
            email_calls.append(to_addr)
            return DeliveryOutcome.SENT

        with (
            patch.object(settings, "PUBLIC_APP_URL", "https://example.test"),
            patch.object(auth_endpoints, "send_booking_email", side_effect=_fake_email),
            patch.object(auth_endpoints, "_auth_rate_limit_exceeded", new=AsyncMock(return_value=False)),
        ):
            async def _do_forgot():
                async with Session() as db:
                    return await auth_endpoints.forgot_password(
                        ForgotPasswordRequest(username_or_email=f"u3lock-{marker}"),
                        request=_fake_request(),
                        db=db,
                    )

            async def _do_reset():
                async with Session() as db:
                    try:
                        return await auth_endpoints.reset_password(
                            ResetPasswordConfirm(token=raw_valid_token, new_password="NewPassword456!"),
                            request=_fake_request(),
                            db=db,
                        )
                    except HTTPException as exc:
                        return exc.status_code

            async def _do_update():
                async with Session() as db:
                    super_obj = await db.get(User, super_id)
                    return await admin_users.update_user(
                        user_id=user_id,
                        body=admin_users.UserUpdateRequest(display_name="Updated Concurrently"),
                        db=db,
                        current_admin=super_obj,
                    )

            async def _do_refresh():
                async with Session() as db:
                    res = await auth_session_service.rotate_refresh_session(db, refresh_payload)
                    await db.commit()
                    return res.outcome

            results = await asyncio.gather(
                _do_forgot(), _do_reset(), _do_update(), _do_refresh()
            )
        assert len(results) == 4
        assert len(email_calls) == 1

        # Post-commit email rule: an aborted transaction in forgot_password NEVER calls send_booking_email!
        email_calls.clear()
        with (
            patch.object(settings, "PUBLIC_APP_URL", "https://example.test"),
            patch.object(auth_endpoints, "send_booking_email", side_effect=_fake_email),
            patch.object(auth_endpoints, "_auth_rate_limit_exceeded", new=AsyncMock(return_value=False)),
        ):
            async with Session() as abort_db:
                with (
                    patch.object(abort_db, "commit", side_effect=RuntimeError("tx aborted")),
                    pytest.raises(RuntimeError, match="tx aborted"),
                ):
                    await auth_endpoints.forgot_password(
                        ForgotPasswordRequest(username_or_email=f"u3lock-{marker}"),
                        request=_fake_request(),
                        db=abort_db,
                    )
                await abort_db.rollback()
        assert email_calls == []
    finally:
        async with Session() as clean_db:
            ids = [uid for uid in (user_id, super_id) if uid is not None]
            if ids:
                await clean_db.execute(
                    delete(AuditLog).where(AuditLog.resource_id.in_([str(i) for i in ids]))
                )
                await clean_db.execute(
                    delete(PasswordResetToken).where(PasswordResetToken.user_id.in_(ids))
                )
                await clean_db.execute(delete(AuthSession).where(AuthSession.user_id.in_(ids)))
                await clean_db.execute(delete(User).where(User.id.in_(ids)))
                await clean_db.commit()
        await engine.dispose()
