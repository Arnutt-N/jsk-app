"""Server-owned list and cap behind the LIFF booking page.

Real HTTP and a real session on purpose: both answers reach the citizen through
a response model and FastAPI's own query defaults, and a mocked session or a
direct handler call exercises neither. Rows carry a marker service_type and
marker usernames, and are removed again.
"""

import uuid
from datetime import time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api import deps
from app.api.v1.endpoints import liff_bookings
from app.core.config import settings
from app.main import app
from app.models.booking import Booking, BookingStatus
from app.models.user import User, UserRole
from app.services import booking_notifications, booking_service
from app.services.booking_service import BookingConfig, ReminderUnit, local_now
from app.services.user_identity_service import populate_surrogate

SERVICE = f"ทดสอบรายการคิว-{uuid.uuid4().hex[:8]}"
USERNAME = f"list-cap-{uuid.uuid4().hex[:8]}"
RAW_LINE_ID = f"U-list-cap-{uuid.uuid4().hex[:8]}"
SLOT = time(10, 0)
NEAR, FAR, CANCELLED, PAST = 3, 5, 4, -1


def _config() -> BookingConfig:
    return BookingConfig(
        enabled=True,
        service_types=(SERVICE,),
        slot_minutes=30,
        slot_capacity=5,
        advance_days=30,
        blackout_dates=frozenset(),
        reminder_enabled=False,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
    )


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def citizen(sessions):
    """Two marked citizens with no bookings yet, identified by LINE id."""
    async with sessions() as db:
        users = [
            User(username=f"{USERNAME}-{suffix}", display_name="ผู้ทดสอบ", role=UserRole.USER, is_active=True)
            for suffix in ("self", "other")
        ]
        populate_surrogate(users[0], RAW_LINE_ID)
        populate_surrogate(users[1], f"{RAW_LINE_ID}-other")
        db.add_all(users)
        await db.commit()
        ids = [user.id for user in users]

    async def _fresh_get_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[deps.get_db] = _fresh_get_db
    app.dependency_overrides[liff_bookings.require_line_user_id] = lambda: RAW_LINE_ID
    # Deliberately not entered as a context manager: the lifespan would start
    # the scheduled workers this test has no use for.
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client, ids
    finally:
        client.close()
        app.dependency_overrides.clear()
        async with sessions() as db:
            await db.execute(delete(Booking).where(Booking.service_type == SERVICE))
            await db.execute(delete(User).where(User.id.in_(ids)))
            await db.commit()


def _booking(user_id: int, *, day: int, hour: int = 10, status=BookingStatus.CONFIRMED, **extra):
    return Booking(
        user_id=user_id,
        service_type=SERVICE,
        booking_date=local_now().date() + timedelta(days=day),
        booking_time=time(hour, 0),
        status=status,
        **extra,
    )


@pytest.mark.asyncio
async def test_options_advertise_the_cap_the_server_enforces(citizen):
    """The page shows the limit before asking for details, so /options must carry it."""
    client, _ = citizen
    with patch.object(liff_bookings, "load_booking_config", new=AsyncMock(return_value=_config())):
        response = client.get("/api/v1/liff/bookings/options")

    assert response.status_code == 200, response.text
    assert response.json()["max_upcoming_bookings"] == booking_service.MAX_UPCOMING_BOOKINGS


@pytest.mark.asyncio
async def test_me_lists_every_channel_of_this_citizen_soonest_first(sessions, citizen):
    """Chat and LIFF bookings share one account, so both belong on the page."""
    client, (self_id, other_id) = citizen
    async with sessions() as db:
        db.add_all(
            [
                # The chat path books with the draft id as its idempotency key.
                _booking(self_id, day=FAR, queue_number="chat", idempotency_key=uuid.uuid4().hex),
                _booking(self_id, day=NEAR, hour=9, queue_number="liff"),
                _booking(self_id, day=CANCELLED, status=BookingStatus.CANCELLED, queue_number="gone"),
                _booking(self_id, day=PAST, queue_number="old"),
                _booking(other_id, day=NEAR, hour=11, queue_number="someone-else"),
            ]
        )
        await db.commit()

    response = client.get("/api/v1/liff/bookings/me")

    assert response.status_code == 200, response.text
    assert [row["queue_number"] for row in response.json()] == ["liff", "chat"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("email_on", "line_on", "failing"),
    [
        pytest.param(False, False, set(), id="channels-off"),
        pytest.param(True, False, set(), id="mail-only"),
        pytest.param(False, True, set(), id="line-only"),
        pytest.param(True, True, {"email"}, id="mail-fails"),
        pytest.param(True, True, {"line"}, id="line-fails"),
        pytest.param(True, True, {"email", "line"}, id="both-fail"),
    ],
)
async def test_booking_is_kept_once_whatever_the_channels_do(sessions, citizen, email_on, line_on, failing):
    """R3: commit happens before notifications, so a failed one never loses the booking."""
    client, ids = citizen
    self_id = ids[0]
    day = local_now().date() + timedelta(days=10)
    config = BookingConfig(
        enabled=True,
        service_types=(SERVICE,),
        slot_minutes=30,
        slot_capacity=5,
        advance_days=30,
        blackout_dates=frozenset(),
        reminder_enabled=False,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
        email_enabled=email_on,
        line_enabled=line_on,
    )
    send_email = AsyncMock(return_value=True, side_effect=RuntimeError("smtp") if "email" in failing else None)
    push_line = AsyncMock(return_value=True, side_effect=RuntimeError("line") if "line" in failing else None)
    payload = {
        "service_type": SERVICE,
        "booking_date": day.isoformat(),
        "booking_time": "14:00:00",
        "contact_name": "ผู้ทดสอบ",
        "phone_number": "0812345678",
        **({"email": "citizen@example.com"} if email_on else {}),
    }
    with (
        patch.object(liff_bookings, "load_booking_config", new=AsyncMock(return_value=config)),
        patch.object(booking_notifications, "load_booking_config", new=AsyncMock(return_value=config)),
        patch.object(booking_notifications, "send_booking_email", new=send_email),
        patch.object(booking_notifications, "_push_flex", new=push_line),
        patch.object(liff_bookings, "notify_staff_new_booking", new=AsyncMock(return_value=False)),
    ):
        created = client.post("/api/v1/liff/bookings", json=payload)
        listed = client.get("/api/v1/liff/bookings/me")

    assert created.status_code == 201, created.text
    assert (send_email.await_count, push_line.await_count) == (int(email_on), int(line_on))
    assert created.json()["id"] in [row["id"] for row in listed.json()]
    async with sessions() as db:
        rows = (
            (
                await db.execute(
                    select(Booking).where(
                        Booking.user_id == self_id,
                        Booking.status == BookingStatus.CONFIRMED,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_me_is_empty_for_a_line_id_that_never_booked(citizen):
    client, _ = citizen
    app.dependency_overrides[liff_bookings.require_line_user_id] = lambda: f"{RAW_LINE_ID}-never"

    response = client.get("/api/v1/liff/bookings/me")

    assert response.status_code == 200, response.text
    assert response.json() == []
