"""Booking follows the shared topic list, checked against a real PostgreSQL."""

import json
import uuid
from datetime import time, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.models.booking import Booking, BookingStatus
from app.models.system_setting import SystemSetting
from app.models.taxonomy import TaxonomyCategory, TaxonomyTopic
from app.models.user import User
from app.schemas.booking import BookingCreate
from app.services.booking_service import local_now
from app.services.booking_settings import KEY_CLOSED_SERVICE_TYPES, load_booking_config
from app.services.settings_service import SettingsService
from app.services.taxonomy_service import taxonomy_service


class World:
    """One topic type with a past and a coming booking, removed afterwards."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session = session_factory
        self.mark = uuid.uuid4().hex[:8]
        self.name = f"หมวดทดสอบ {self.mark}"
        self.category_id = 0
        self.user_id = 0

    async def add(self) -> None:
        async with self.session() as db:
            category = TaxonomyCategory(name=self.name, sort_order=99)
            user = User(display_name=f"ผู้จอง {self.mark}")
            db.add_all([category, user])
            await db.flush()
            self.category_id, self.user_id = category.id, user.id
            db.add(TaxonomyTopic(category_id=category.id, name="หัวข้อหนึ่ง"))
            for days in (-1, 1):
                db.add(
                    Booking(
                        user_id=user.id,
                        service_type=self.name,
                        service_topic="หัวข้อหนึ่ง",
                        booking_date=local_now().date() + timedelta(days=days),
                        booking_time=time(9, 0),
                        status=BookingStatus.CONFIRMED,
                    )
                )
            await db.commit()

    async def booked_types(self) -> list[str]:
        async with self.session() as db:
            rows = await db.scalars(
                select(Booking.service_type)
                .where(Booking.user_id == self.user_id)
                .order_by(Booking.booking_date)
            )
            return list(rows)

    async def remove(self) -> None:
        async with self.session() as db:
            await db.execute(delete(Booking).where(Booking.user_id == self.user_id))
            await db.execute(delete(User).where(User.id == self.user_id))
            await db.execute(delete(TaxonomyTopic).where(TaxonomyTopic.category_id == self.category_id))
            await db.execute(delete(TaxonomyCategory).where(TaxonomyCategory.id == self.category_id))
            await db.commit()


@pytest_asyncio.fixture
async def world():
    engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
    world = World(async_sessionmaker(engine, expire_on_commit=False))
    async with world.session() as db:
        before = await db.scalar(
            select(SystemSetting.value).where(SystemSetting.key == KEY_CLOSED_SERVICE_TYPES)
        )
    await world.add()
    try:
        yield world
    finally:
        await world.remove()
        async with world.session() as db:
            await db.execute(delete(SystemSetting).where(SystemSetting.key == KEY_CLOSED_SERVICE_TYPES))
            if before is not None:
                db.add(SystemSetting(key=KEY_CLOSED_SERVICE_TYPES, value=before))
            await db.commit()
        await engine.dispose()


async def _close(world: World, name: str) -> None:
    async with world.session() as db:
        await SettingsService.set_many(
            db, {KEY_CLOSED_SERVICE_TYPES: json.dumps([name], ensure_ascii=False)}
        )
        await db.commit()


@pytest.mark.asyncio
async def test_a_type_added_to_the_shared_list_is_bookable_with_its_topics(world):
    async with world.session() as db:
        config = await load_booking_config(db)
    assert world.name in config.service_types
    assert config.service_topics[world.name] == ("หัวข้อหนึ่ง",)


@pytest.mark.asyncio
async def test_renaming_a_type_keeps_its_booked_seats_and_past_records(world):
    new_name = f"ชื่อใหม่ {world.mark}"
    async with world.session() as db:
        await taxonomy_service.update_category(db, world.category_id, name=new_name)
    assert await world.booked_types() == [world.name, new_name]


@pytest.mark.asyncio
async def test_renaming_a_closed_type_keeps_it_closed(world):
    await _close(world, world.name)
    new_name = f"ชื่อใหม่ {world.mark}"
    async with world.session() as db:
        # Fills the cache the rename has to clear.
        assert world.name not in (await load_booking_config(db)).service_types
        await taxonomy_service.update_category(db, world.category_id, name=new_name)
        assert new_name not in (await load_booking_config(db)).service_types


@pytest.mark.asyncio
@pytest.mark.parametrize("starts_as_twin", [True, False])
async def test_renaming_a_hidden_namesake_leaves_the_visible_type_alone(world, starts_as_twin):
    await _close(world, world.name)
    other = f"หมวดซ่อน {world.mark}"
    before, after = (world.name, other) if starts_as_twin else (other, world.name)
    async with world.session() as db:
        hidden = TaxonomyCategory(name=before, sort_order=99, is_active=False)
        db.add(hidden)
        await db.commit()
        try:
            await taxonomy_service.update_category(db, hidden.id, name=after)
            config = await load_booking_config(db)
        finally:
            await db.execute(delete(TaxonomyCategory).where(TaxonomyCategory.id == hidden.id))
            await db.commit()
    assert await world.booked_types() == [world.name, world.name]
    assert config.closed_service_types == (world.name,)


@pytest.mark.asyncio
async def test_a_refused_rename_leaves_the_bookings_alone(world):
    async with world.session() as db:
        taken = await db.scalar(
            select(TaxonomyCategory.name).where(TaxonomyCategory.id != world.category_id).limit(1)
        )
        with pytest.raises(ValueError, match="already exists"):
            await taxonomy_service.update_category(db, world.category_id, name=taken)
    assert await world.booked_types() == [world.name, world.name]


@pytest.mark.asyncio
async def test_a_hidden_type_is_no_longer_offered(world):
    async with world.session() as db:
        await taxonomy_service.delete_category(db, world.category_id)
        assert world.name not in (await load_booking_config(db)).service_types


@pytest.mark.parametrize("raw,expected", [("  แพ่ง ", "แพ่ง"), ("   ", None), (None, None)])
def test_a_blank_topic_means_none(raw, expected):
    payload = BookingCreate(
        service_type="ให้คำปรึกษากฎหมาย",
        service_topic=raw,
        booking_date=local_now().date(),
        booking_time=time(9, 0),
    )
    assert payload.service_topic == expected
