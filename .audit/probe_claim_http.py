"""Probe: reproduce the 500 through the real FastAPI app, and log the token type.

Mirrors test_concurrent_resends_yield_exactly_one_success but wraps the claim
and the execution call to print what Python value flows between them.
Targets whatever DATABASE_URL points at; use the local docker Postgres.
"""
import os
import threading
import uuid
from datetime import time, timedelta

# Connection settings and keys come from the environment; never hardcode a
# credential here. Export the same DATABASE_URL/REDIS_URL the backend uses.
os.environ.setdefault("ENVIRONMENT", "development")
if "DATABASE_URL" not in os.environ or "REDIS_URL" not in os.environ:
    raise SystemExit("set DATABASE_URL and REDIS_URL before running this probe")
# Settings-only placeholders so the app imports; none are real credentials.
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "unused-by-this-probe")
os.environ.setdefault("LINE_CHANNEL_SECRET", "unused-by-this-probe")
os.environ.setdefault("LINE_LOGIN_CHANNEL_ID", "2000000000")
os.environ.setdefault("SERVER_BASE_URL", "http://localhost:8000")
os.environ.setdefault("ADMIN_URL", "http://localhost:3000")

from datetime import datetime  # noqa: E402
from unittest.mock import AsyncMock, patch  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.api import deps  # noqa: E402
from app.api.v1.endpoints import admin_bookings  # noqa: E402
from app.main import app  # noqa: E402
from app.models.booking import Booking, BookingStatus  # noqa: E402
from app.models.user import User, UserRole  # noqa: E402
from app.services import booking_notifications, booking_service  # noqa: E402
from app.services.booking_service import BookingConfig, ReminderUnit  # noqa: E402

observed = []


def _claim_config():
    return BookingConfig(
        enabled=True, service_types=("ปรึกษากฎหมาย",), slot_minutes=30,
        slot_capacity=3, advance_days=14, blackout_dates=frozenset(),
        reminder_enabled=True, reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY, email_enabled=True,
        line_enabled=True, resend_enabled=True,
    )


async def seed(Session):
    marker = f"probe{uuid.uuid4().hex[:8]}"
    async with Session() as s:
        admin = User(username=f"probe-admin-{marker}", display_name="A",
                     role=UserRole.ADMIN, is_active=True)
        citizen = User(display_name="Probe Citizen")
        s.add(admin); s.add(citizen)
        await s.flush()
        booking = Booking(
            user_id=citizen.id, service_type="ปรึกษากฎหมาย",
            booking_date=booking_service.local_now().date() + timedelta(days=7),
            booking_time=time(9, 30), contact_name="Probe",
            phone_number="0800000000", queue_number=f"P-{marker}",
            status=BookingStatus.CONFIRMED,
        )
        s.add(booking)
        await s.flush()
        ids = (booking.id, citizen.id, admin.id)
        await s.commit()
    return ids


def _overrides(Session, admin_id):
    async def _fresh_get_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[deps.get_db] = _fresh_get_db
    app.dependency_overrides[deps.get_current_staff] = lambda: __import__(
        "types").SimpleNamespace(
        id=admin_id, username="t", display_name="T", role=UserRole.ADMIN)


async def reset(Session, booking_id):
    async with Session() as s:
        await s.execute(
            update(Booking).where(Booking.id == booking_id).values(
                reminder_claimed_at=None, reminder_sent_at=None,
                reminder_latest_at=None, reminder_latest_outcome=None,
                reminder_failed_at=None)
        )
        await s.commit()


async def main():
    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, user_id, admin_id = await seed(Session)
    _overrides(Session, admin_id)

    real_claim = booking_service.claim_reminder_for_staff
    real_exec = booking_service.execute_staff_reminder_resend

    async def claim_spy(db, bid):
        token = await real_claim(db, bid)
        observed.append(("claim", type(token).__name__,
                         repr(token)[:40] if not isinstance(token, datetime) else "dt"))
        return token

    async def exec_spy(db, **kw):
        observed.append(("exec", type(kw.get("token")).__name__,
                         repr(kw.get("token"))[:40]))
        return await real_exec(db, **kw)

    try:
        for rnd in range(1, 26):
            await reset(Session, booking_id)
            observed.clear()
            statuses = []
            barrier = threading.Barrier(5)

            def fire():
                client = TestClient(app, raise_server_exceptions=False)
                try:
                    barrier.wait(timeout=30)
                    r = client.post(f"/api/v1/admin/bookings/{booking_id}/remind")
                    statuses.append(r.status_code)
                finally:
                    client.close()

            with (
                patch.object(admin_bookings, "load_booking_config",
                             new=AsyncMock(return_value=_claim_config())),
                patch.object(booking_notifications, "resolve_line_push_target",
                             new=AsyncMock(return_value="U-PROBE")),
                patch.object(booking_notifications.line_service, "push_messages",
                             new=AsyncMock(return_value=None)),
                patch.object(booking_service, "claim_reminder_for_staff",
                             new=claim_spy),
                patch.object(booking_service, "execute_staff_reminder_resend",
                             new=exec_spy),
            ):
                threads = [threading.Thread(target=fire) for _ in range(5)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

            print(f"round {rnd:02d}: {sorted(statuses)} {observed}", flush=True)
            if 500 in statuses:
                print("REPRODUCED 500", flush=True)
                return
    finally:
        app.dependency_overrides.clear()
        async with Session() as s:
            await s.execute(delete(Booking).where(Booking.id == booking_id))
            await s.execute(delete(User).where(User.id.in_([user_id, admin_id])))
            await s.commit()
        await engine.dispose()


import asyncio  # noqa: E402
asyncio.run(main())
