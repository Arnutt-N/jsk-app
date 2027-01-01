"""A LIFF booking whose reply was lost, tried again on a real PostgreSQL.

The page sends one idempotency key until it gets an answer, so the second try
must find the first booking instead of taking another seat.
"""

import asyncio
import uuid
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.api.v1.endpoints import liff_bookings
from app.db.session import AsyncSessionLocal
from app.main import app
from app.models.booking import Booking, BookingStatus
from app.models.business_hours import BusinessHours
from app.models.user import User, UserRole
from app.services import booking_service
from app.services.booking_service import BookingConfig, ReminderUnit, local_now
from tests.identity_helpers import create_line_user

RUN = uuid.uuid4().hex[:8]
SERVICE = f"ทดสอบจองซ้ำ-{RUN}"
OWNER, OTHER = f"U-replay-{RUN}", f"U-replay-{RUN}-other"
URL = "/api/v1/liff/bookings"


def _payload(key: str | None, **changes) -> dict:
    return {
        "service_type": SERVICE,
        "booking_date": (local_now().date() + timedelta(days=5)).isoformat(),
        "booking_time": "10:00:00",
        "contact_name": "ผู้ทดสอบ",
        "phone_number": "0812345678",
        "idempotency_key": key and f"{key}-{RUN}",
        **changes,
    }


class Desk:
    """The booking route as the page calls it, and the rows it leaves behind."""

    def __init__(self, notify: AsyncMock, config: BookingConfig):
        self.notify = notify
        self.config = config
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        self.http = httpx.AsyncClient(transport=transport, base_url="http://test")

    def sign_in(self, line_user_id: str) -> None:
        app.dependency_overrides[liff_bookings.require_line_user_id] = lambda: line_user_id

    async def book(self, key: str | None, **changes) -> httpx.Response:
        return await self.http.post(URL, json=_payload(key, **changes))

    async def rows(self) -> list[Booking]:
        async with AsyncSessionLocal() as db:
            return list((await db.execute(select(Booking).where(Booking.service_type == SERVICE))).scalars())


@pytest_asyncio.fixture
async def desk():
    async with AsyncSessionLocal() as db:
        users = [
            await create_line_user(db, line_id, username=line_id, display_name="ผู้ทดสอบ", role=UserRole.USER, is_active=True)
            for line_id in (OWNER, OTHER)
        ]
        ids = [user.id for user in users]
        await db.commit()

    config = BookingConfig(
        enabled=True,
        service_types=(SERVICE,),
        slot_minutes=30,
        # One seat: a retry that is not recognised cannot even find a place.
        slot_capacity=1,
        advance_days=30,
        blackout_dates=frozenset(),
        reminder_enabled=False,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
    )
    hours = BusinessHours(day_of_week=0, open_time="08:00", close_time="17:00", is_open=True)
    notify = AsyncMock(return_value=True)
    desk = Desk(notify, config)
    desk.sign_in(OWNER)
    try:
        with (
            patch.object(liff_bookings, "load_booking_config", new=AsyncMock(side_effect=lambda db: desk.config)),
            patch.object(booking_service, "load_day_hours", new=AsyncMock(return_value=hours)),
            patch.object(liff_bookings, "notify_booking_confirmed", new=notify),
            patch.object(liff_bookings, "notify_staff_new_booking", new=AsyncMock(return_value=True)),
        ):
            yield desk
    finally:
        await desk.http.aclose()
        app.dependency_overrides.clear()
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Booking).where(Booking.service_type == SERVICE))
            await db.execute(delete(User).where(User.id.in_(ids)))
            await db.commit()


@pytest.mark.asyncio
async def test_a_retry_returns_the_saved_booking_and_notifies_once(desk):
    first = await desk.book("key-a")
    again = await desk.book("key-a")

    assert (first.status_code, again.status_code) == (201, 201), again.text
    assert again.json() == first.json()
    assert len(await desk.rows()) == 1
    assert desk.notify.await_count == 1


@pytest.mark.asyncio
async def test_two_clicks_at_once_take_one_seat(desk):
    first, second = await asyncio.gather(desk.book("key-a"), desk.book("key-a"))

    assert (first.status_code, second.status_code) == (201, 201), (first.text, second.text)
    assert first.json()["id"] == second.json()["id"]
    assert len(await desk.rows()) == 1
    assert desk.notify.await_count == 1


@pytest.mark.asyncio
async def test_a_reply_lost_while_notifying_is_recovered_without_a_second_message(desk):
    desk.notify.side_effect = RuntimeError("LINE did not answer")
    lost = await desk.book("key-a")
    again = await desk.book("key-a")

    assert (lost.status_code, again.status_code) == (500, 201), again.text
    assert [row.id for row in await desk.rows()] == [again.json()["id"]]
    assert desk.notify.await_count == 1


@pytest.mark.asyncio
async def test_a_retry_finds_the_booking_after_staff_close_booking(desk):
    saved = (await desk.book("key-a")).json()
    desk.config = replace(desk.config, enabled=False)

    assert (await desk.book("key-a")).json() == saved
    assert (await desk.book("key-b", booking_time="11:00:00")).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"booking_time": "11:00:00"}, {"phone_number": "0899999999"}])
async def test_changed_details_report_the_saved_booking_instead_of_booking_again(desk, changes):
    saved = (await desk.book("key-a")).json()
    changed = await desk.book("key-a", **changes)

    assert changed.status_code == 409, changed.text
    assert changed.json()["detail"]["code"] == "BOOKING_ALREADY_SAVED"
    assert changed.json()["detail"]["booking"] == saved
    assert len(await desk.rows()) == 1
    assert desk.notify.await_count == 1


@pytest.mark.asyncio
async def test_a_booking_cancelled_before_the_retry_is_not_shown_as_confirmed(desk):
    saved = (await desk.book("key-a")).json()
    async with AsyncSessionLocal() as db:
        await db.execute(update(Booking).where(Booking.id == saved["id"]).values(status=BookingStatus.CANCELLED))
        await db.commit()
    again = await desk.book("key-a")

    assert again.status_code == 409, again.text
    assert again.json()["detail"]["booking"]["status"] == "CANCELLED"
    assert (await desk.book("key-b")).status_code == 201


@pytest.mark.asyncio
async def test_another_account_learns_nothing_from_the_same_key(desk):
    saved = (await desk.book("key-a")).json()
    desk.sign_in(OTHER)
    other = await desk.book("key-a", booking_time="11:00:00")

    assert other.status_code == 409, other.text
    assert isinstance(other.json()["detail"], str)
    assert [row.id for row in await desk.rows()] == [saved["id"]]


@pytest.mark.asyncio
async def test_a_page_without_a_key_still_books(desk):
    booked = await desk.book(None)
    assert booked.status_code == 201, booked.text
