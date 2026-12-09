"""Probe: can claim_reminder_for_staff ever return a non-datetime token?

Runs 5 concurrent claimers per round, like the CI test, but without the
TestClient/HTTP layer, and prints the Python type of every claim result.
Targets whatever DATABASE_URL points at; use the local docker Postgres.
"""
import asyncio
import os
import threading
import uuid
from datetime import time, timedelta

# Connection settings and keys come from the environment; never hardcode a
# credential here. Export the same DATABASE_URL/REDIS_URL the backend uses.
os.environ.setdefault("ENVIRONMENT", "development")
if "DATABASE_URL" not in os.environ or "REDIS_URL" not in os.environ:
    raise SystemExit("set DATABASE_URL and REDIS_URL before running this probe")

from sqlalchemy import delete, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.models.booking import Booking, BookingStatus  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import booking_service  # noqa: E402


async def seed(Session):
    marker = f"probe{uuid.uuid4().hex[:8]}"
    async with Session() as s:
        citizen = User(display_name="Probe Citizen")
        s.add(citizen)
        await s.flush()
        booking = Booking(
            user_id=citizen.id,
            service_type="ปรึกษากฎหมาย",
            booking_date=booking_service.local_now().date() + timedelta(days=7),
            booking_time=time(9, 30),
            contact_name="Probe",
            phone_number="0800000000",
            queue_number=f"P-{marker}",
            status=BookingStatus.CONFIRMED,
        )
        s.add(booking)
        await s.flush()
        ids = (booking.id, citizen.id)
        await s.commit()
    return ids


async def reset(Session, booking_id):
    async with Session() as s:
        await s.execute(
            update(Booking)
            .where(Booking.id == booking_id)
            .values(reminder_claimed_at=None, reminder_sent_at=None,
                    reminder_latest_at=None, reminder_latest_outcome=None)
        )
        await s.commit()


def one_round(engine, booking_id):
    results = []

    def fire():
        async def run():
            async with AsyncSession(engine, expire_on_commit=False) as s:
                token = await booking_service.claim_reminder_for_staff(s, booking_id)
                await s.commit()
                results.append((type(token).__name__, token))

        asyncio.run(run())

    threads = [threading.Thread(target=fire) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


async def main():
    engine = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=NullPool
    )
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, user_id = await seed(Session)
    try:
        for i in range(1, 41):
            await reset(Session, booking_id)
            res = one_round(engine, booking_id)
            kinds = sorted(k for k, _ in res)
            print(f"round {i:02d}: {kinds}", flush=True)
            bad = [(k, v) for k, v in res if k not in ("NoneType", "datetime")]
            if bad:
                print("REPRODUCED NON-DATETIME TOKEN:", bad, flush=True)
                return
        print("no reproduction in 40 rounds")
    finally:
        async with Session() as s:
            await s.execute(delete(Booking).where(Booking.id == booking_id))
            await s.execute(delete(User).where(User.id == user_id))
            await s.commit()
        await engine.dispose()


asyncio.run(main())
