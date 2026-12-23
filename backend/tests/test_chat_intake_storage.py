from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import ChatIntakeDraft, ChatIntakeProcessedEvent
from app.models.service_request import ServiceRequest
from app.models.user import User, UserRole
from app.services.chat_intake.storage import (
    create_draft,
    expire_idle_drafts,
    load_draft,
    pause_open_draft,
    transition_draft,
)
from app.services.chat_intake.transitions import (
    AcknowledgeNotice,
    CancelDraft,
    DraftState,
    RecordAnswer,
    ReviewAnswers,
    SubmitDraft,
    TransitionRejected,
)


@pytest_asyncio.fixture
async def draft_sessions():
    """Use explicit opt-in disposable loopback PostgreSQL; never shared app DB."""
    url = os.environ.get("CHAT_INTAKE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set CHAT_INTAKE_TEST_DATABASE_URL to disposable loopback PostgreSQL")
    parsed = urlsplit(url)
    if parsed.scheme != "postgresql+asyncpg":
        pytest.fail("CHAT_INTAKE_TEST_DATABASE_URL must use postgresql+asyncpg://")
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("CHAT_INTAKE_TEST_DATABASE_URL must target explicit loopback")
    if parsed.username != "postgres" or parsed.password is not None or parsed.query or parsed.fragment:
        pytest.fail("CHAT_INTAKE_TEST_DATABASE_URL must use the disposable trust-auth PostgreSQL instance")
    if parsed.path.removeprefix("/") != "chat_intake_migration_pr2":
        pytest.fail("CHAT_INTAKE_TEST_DATABASE_URL must target the named migrated PR2 disposable database")
    if parsed.port is None:
        pytest.fail("CHAT_INTAKE_TEST_DATABASE_URL must specify ephemeral disposable database port")

    engine = create_async_engine(url, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner_ids: list[int] = []
    try:
        async with engine.connect() as connection:
            owner_table_exists = await connection.run_sync(
                lambda sync_connection: inspect(sync_connection).has_table("users")
            )
            assert owner_table_exists, "fresh Alembic-upgraded test database must provide users table"
        async with sessions() as db:
            owner = User(
                username=f"intake-test-{uuid.uuid4().hex}",
                line_user_id_hash=uuid.uuid4().hex,
                role=UserRole.USER,
                is_active=True,
            )
            db.add(owner)
            await db.commit()
            owner_ids.append(owner.id)

        async with engine.connect() as connection:
            table_names = await connection.run_sync(lambda sync_connection: inspect(sync_connection).get_table_names())
            assert "chat_intake_drafts" in table_names
            assert "chat_intake_processed_events" in table_names
        yield sessions, owner_ids[0]
    finally:
        try:
            async with sessions() as db:
                draft_ids = select(ChatIntakeDraft.id).where(ChatIntakeDraft.owner_id.in_(owner_ids))
                await db.execute(ChatIntakeProcessedEvent.__table__.delete().where(ChatIntakeProcessedEvent.draft_id.in_(draft_ids)))
                await db.execute(ChatIntakeDraft.__table__.delete().where(ChatIntakeDraft.owner_id.in_(owner_ids)))
                await db.execute(ServiceRequest.__table__.delete().where(ServiceRequest.user_id.in_(owner_ids)))
                await db.execute(User.__table__.delete().where(User.id.in_(owner_ids)))
                await db.commit()
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_expired_draft_is_hidden_cleared_once_and_replaced_across_sessions(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    old_id = f"expiring-{owner_id}"
    async with sessions() as db:
        draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=old_id,
            now=now,
            idle_timeout=timedelta(minutes=1),
        )
        assert draft is not None
        assert await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=old_id,
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now,
            event_id=f"expire-ack-{owner_id}",
        ) is not None
        answered = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=old_id,
            expected_version=2,
            action=RecordAnswer(field="topic", value="synthetic answer"),
            now=now,
            event_id=f"expire-answer-{owner_id}",
        )
        assert answered is not None and answered.answers == (("topic", "synthetic answer"),)
        await db.commit()

    expiry = now + timedelta(minutes=1)
    async with sessions() as db:
        assert await load_draft(db, owner_id=owner_id, channel="line", now=expiry) is None
        await db.commit()

    async with sessions() as db:
        replacement = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"replacement-expiry-{owner_id}",
            now=expiry,
            idle_timeout=timedelta(minutes=2),
            event_id=f"replacement-event-{owner_id}",
        )
        assert replacement is not None and replacement.version == 1
        await db.commit()

    async with sessions() as db:
        old = await db.scalar(select(ChatIntakeDraft).where(ChatIntakeDraft.draft_id == old_id))
        assert old is not None and old.draft_id == old_id
        assert old.state == DraftState.EXPIRED.value
        assert old.version == 4
        assert old.answers == []
        current = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert current is not None and current.draft_id == replacement.draft_id and current.answers == ()


@pytest.mark.asyncio
async def test_duplicate_event_at_current_version_is_noop_and_keeps_caller_work(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    draft_id = f"duplicate-{owner_id}"
    event_id = f"duplicate-event-{owner_id}"
    async with sessions() as db:
        draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=draft_id,
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert draft is not None
        applied = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=draft_id,
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now,
            event_id=event_id,
        )
        assert applied is not None and applied.version == 2
        await db.commit()

    async with sessions() as db:
        pending = User(
            username=f"duplicate-pending-{uuid.uuid4().hex}",
            line_user_id_hash=uuid.uuid4().hex,
            role=UserRole.USER,
            is_active=True,
        )
        db.add(pending)
        await db.flush()
        pending_id = pending.id
        duplicate = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=draft_id,
            expected_version=2,
            action=AcknowledgeNotice(),
            now=now + timedelta(seconds=1),
            event_id=event_id,
        )
        assert duplicate is None
        await db.commit()

    async with sessions() as db:
        assert await db.get(User, pending_id) is not None
        current = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert current is not None and current.version == 2 and current.state is DraftState.COLLECTING
        await db.execute(User.__table__.delete().where(User.id == pending_id))
        await db.commit()


@pytest.mark.asyncio
async def test_rejected_transition_does_not_leave_receipt_after_caller_commits(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    draft_id = f"reject-receipt-{owner_id}"
    event_id = f"reject-receipt-event-{owner_id}"
    async with sessions() as db:
        draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=draft_id,
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert draft is not None
        await db.commit()

    async with sessions() as db:
        with pytest.raises(TransitionRejected):
            await transition_draft(
                db,
                owner_id=owner_id,
                channel="line",
                draft_id=draft_id,
                expected_version=1,
                action=RecordAnswer(field="topic", value="cannot skip notice"),
                now=now,
                event_id=event_id,
            )
        await db.commit()

    async with sessions() as db:
        receipt_count = await db.scalar(
            select(func.count()).select_from(ChatIntakeProcessedEvent).where(ChatIntakeProcessedEvent.event_id == event_id)
        )
        assert receipt_count == 0
        replay = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=draft_id,
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now + timedelta(seconds=1),
            event_id=event_id,
        )
        assert replay is not None and replay.version == 2


@pytest.mark.asyncio
async def test_create_load_across_sessions_and_transition_with_duplicate_event(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)

    async with sessions() as db:
        draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"synthetic-{owner_id}",
            now=now,
            idle_timeout=timedelta(minutes=30),
            event_id=f"synthetic-create-event-{owner_id}",
        )
        assert draft is not None
        await db.commit()
        draft_id = draft.draft_id

    async with sessions() as db:
        loaded = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert loaded is not None
        assert loaded.draft_id == draft_id
        assert loaded.answers == ()

    async with sessions() as db:
        advanced = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"synthetic-{owner_id}",
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now + timedelta(seconds=1),
            event_id=f"synthetic-ack-event-{owner_id}",
        )
        assert advanced is not None
        assert advanced.state is DraftState.COLLECTING
        await db.commit()

    async with sessions() as db:
        duplicate = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"synthetic-{owner_id}",
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now + timedelta(seconds=1),
            event_id=f"synthetic-ack-event-{owner_id}",
        )
        assert duplicate is None
        current = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert current is not None and current.version == 2
    async with sessions() as pending_work:
        other = User(
            username=f"duplicate-keeps-{uuid.uuid4().hex}",
            line_user_id_hash=uuid.uuid4().hex,
            role=UserRole.USER,
            is_active=True,
        )
        pending_work.add(other)
        await pending_work.flush()
        duplicate_noop = await create_draft(
            pending_work,
            owner_id=owner_id,
            channel="line",
            draft_id=f"duplicate-{owner_id}",
            now=now,
            idle_timeout=timedelta(minutes=30),
            event_id=f"synthetic-create-event-{owner_id}",
        )
        assert duplicate_noop is None
        other_id = other.id
        await pending_work.commit()
    async with sessions() as verify:
        assert await verify.get(User, other_id) is not None
        await verify.execute(User.__table__.delete().where(User.id == other_id))
        await verify.commit()


@pytest.mark.asyncio
async def test_owner_and_channel_scope_isolation(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    async with sessions() as db:
        other = User(
            username=f"intake-other-{uuid.uuid4().hex}",
            line_user_id_hash=uuid.uuid4().hex,
            role=UserRole.USER,
            is_active=True,
        )
        db.add(other)
        await db.flush()
        other_id = other.id
        one = await create_draft(
            db,
            owner_id=owner_id,
            channel="line-a",
            draft_id="same-draft-id-1",
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert one is not None
        two = await create_draft(
            db,
            owner_id=owner_id,
            channel="line-b",
            draft_id="same-draft-id-2",
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert two is not None
        three = await create_draft(
            db,
            owner_id=other_id,
            channel="line-a",
            draft_id="same-draft-id-3",
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert three is not None
        await db.commit()
        assert len({one.draft_id, two.draft_id, three.draft_id}) == 3
        assert await load_draft(db, owner_id=owner_id, channel="unknown", now=now) is None
        assert await load_draft(db, owner_id=other_id, channel="line-a", now=now) is not None
        await db.execute(ChatIntakeDraft.__table__.delete().where(ChatIntakeDraft.owner_id == other_id))
        await db.execute(User.__table__.delete().where(User.id == other_id))
        await db.commit()


@pytest.mark.asyncio
async def test_locked_transition_refreshes_loaded_row_and_rejects_stale_version(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    async with sessions() as db:
        draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"refresh-{owner_id}",
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert draft is not None
        await db.commit()

    async with sessions() as stale_session:
        stale_read = await load_draft(stale_session, owner_id=owner_id, channel="line", now=now)
        assert stale_read is not None and stale_read.version == 1
        async with sessions() as writer:
            latest = await transition_draft(
                writer,
                owner_id=owner_id,
                channel="line",
                draft_id=f"refresh-{owner_id}",
                expected_version=1,
                action=AcknowledgeNotice(),
                now=now,
                event_id=f"refresh-event-{owner_id}",
            )
            assert latest is not None
            await writer.commit()
        rejected = await transition_draft(
            stale_session,
            owner_id=owner_id,
            channel="line",
            draft_id=f"refresh-{owner_id}",
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now,
            event_id=f"refresh-stale-event-{owner_id}",
        )
        assert rejected is None
        refreshed = await load_draft(stale_session, owner_id=owner_id, channel="line", now=now)
        assert refreshed is not None and refreshed.version == 2


@pytest.mark.asyncio
async def test_simultaneous_event_writers_apply_only_once(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    draft_id = f"simultaneous-{owner_id}"
    event_id = f"simultaneous-event-{owner_id}"
    async with sessions() as db:
        draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=draft_id,
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert draft is not None
        await db.commit()

    rendezvous = asyncio.Barrier(2)

    async def apply_simultaneously() -> DraftState | None:
        async with sessions() as db:
            await rendezvous.wait()
            result = await transition_draft(
                db,
                owner_id=owner_id,
                channel="line",
                draft_id=draft_id,
                expected_version=1,
                action=AcknowledgeNotice(),
                now=now,
                event_id=event_id,
            )
            await db.commit()
            return result.state if result is not None else None

    results = await asyncio.gather(
        asyncio.create_task(apply_simultaneously()),
        asyncio.create_task(apply_simultaneously()),
    )

    assert results.count(DraftState.COLLECTING) == 1
    assert results.count(None) == 1
    async with sessions() as db:
        current = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert current is not None and current.version == 2
        receipt_count = await db.scalar(
            select(func.count())
            .select_from(ChatIntakeProcessedEvent)
            .where(ChatIntakeProcessedEvent.event_id == event_id)
        )
        assert receipt_count == 1


@pytest.mark.asyncio
async def test_active_draft_uniqueness_and_stale_version_are_race_safe(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    async with sessions() as db:
        first_draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"race-{owner_id}",
            now=now,
            idle_timeout=timedelta(minutes=30),
        )
        assert first_draft is not None
        await db.commit()
    async with sessions() as db:
        pending_user = User(
            username=f"unique-race-{uuid.uuid4().hex}",
            line_user_id_hash=uuid.uuid4().hex,
            role=UserRole.USER,
            is_active=True,
        )
        db.add(pending_user)
        await db.flush()
        duplicate_draft = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"race-{owner_id}-duplicate",
            now=now,
            idle_timeout=timedelta(minutes=30),
            event_id=f"unique-create-event-{owner_id}",
        )
        assert duplicate_draft is None
        pending_user_id = pending_user.id
        await db.commit()
        assert await db.get(User, pending_user_id) is not None
        await db.execute(User.__table__.delete().where(User.id == pending_user_id))
        await db.commit()
    async with sessions() as db:
        first = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"race-{owner_id}",
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now,
            event_id=f"race-event-1-{owner_id}",
        )
        assert first is not None
        await db.commit()
        cancelled = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"race-{owner_id}",
            expected_version=2,
            action=CancelDraft(confirmed=True),
            now=now + timedelta(seconds=1),
            event_id=f"race-cancel-{owner_id}",
        )
        assert cancelled is not None and cancelled.state is DraftState.CANCELLED
        await db.commit()
        replacement = await create_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"replacement-{owner_id}",
            now=now + timedelta(seconds=2),
            idle_timeout=timedelta(minutes=30),
        )
        assert replacement is not None
        await db.commit()
    async with sessions() as db:
        delayed = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"race-{owner_id}",
            expected_version=2,
            action=CancelDraft(confirmed=True),
            now=now + timedelta(seconds=3),
            event_id=f"race-delayed-{owner_id}",
        )
        assert delayed is None
        stale = await transition_draft(
            db,
            owner_id=owner_id,
            channel="line",
            draft_id=f"race-{owner_id}",
            expected_version=1,
            action=AcknowledgeNotice(),
            now=now,
            event_id=f"race-event-2-{owner_id}",
        )
        assert stale is None
        current = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert current is not None and current.draft_id == f"replacement-{owner_id}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "stored_state", "stored_answers"),
    [
        (RecordAnswer(field="topic", value="kept"), DraftState.COLLECTING, [["topic", "kept"]]),
        (CancelDraft(confirmed=True), DraftState.CANCELLED, []),
    ],
    ids=["answer", "cancel"],
)
async def test_expiry_on_read_does_not_overwrite_concurrent_transition(
    draft_sessions, action, stored_state, stored_answers
):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    draft_id = f"read-race-{owner_id}"
    async with sessions() as db:
        await create_draft(
            db, owner_id=owner_id, channel="line", draft_id=draft_id,
            now=now, idle_timeout=timedelta(minutes=1),
        )
        await transition_draft(
            db, owner_id=owner_id, channel="line", draft_id=draft_id, expected_version=1,
            action=AcknowledgeNotice(), now=now, event_id=f"read-race-ack-{owner_id}",
        )
        await db.commit()

    async def read_at_old_deadline():
        async with sessions() as db:
            snapshot = await load_draft(
                db, owner_id=owner_id, channel="line", now=now + timedelta(minutes=1)
            )
            await db.commit()
            return snapshot

    async with sessions() as writer:
        applied = await transition_draft(
            writer, owner_id=owner_id, channel="line", draft_id=draft_id, expected_version=2,
            action=action, now=now + timedelta(seconds=59), event_id=f"read-race-write-{owner_id}",
        )
        assert applied is not None
        reader = asyncio.create_task(read_at_old_deadline())
        await asyncio.sleep(0.5)
        assert not reader.done(), "reader must wait for the writer's row lock"
        await writer.commit()
    loaded = await asyncio.wait_for(reader, timeout=10)

    assert loaded == (applied if stored_state is DraftState.COLLECTING else None)
    async with sessions() as db:
        row = await db.scalar(select(ChatIntakeDraft).where(ChatIntakeDraft.draft_id == draft_id))
        assert (row.state, row.version, row.answers) == (stored_state.value, 3, stored_answers)


@pytest.mark.asyncio
async def test_restart_resumes_pending_field_and_review_stays_the_only_active_draft(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    draft_id = f"restart-{owner_id}"

    async def apply(action, version):
        async with sessions() as db:
            result = await transition_draft(
                db, owner_id=owner_id, channel="line", draft_id=draft_id, expected_version=version,
                action=action, now=now, event_id=f"restart-{version}-{owner_id}",
            )
            await db.commit()
            return result

    async def reload():
        async with sessions() as db:
            return await load_draft(db, owner_id=owner_id, channel="line", now=now)

    async with sessions() as db:
        await create_draft(
            db, owner_id=owner_id, channel="line", draft_id=draft_id,
            now=now, idle_timeout=timedelta(minutes=30),
        )
        await db.commit()
    await apply(AcknowledgeNotice(), 1)
    await apply(RecordAnswer("district_id", "7", next_field="sub_district_id"), 2)

    resumed = await reload()
    assert resumed.pending_field == "sub_district_id"
    assert resumed.answers == (("district_id", "7"),)

    await apply(RecordAnswer("sub_district_id", "9"), 3)
    await apply(ReviewAnswers(), 4)
    assert (await reload()).state is DraftState.REVIEW
    async with sessions() as db:
        assert await create_draft(
            db, owner_id=owner_id, channel="line", draft_id=f"second-{owner_id}",
            now=now, idle_timeout=timedelta(minutes=30),
        ) is None

    assert (await apply(SubmitDraft(confirmed=True), 5)).state is DraftState.SUBMITTED
    assert await reload() is None


@pytest.mark.asyncio
async def test_staff_pause_parks_only_an_open_draft_without_an_event(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    draft_id = f"staff-pause-{owner_id}"
    async with sessions() as db:
        await create_draft(
            db, owner_id=owner_id, channel="line", draft_id=draft_id,
            now=now, idle_timeout=timedelta(minutes=30),
        )
        await pause_open_draft(db, owner_id=owner_id, channel="line", now=now)
        assert (await load_draft(db, owner_id=owner_id, channel="line", now=now)).state is DraftState.NOTICE
        await transition_draft(
            db, owner_id=owner_id, channel="line", draft_id=draft_id, expected_version=1,
            action=AcknowledgeNotice(), now=now, event_id=f"staff-pause-ack-{owner_id}",
        )
        await pause_open_draft(db, owner_id=owner_id, channel="line", now=now)
        await pause_open_draft(db, owner_id=owner_id, channel="line", now=now)
        paused = await load_draft(db, owner_id=owner_id, channel="line", now=now)
        assert (paused.state, paused.version) == (DraftState.PAUSED, 3)
        await db.commit()


@pytest.mark.asyncio
async def test_purge_clears_answers_of_abandoned_drafts_only(draft_sessions):
    sessions, owner_id = draft_sessions
    now = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    async with sessions() as db:
        for channel, timeout in (("idle", timedelta(minutes=1)), ("fresh", timedelta(minutes=30))):
            await create_draft(
                db, owner_id=owner_id, channel=channel, draft_id=f"{channel}-{owner_id}",
                now=now, idle_timeout=timeout,
            )
            await transition_draft(
                db, owner_id=owner_id, channel=channel, draft_id=f"{channel}-{owner_id}",
                expected_version=1, action=AcknowledgeNotice(), now=now,
                event_id=f"{channel}-ack-{owner_id}",
            )
            await transition_draft(
                db, owner_id=owner_id, channel=channel, draft_id=f"{channel}-{owner_id}",
                expected_version=2, action=RecordAnswer("description", "synthetic", next_field="agency"),
                now=now, event_id=f"{channel}-answer-{owner_id}",
            )
        await db.commit()

    async with sessions() as db:
        assert await expire_idle_drafts(db, now=now + timedelta(minutes=1)) == 1
        await db.commit()

    async with sessions() as db:
        rows = {
            row.channel: (row.state, row.answers, row.pending_field, row.version)
            for row in (await db.scalars(select(ChatIntakeDraft).where(ChatIntakeDraft.owner_id == owner_id)))
        }
    assert rows == {
        "idle": ("expired", [], None, 4),
        "fresh": ("collecting", [["description", "synthetic"]], "agency", 3),
    }
