"""PG16 + API integration checks for broadcast snapshot hold, single-UPDATE CAS writes,
due ID discovery, and LINE payload validation (#02, Perf, #16)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps as api_deps
from app.core.config import settings
from app.main import app
from app.models.broadcast import Broadcast, BroadcastStatus, BroadcastType
from app.models.reply_object import ObjectType, ReplyObject
from app.models.user import UserRole
from app.services.broadcast_service import (
    BroadcastClaimConflict,
    BroadcastService,
    BroadcastValidationError,
    broadcast_service,
)
from app.tasks.broadcast_scheduler import _process_due_broadcasts


def _fresh_engine():
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


@pytest.mark.asyncio
async def test_legacy_scheduled_object_ref_without_snapshot_is_held_never_sent_edited():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    obj_id = f"legacy_tpl_{suffix}"
    svc = BroadcastService()
    api = AsyncMock()
    svc._api = api
    original_service_api = broadcast_service._api
    broadcast_service._api = api

    reply_pk = None
    bc_id = None
    try:
        async with Session() as db:
            ro = ReplyObject(
                object_id=obj_id,
                name="Legacy Template",
                object_type=ObjectType.TEXT,
                payload={"text": "original approved text"},
                is_active=True,
            )
            db.add(ro)
            await db.flush()
            reply_pk = ro.id

            legacy_due = Broadcast(
                title=f"legacy-due-{suffix}",
                message_type=BroadcastType.OBJECT_REF,
                content={"object_id": obj_id},
                target_audience="all",
                status=BroadcastStatus.SCHEDULED,
                scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=2),
                scheduled_content_snapshot=None,
            )
            db.add(legacy_due)
            await db.commit()
            bc_id = legacy_due.id

        # Simulate template edit after pre-upgrade schedule creation
        async with Session() as db:
            ro = (await db.execute(select(ReplyObject).where(ReplyObject.id == reply_pk))).scalar_one()
            ro.payload = {"text": "edited malicious text"}
            await db.commit()

        async with Session() as db:
            await _process_due_broadcasts(db)

        api.broadcast.assert_not_awaited()
        async with Session() as db:
            refreshed = await db.get(Broadcast, bc_id)
            assert refreshed.status == BroadcastStatus.INVALID
    finally:
        broadcast_service._api = original_service_api
        async with Session() as db:
            if bc_id is not None:
                bc = await db.get(Broadcast, bc_id)
                if bc is not None:
                    await db.delete(bc)
            if reply_pk is not None:
                ro = await db.get(ReplyObject, reply_pk)
                if ro is not None:
                    await db.delete(ro)
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_schedule_writes_single_update_single_snapshot_and_version_increments_by_one(monkeypatch):
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    svc = BroadcastService()
    bc_id = None

    update_statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_updates(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("UPDATE BROADCASTS"):
            update_statements.append(statement)

    snapshot_calls = {"n": 0}
    orig_snapshot = BroadcastService._snapshot

    def _counting_snapshot(messages):
        snapshot_calls["n"] += 1
        return orig_snapshot(messages)

    monkeypatch.setattr(BroadcastService, "_snapshot", staticmethod(_counting_snapshot))

    try:
        async with Session() as db:
            bc = await svc.create_broadcast(
                db,
                title=f"single-write-{uuid.uuid4().hex[:8]}",
                message_type=BroadcastType.TEXT,
                content={"text": "hello"},
            )
            bc_id = bc.id
            assert bc.payload_version == 1

            update_statements.clear()
            snapshot_calls["n"] = 0
            scheduled = await svc.schedule_broadcast(
                db, bc, datetime.now(timezone.utc) + timedelta(hours=1)
            )
            assert snapshot_calls["n"] == 1
            assert len(update_statements) == 1
            assert scheduled.payload_version == 2
            assert scheduled.status == BroadcastStatus.SCHEDULED
            assert scheduled.scheduled_content_snapshot == [{"type": "text", "text": "hello"}]

            # Stale edit from version 1 fails
            stale = SimpleNamespace(
                id=bc_id,
                title="stale",
                payload_version=1,
            )
            with pytest.raises(BroadcastClaimConflict):
                await svc.update_broadcast(db, stale, title="should fail")

            # Single UPDATE on cancel_broadcast as well
            update_statements.clear()
            cancelled = await svc.cancel_broadcast(db, scheduled)
            assert len(update_statements) == 1
            assert cancelled.payload_version == 3
            assert cancelled.status == BroadcastStatus.CANCELLED
    finally:
        async with Session() as db:
            if bc_id is not None:
                bc = await db.get(Broadcast, bc_id)
                if bc is not None:
                    await db.delete(bc)
                    await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_due_broadcast_discovery_returns_ids_only_excluding_invalid_and_future():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    svc = BroadcastService()
    created_ids: list[int] = []
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    future = datetime.now(timezone.utc) + timedelta(hours=2)

    try:
        async with Session() as db:
            due = Broadcast(
                title="due-ok",
                message_type=BroadcastType.TEXT,
                content={"text": "due"},
                status=BroadcastStatus.SCHEDULED,
                scheduled_at=past,
                scheduled_content_snapshot=[{"type": "text", "text": "due"}],
            )
            future_row = Broadcast(
                title="future-ok",
                message_type=BroadcastType.TEXT,
                content={"text": "later"},
                status=BroadcastStatus.SCHEDULED,
                scheduled_at=future,
                scheduled_content_snapshot=[{"type": "text", "text": "later"}],
            )
            invalid_row = Broadcast(
                title="invalid",
                message_type=BroadcastType.TEXT,
                content={"text": ""},
                status=BroadcastStatus.INVALID,
                scheduled_at=past,
            )
            db.add_all([due, future_row, invalid_row])
            await db.commit()
            created_ids = [due.id, future_row.id, invalid_row.id]

        async with Session() as db:
            discovered = await svc.get_due_scheduled(db, limit=50)
            assert all(isinstance(x, int) for x in discovered)
            assert due.id in discovered
            assert future_row.id not in discovered
            assert invalid_row.id not in discovered

            idx_def = (
                await db.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE tablename = 'broadcasts' AND indexname = 'ix_broadcasts_scheduled_due'"
                    )
                )
            ).scalar_one()
            assert "SCHEDULED" in idx_def

            await db.execute(text("SET LOCAL enable_seqscan = off"))
            await db.execute(text("SET LOCAL enable_bitmapscan = off"))
            plan_lines = (
                await db.execute(
                    text(
                        "EXPLAIN SELECT id FROM broadcasts "
                        "WHERE status = 'SCHEDULED' AND scheduled_at IS NOT NULL "
                        "AND scheduled_at <= now() ORDER BY scheduled_at, id LIMIT 20"
                    )
                )
            ).scalars().all()
            assert any("ix_broadcasts_scheduled_due" in line for line in plan_lines), plan_lines
    finally:
        async with Session() as db:
            for bid in created_ids:
                row = await db.get(Broadcast, bid)
                if row is not None:
                    await db.delete(row)
            await db.commit()
        await engine.dispose()


def test_broadcast_validation_line_limits_flex_and_object_ref(test_client):
    async def _override():
        yield SimpleNamespace(id=1, role=UserRole.SUPER_ADMIN, is_active=True)

    app.dependency_overrides[api_deps.get_current_user] = _override
    created_ids: list[int] = []
    try:
        # 5000 UTF-16 code units succeeds (both ASCII and non-BMP surrogate pairs)
        ok_ascii = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "Exact 5000 ASCII",
                "message_type": "text",
                "content": {"text": "a" * 5000},
                "dry_run": True,
            },
        )
        assert ok_ascii.status_code == 200
        assert ok_ascii.json()["messages_valid"] is True

        ok_utf16 = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "Exact 5000 UTF16",
                "message_type": "text",
                "content": {"text": "a" * 4998 + "\U0001f600"},
                "dry_run": True,
            },
        )
        assert ok_utf16.status_code == 200
        assert ok_utf16.json()["messages_valid"] is True

        # 5001 UTF-16 code units fails preview AND fails create with 400
        too_long_text = "a" * 4999 + "\U0001f600"
        bad_dry = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "Over 5000 UTF16",
                "message_type": "text",
                "content": {"text": too_long_text},
                "dry_run": True,
            },
        )
        assert bad_dry.status_code == 200
        assert bad_dry.json()["messages_valid"] is False
        assert bad_dry.json()["validation_error"]

        bad_create = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "Over 5000 create",
                "message_type": "text",
                "content": {"text": too_long_text},
                "dry_run": False,
            },
        )
        assert bad_create.status_code == 400

        # Malformed Flex returns 200 messages_valid=False (never 500) and create returns 400
        bad_flex = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "Bad Flex",
                "message_type": "flex",
                "content": {"alt_text": "ok", "flex": {"type": "invalid_type"}},
                "dry_run": True,
            },
        )
        assert bad_flex.status_code == 200
        assert bad_flex.json()["messages_valid"] is False

        bad_flex_create = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "Bad Flex Create",
                "message_type": "flex",
                "content": {"alt_text": "ok", "flex": {"bad": 1}},
            },
        )
        assert bad_flex_create.status_code == 400

        # Non-HTTPS image URL rejected
        bad_img = test_client.post(
            "/api/v1/admin/broadcasts",
            json={
                "title": "HTTP image",
                "message_type": "image",
                "content": {"original_url": "http://example.com/a.jpg"},
                "dry_run": True,
            },
        )
        assert bad_img.status_code == 200
        assert bad_img.json()["messages_valid"] is False
    finally:
        app.dependency_overrides.clear()
        _ = created_ids


@pytest.mark.asyncio
async def test_object_ref_resolving_to_invalid_reply_object_rejected_and_marks_invalid():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    obj_id = f"oversize_obj_{suffix}"
    svc = BroadcastService()
    reply_pk = None
    bc_id = None

    try:
        async with Session() as db:
            ro = ReplyObject(
                object_id=obj_id,
                name="Oversize Template",
                object_type=ObjectType.TEXT,
                payload={"text": "x" * 5001},
                is_active=True,
            )
            db.add(ro)
            await db.flush()
            reply_pk = ro.id

            bc = Broadcast(
                title=f"ref-bad-{suffix}",
                message_type=BroadcastType.OBJECT_REF,
                content={"object_id": obj_id},
                status=BroadcastStatus.DRAFT,
            )
            db.add(bc)
            await db.commit()
            bc_id = bc.id

            with pytest.raises(BroadcastValidationError):
                await svc.schedule_broadcast(
                    db, bc, datetime.now(timezone.utc) + timedelta(hours=1)
                )

            with pytest.raises(BroadcastValidationError):
                await svc.send_broadcast(db, bc)

            refreshed = await db.get(Broadcast, bc_id)
            assert refreshed.status == BroadcastStatus.INVALID
    finally:
        async with Session() as db:
            if bc_id is not None:
                row = await db.get(Broadcast, bc_id)
                if row is not None:
                    await db.delete(row)
            if reply_pk is not None:
                ro = await db.get(ReplyObject, reply_pk)
                if ro is not None:
                    await db.delete(ro)
            await db.commit()
        await engine.dispose()
