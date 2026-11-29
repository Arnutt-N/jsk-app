"""Unit 2 verification suite on real PG16 and Redis (#03, #05, #12, #13, #14, #17, Perf)."""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from linebot.v3.webhooks import MessageEvent
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps
from app.api.v1.endpoints import webhook as webhook_module
from app.core.config import Settings, settings
from app.core.redis_client import redis_client
from app.core.webhook_timing import validate_webhook_timing
from app.core.websocket_manager import ConnectionManager
from app.main import app
from app.models.message import Message, MessageDirection, SenderRole
from app.models.user import ChatMode, User, UserRole
from app.models.webhook_effect import WebhookEffect
from app.models.webhook_event import ReplyDeliveryStatus, WebhookEvent
from app.services import outbox as outbox_mod
from app.services import webhook_effect_service
from app.services.live_chat_service import unread as unread_mod
from app.services.live_chat_service.unread import UnreadCountsMixin
from app.services.message_intake import broadcast as broadcast_mod
from app.services.outbox import effect_room, effect_sidebar, ephemeral, new_outbox
from app.tasks import webhook_recovery
from tests.identity_helpers import create_line_user


def _fresh_engine():
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


def _message_event(event_id: str, line_user_id: str, text_value: str = "hello") -> MessageEvent:
    return MessageEvent.from_dict(
        {
            "type": "message",
            "webhookEventId": event_id,
            "mode": "active",
            "timestamp": 1700000000000,
            "deliveryContext": {"isRedelivery": False},
            "source": {"type": "user", "userId": line_user_id},
            "replyToken": "reply-token",
            "message": {
                "id": f"m-{uuid.uuid4().hex[:10]}",
                "type": "text",
                "text": text_value,
                "quoteToken": "q",
            },
        }
    )


def test_outbox_rejects_untagged_callables_and_removes_other_alias():
    assert not hasattr(outbox_mod, "other")
    box = new_outbox()
    with pytest.raises(TypeError):
        box.append(AsyncMock())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        box.extend([AsyncMock()])  # type: ignore[list-item]
    box.append(ephemeral(AsyncMock()))
    box.append(effect_room(AsyncMock(), dedupe_key="k1"))
    box.append(effect_sidebar(AsyncMock(), dedupe_key="k1"))
    assert len(box) == 3


@pytest.mark.asyncio
async def test_human_mode_message_records_reply_none_not_unknown_pg16(monkeypatch):
    """#03: inbound messages in HUMAN mode queue room/sidebar effects without marking reply UNKNOWN."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:10]
    line_user_id = f"Uhuman{tag}"
    event_id = f"evt-human-{tag}"
    user_id = None
    try:
        async with Session() as db:
            user = await create_line_user(
                db,
                line_user_id,
                display_name="Human User",
                chat_mode=ChatMode.HUMAN,
            )
            db.add(
                WebhookEvent(
                    event_id=event_id,
                    event_type="MessageEvent",
                    payload={"source": {"userId": line_user_id}},
                )
            )
            await db.commit()
            user_id = user.id

        room_deliver = AsyncMock()
        sidebar_deliver = AsyncMock()
        monkeypatch.setattr(webhook_module, "AsyncSessionLocal", lambda: Session())
        monkeypatch.setattr(
            "app.services.message_intake.message_handler.deliver_room_effect",
            room_deliver,
        )
        monkeypatch.setattr(
            "app.services.message_intake.message_handler.deliver_sidebar_effect",
            sidebar_deliver,
        )

        event = _message_event(event_id, line_user_id, "need staff help")
        await webhook_module.process_webhook_events([event])

        room_deliver.assert_awaited_once()
        sidebar_deliver.assert_awaited_once()

        async with Session() as db:
            ev = await db.get(WebhookEvent, event_id)
            assert ev is not None
            assert ev.inbound_applied_at is not None
            assert ev.reply_status == ReplyDeliveryStatus.NONE

            eff = (
                await db.execute(
                    select(WebhookEffect).where(WebhookEffect.dedupe_key == f"{event_id}:inbound")
                )
            ).scalar_one()
            assert eff.room_delivered_at is not None
            assert eff.sidebar_delivered_at is not None
            assert eff.processed_at is not None
            assert eff.claimed_at is None
    finally:
        await redis_client.delete(f"{webhook_module.WEBHOOK_EVENT_KEY_PREFIX}{event_id}")
        async with Session() as db:
            await db.execute(
                delete(WebhookEffect).where(WebhookEffect.dedupe_key == f"{event_id}:inbound")
            )
            await db.execute(delete(WebhookEvent).where(WebhookEvent.event_id == event_id))
            if user_id is not None:
                await db.execute(delete(Message).where(Message.user_id == user_id))
                await db.execute(delete(User).where(User.id == user_id))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_partial_effect_failure_retries_only_missing_target_on_pg16(monkeypatch):
    """#05: room ok + sidebar fail retries ONLY sidebar on recovery; and vice versa."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:10]
    uid1 = f"Upart1{tag}"
    uid2 = f"Upart2{tag}"
    evt1 = f"evt-p1-{tag}"
    evt2 = f"evt-p2-{tag}"
    user_ids: list[int] = []
    try:
        async with Session() as db:
            u1 = await create_line_user(db, uid1, display_name="P1", chat_mode=ChatMode.HUMAN)
            u2 = await create_line_user(db, uid2, display_name="P2", chat_mode=ChatMode.HUMAN)
            await db.flush()
            user_ids = [u1.id, u2.id]
            db.add(WebhookEvent(event_id=evt1, event_type="MessageEvent", payload={}))
            db.add(WebhookEvent(event_id=evt2, event_type="MessageEvent", payload={}))
            await db.commit()

        # Case A: live delivery has room OK, sidebar FAIL on evt1.
        monkeypatch.setattr(webhook_module, "AsyncSessionLocal", lambda: Session())
        room_live_ok = AsyncMock()
        sidebar_live_fail = AsyncMock(side_effect=RuntimeError("redis pubsub timeout"))
        monkeypatch.setattr(
            "app.services.message_intake.message_handler.deliver_room_effect",
            room_live_ok,
        )
        monkeypatch.setattr(
            "app.services.message_intake.message_handler.deliver_sidebar_effect",
            sidebar_live_fail,
        )
        await webhook_module.process_webhook_events([_message_event(evt1, uid1, "msg1")])

        # Case B: live delivery has room FAIL, sidebar OK on evt2.
        monkeypatch.setattr(
            "app.services.message_intake.message_handler.deliver_room_effect",
            AsyncMock(side_effect=RuntimeError("room ws down")),
        )
        monkeypatch.setattr(
            "app.services.message_intake.message_handler.deliver_sidebar_effect",
            AsyncMock(),
        )
        await webhook_module.process_webhook_events([_message_event(evt2, uid2, "msg2")])

        async with Session() as db:
            e1 = (
                await db.execute(
                    select(WebhookEffect).where(WebhookEffect.dedupe_key == f"{evt1}:inbound")
                )
            ).scalar_one()
            e2 = (
                await db.execute(
                    select(WebhookEffect).where(WebhookEffect.dedupe_key == f"{evt2}:inbound")
                )
            ).scalar_one()
            assert e1.room_delivered_at is not None
            assert e1.sidebar_delivered_at is None
            assert e1.processed_at is None
            assert e1.next_attempt_at is not None
            assert "redis pubsub timeout" in (e1.sidebar_last_error or "")

            assert e2.room_delivered_at is None
            assert e2.sidebar_delivered_at is not None
            assert e2.processed_at is None
            assert "room ws down" in (e2.room_last_error or "")

            # Make both rows past grace and past backoff for immediate recovery pass.
            past = datetime.now(timezone.utc) - timedelta(seconds=60)
            e1.created_at = past
            e1.next_attempt_at = past
            e2.created_at = past
            e2.next_attempt_at = past
            await db.commit()

        recovered_room_keys: list[str] = []
        recovered_sidebar_keys: list[str] = []

        async def _rec_room(snapshot):
            recovered_room_keys.append(snapshot.dedupe_key)

        async def _rec_sidebar(snapshot):
            recovered_sidebar_keys.append(snapshot.dedupe_key)

        monkeypatch.setattr(webhook_effect_service, "deliver_room_effect", _rec_room)
        monkeypatch.setattr(webhook_effect_service, "deliver_sidebar_effect", _rec_sidebar)

        completed, _ = await webhook_effect_service.recover_pending_effects(lambda: Session())
        assert completed == 2
        assert recovered_room_keys == [f"{evt2}:inbound"]
        assert recovered_sidebar_keys == [f"{evt1}:inbound"]

        async with Session() as db:
            e1 = (
                await db.execute(
                    select(WebhookEffect).where(WebhookEffect.dedupe_key == f"{evt1}:inbound")
                )
            ).scalar_one()
            e2 = (
                await db.execute(
                    select(WebhookEffect).where(WebhookEffect.dedupe_key == f"{evt2}:inbound")
                )
            ).scalar_one()
            assert e1.processed_at is not None
            assert e1.next_attempt_at is None
            assert e1.sidebar_last_error is None
            assert e2.processed_at is not None
            assert e2.room_last_error is None
    finally:
        await redis_client.delete(f"{webhook_module.WEBHOOK_EVENT_KEY_PREFIX}{evt1}")
        await redis_client.delete(f"{webhook_module.WEBHOOK_EVENT_KEY_PREFIX}{evt2}")
        async with Session() as db:
            await db.execute(
                delete(WebhookEffect).where(
                    WebhookEffect.dedupe_key.in_([f"{evt1}:inbound", f"{evt2}:inbound"])
                )
            )
            await db.execute(
                delete(WebhookEvent).where(WebhookEvent.event_id.in_([evt1, evt2]))
            )
            if user_ids:
                await db.execute(delete(Message).where(Message.user_id.in_(user_ids)))
                await db.execute(delete(User).where(User.id.in_(user_ids)))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_worker_skip_locked_recovery_races_on_pg16(monkeypatch):
    """#05 + #12: concurrent workers never claim or deliver the same receipt or effect twice."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:10]
    uid = f"Urace{tag}"
    evt_ids = [f"evt-race-{tag}-{i}" for i in range(4)]
    eff_keys = [f"eff-race-{tag}-{i}:inbound" for i in range(4)]
    user_id = None
    msg_ids: list[int] = []
    try:
        stale = datetime.now(timezone.utc) - timedelta(seconds=60)
        async with Session() as db:
            user = await create_line_user(db, uid, display_name="Race User", chat_mode=ChatMode.HUMAN)
            await db.flush()
            user_id = user.id
            for idx, eid in enumerate(evt_ids):
                msg = Message(
                    user_id=user.id,
                    direction=MessageDirection.INCOMING,
                    message_type="text",
                    content=f"race-{idx}",
                    sender_role=SenderRole.USER,
                )
                db.add(msg)
                await db.flush()
                msg_ids.append(msg.id)
                db.add(
                    WebhookEffect(
                        dedupe_key=eff_keys[idx],
                        line_user_id=uid,
                        message_id=msg.id,
                        created_at=stale + timedelta(seconds=idx),
                    )
                )
                db.add(
                    WebhookEvent(
                        event_id=eid,
                        event_type="MessageEvent",
                        payload={
                            "type": "message",
                            "webhookEventId": eid,
                            "mode": "active",
                            "timestamp": 1700000000000,
                            "deliveryContext": {"isRedelivery": False},
                            "source": {"type": "user", "userId": uid},
                            "message": {"id": f"rm-{idx}-{tag}", "type": "text", "text": f"ev-{idx}"},
                        },
                        received_at=stale + timedelta(seconds=idx),
                    )
                )
            await db.commit()

        # Effect race between two concurrent recover_pending_effects calls.
        delivered_room: list[str] = []

        async def _slow_room(snapshot):
            await asyncio.sleep(0.02)
            delivered_room.append(snapshot.dedupe_key)

        monkeypatch.setattr(webhook_effect_service, "deliver_room_effect", _slow_room)
        monkeypatch.setattr(webhook_effect_service, "deliver_sidebar_effect", AsyncMock())

        r1, r2 = await asyncio.gather(
            webhook_effect_service.recover_pending_effects(lambda: Session(), limit=2),
            webhook_effect_service.recover_pending_effects(lambda: Session(), limit=2),
        )
        assert r1[0] + r2[0] == 4
        assert sorted(delivered_room) == sorted(eff_keys)

        # Receipt race between two concurrent _recover_pending calls.
        dispatched_events: list[str] = []

        async def _fake_process(events, *, preclaimed_tokens=None):
            assert preclaimed_tokens is not None
            await asyncio.sleep(0.02)
            for ev in events:
                dispatched_events.append(ev.webhook_event_id)

        monkeypatch.setattr(webhook_recovery, "AsyncSessionLocal", lambda: Session())
        monkeypatch.setattr(webhook_recovery, "RECEIPT_RECOVERY_BATCH_SIZE", 2)
        monkeypatch.setattr(webhook_module, "process_webhook_events", _fake_process)

        c1, c2 = await asyncio.gather(
            webhook_recovery._recover_pending(),
            webhook_recovery._recover_pending(),
        )
        assert c1 + c2 == 4
        assert len(dispatched_events) == 4
        assert len(set(dispatched_events)) == 4
    finally:
        async with Session() as db:
            await db.execute(delete(WebhookEffect).where(WebhookEffect.dedupe_key.in_(eff_keys)))
            await db.execute(delete(WebhookEvent).where(WebhookEvent.event_id.in_(evt_ids)))
            if msg_ids:
                await db.execute(delete(Message).where(Message.id.in_(msg_ids)))
            if user_id is not None:
                await db.execute(delete(User).where(User.id == user_id))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_bounded_oldest_first_recovery_and_health_endpoint_pg16(monkeypatch, test_client):
    """#12: deterministic oldest-first ordering, bounded purge, admin health metrics, and PG16 EXPLAIN."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:10]
    base_time = datetime.now(timezone.utc) - timedelta(seconds=120)
    pending_ids = [
        f"evt-b-{tag}-c",
        f"evt-b-{tag}-a",
        f"evt-b-{tag}-b",
    ]
    expired_id = f"evt-exp-{tag}"
    try:
        async with Session() as db:
            # Two tied at base_time to verify tie-breaker event_id ordering, plus one later row.
            def _sdk_payload(eid: str, txt: str) -> dict:
                return {
                    "type": "message",
                    "webhookEventId": eid,
                    "mode": "active",
                    "timestamp": 1700000000000,
                    "deliveryContext": {"isRedelivery": False},
                    "source": {"type": "user", "userId": "U1"},
                    "message": {"id": f"m-{eid}", "type": "text", "text": txt},
                }

            db.add(
                WebhookEvent(
                    event_id=pending_ids[0],
                    event_type="MessageEvent",
                    payload=_sdk_payload(pending_ids[0], "3"),
                    received_at=base_time + timedelta(seconds=10),
                )
            )
            db.add(
                WebhookEvent(
                    event_id=pending_ids[1],
                    event_type="MessageEvent",
                    payload=_sdk_payload(pending_ids[1], "1"),
                    received_at=base_time,
                )
            )
            db.add(
                WebhookEvent(
                    event_id=pending_ids[2],
                    event_type="MessageEvent",
                    payload=_sdk_payload(pending_ids[2], "2"),
                    received_at=base_time,
                )
            )
            db.add(
                WebhookEvent(
                    event_id=expired_id,
                    event_type="MessageEvent",
                    payload=_sdk_payload(expired_id, "exp"),
                    received_at=datetime.now(timezone.utc) - timedelta(seconds=settings.WEBHOOK_EVENT_TTL + 60),
                )
            )
            await db.commit()

        seen_order: list[str] = []

        async def _record_process(events, *, preclaimed_tokens=None):
            for ev in events:
                seen_order.append(ev.webhook_event_id)

        monkeypatch.setattr(webhook_recovery, "AsyncSessionLocal", lambda: Session())
        monkeypatch.setattr(webhook_recovery, "RECEIPT_RECOVERY_BATCH_SIZE", 2)
        monkeypatch.setattr(webhook_module, "process_webhook_events", _record_process)

        assert await webhook_recovery._recover_pending() == 2
        assert await webhook_recovery._recover_pending() == 1
        assert seen_order == [pending_ids[1], pending_ids[2], pending_ids[0]]

        # Expired receipt purged and metrics recorded.
        async with Session() as db:
            assert await db.get(WebhookEvent, expired_id) is None
            plan_rows = (
                await db.execute(
                    text(
                        "EXPLAIN SELECT event_id FROM webhook_events "
                        "WHERE inbound_applied_at IS NULL AND inbound_error IS NULL "
                        "ORDER BY received_at ASC, event_id ASC LIMIT 200"
                    )
                )
            ).scalars().all()
            assert any("webhook_events" in row for row in plan_rows)

        # Admin-gated health endpoint returns recovery metrics & pending gauges.
        app.dependency_overrides[deps.get_current_admin] = lambda: SimpleNamespace(
            id=1, role=UserRole.SUPER_ADMIN, is_active=True
        )
        try:
            resp = test_client.get("/api/v1/health/webhook-recovery")
            assert resp.status_code == 200
            body = resp.json()
            assert "events_recovered_total" in body
            assert "pending_events" in body
            assert "oldest_pending_age_seconds" in body
        finally:
            app.dependency_overrides.pop(deps.get_current_admin, None)
    finally:
        async with Session() as db:
            await db.execute(
                delete(WebhookEvent).where(
                    WebhookEvent.event_id.in_(pending_ids + [expired_id])
                )
            )
            await db.commit()
        await engine.dispose()


def test_webhook_timing_bounds_reject_overlapping_and_never_leak_secrets():
    """#13: impossible recovery windows fail at startup without leaking DATABASE_URL/SECRET_KEY."""
    validate_webhook_timing(
        ttl_seconds=300,
        event_claim_seconds=120,
        effect_claim_seconds=120,
        grace_seconds=30,
        interval_seconds=15,
    )
    validate_webhook_timing(
        ttl_seconds=200,
        event_claim_seconds=60,
        effect_claim_seconds=60,
        grace_seconds=30,
        interval_seconds=15,
    )

    canary = "super_secret_canary_password_999"
    base = dict(
        _env_file=None,
        DATABASE_URL=f"postgresql+asyncpg://postgres:{canary}@localhost:5432/skn_app_db",
        SECRET_KEY="s" * 40,
        LINE_LOGIN_CHANNEL_ID="2000000000",
        ENCRYPTION_KEY="zsi41Kqura0QA7xUGAtHnwoAnPP3IAddcu-cb2mfGCA=",
        LINE_ID_HMAC_KEY="test-hmac-key-0123456789abcdef01",
    )
    with pytest.raises(RuntimeError) as exc_info:
        Settings(**base, WEBHOOK_EVENT_TTL=150, WEBHOOK_EVENT_CLAIM_SECONDS=120)
    assert canary not in str(exc_info.value)
    assert "input_value" not in str(exc_info.value)

    with pytest.raises(RuntimeError):
        Settings(**base, WEBHOOK_RECOVERY_INTERVAL_SECONDS=0)


@pytest.mark.asyncio
async def test_unread_skips_full_history_when_markers_present_and_handles_shortcuts_pg16(monkeypatch):
    """#14: zero total scan when all markers exist; 1-ts scalar shortcut; 0 queries when owner missing."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid.uuid4().hex[:10]
    uid = f"Uunread{tag}"
    user_id = None
    svc = UnreadCountsMixin()
    now = datetime.now(timezone.utc)
    try:
        async with Session() as db:
            user = await create_line_user(db, uid, display_name="Unread User")
            await db.flush()
            user_id = user.id
            for offset in (-120, -30, -5):
                db.add(
                    Message(
                        user_id=user.id,
                        direction=MessageDirection.INCOMING,
                        message_type="text",
                        content=f"m{offset}",
                        sender_role=SenderRole.USER,
                        created_at=now + timedelta(seconds=offset),
                    )
                )
            await db.commit()

        t_shared = (now - timedelta(seconds=60)).isoformat()
        t_recent = (now - timedelta(seconds=10)).isoformat()

        # 1) Unknown LINE user fast-returns 0 with 0 DB queries.
        fake_db = SimpleNamespace(
            scalar=AsyncMock(side_effect=AssertionError("must not query")),
            execute=AsyncMock(side_effect=AssertionError("must not query")),
        )
        monkeypatch.setattr(unread_mod.redis_client, "mget", AsyncMock(return_value=[t_shared]))
        monkeypatch.setattr(unread_mod, "resolve_by_line_id", AsyncMock(return_value=None))
        assert await svc.get_unread_counts_for_admins("Umissing", ["1"], fake_db) == {"1": 0}

        # 2) All valid markers sharing 1 distinct timestamp -> single scalar query (no VALUES).
        monkeypatch.setattr(unread_mod.redis_client, "mget", AsyncMock(return_value=[t_shared, t_shared]))
        async with Session() as db:
            counts_shared = await svc.get_unread_counts_for_admins(
                uid, ["1", "1", "2"], db, user_id=user_id
            )
            assert counts_shared == {"1": 2, "2": 2}

        # 3) Distinct valid markers -> skips total count, computes exact per-admin values.
        monkeypatch.setattr(unread_mod.redis_client, "mget", AsyncMock(return_value=[t_shared, t_recent]))
        async with Session() as db:
            counts_diff = await svc.get_unread_counts_for_admins(
                uid, ["1", "2"], db, user_id=user_id
            )
            assert counts_diff == {"1": 2, "2": 1}

        # 4) Mixed valid + corrupt/missing markers -> exact full count for missing, partial for valid.
        monkeypatch.setattr(unread_mod.redis_client, "mget", AsyncMock(return_value=[t_recent, "not-iso", None]))
        async with Session() as db:
            counts_mixed = await svc.get_unread_counts_for_admins(
                uid, ["1", "2", "3"], db, user_id=user_id
            )
            assert counts_mixed == {"1": 1, "2": 3, "3": 3}
    finally:
        async with Session() as db:
            if user_id is not None:
                await db.execute(delete(Message).where(Message.user_id == user_id))
                await db.execute(delete(User).where(User.id == user_id))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_worker_sidebar_pubsub_and_bounded_ws_fanout(monkeypatch):
    """#17 + Perf: cross-worker Pub/Sub sidebar delivery, disconnect cleanup, and bounded WS fanout."""
    worker_a = ConnectionManager()
    worker_b = ConnectionManager()
    worker_a._pubsub_initialized = True
    worker_b._pubsub_initialized = True

    delivered_to_b: list[dict] = []

    class _FakeWs:
        def __init__(self, delay: float = 0.0, collector: list[dict] | None = None):
            self.delay = delay
            self.collector = collector if collector is not None else []

        async def send_json(self, data: dict):
            if self.delay:
                await asyncio.sleep(self.delay)
            self.collector.append(data)

    ws_b = _FakeWs(collector=delivered_to_b)
    worker_b.connections["202"] = {ws_b}
    worker_b.ws_to_admin[ws_b] = "202"
    worker_b.ws_rooms[ws_b] = set()

    # Fake Pub/Sub forwarding messages between A and B.
    published_events: list[dict] = []

    async def fake_publish(channel: str, msg: dict) -> bool:
        published_events.append((channel, msg))
        return True

    monkeypatch.setattr("app.core.websocket_manager.pubsub_manager.publish", fake_publish)
    monkeypatch.setattr(
        "app.services.message_intake.broadcast.get_ws_manager",
        lambda: worker_a,
    )

    snapshot = webhook_effect_service.InboundEffectSnapshot(
        dedupe_key="evt-x:inbound",
        event_id="evt-x",
        line_user_id="Ucross",
        message_id=99,
        message_type="text",
        content="cross-worker hi",
        payload=None,
        direction="INCOMING",
        sender_role="USER",
        created_at_iso=datetime.now(timezone.utc).isoformat(),
        user_id=7,
        display_name="Cross User",
        picture_url=None,
        chat_mode="HUMAN",
    )
    await broadcast_mod.notify_sidebar_from_snapshot(snapshot)
    assert len(published_events) == 1
    channel, raw_payload = published_events[0]
    assert channel == ConnectionManager.SIDEBAR_CHANNEL

    # Worker A loopback ignores its own _origin.
    await worker_a._handle_remote_sidebar(raw_payload)

    # Worker B delivers personalized unread count to local admin 202 and omits missing keys on race miss.
    live_svc_stub = SimpleNamespace(get_unread_counts_for_admins=AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.message_intake.broadcast.get_ws_manager", lambda: worker_b)
    monkeypatch.setattr("app.services.message_intake.broadcast.get_live_chat_service", lambda: live_svc_stub)

    class _NoopCtx:
        async def __aenter__(self):
            return SimpleNamespace()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.services.message_intake.broadcast.AsyncSessionLocal", lambda: _NoopCtx())
    await worker_b._handle_remote_sidebar(raw_payload)

    assert len(delivered_to_b) == 1
    assert delivered_to_b[0]["payload"]["line_user_id"] == "Ucross"
    # Registration-race miss omits unread_count rather than zeroing it.
    assert "unread_count" not in delivered_to_b[0]["payload"]

    # Bounded concurrent WS fan-out benchmark + per-socket strict ordering + disconnect cleanup.
    mgr = ConnectionManager()
    slow_ws = _FakeWs(delay=0.18)
    fast_sockets = [_FakeWs(delay=0.01) for _ in range(15)]
    for i, s in enumerate([slow_ws, *fast_sockets]):
        aid = f"adm-{i}"
        mgr.connections[aid] = {s}
        mgr.ws_to_admin[s] = aid
        mgr.ws_rooms[s] = set()
    mgr.touch_presence = AsyncMock()  # isolate socket fanout timing

    t0 = time.monotonic()
    await mgr._broadcast_local({"type": "ping"})
    elapsed = time.monotonic() - t0
    # 15 fast + 1 slow concurrently stays near slow_ws latency (~0.18s), not linear sum.
    assert elapsed < 0.35

    # Per-socket ordering check across concurrent tasks to the same socket.
    ordered_ws = _FakeWs(delay=0.005)
    mgr.connections["ordered"] = {ordered_ws}
    mgr.ws_to_admin[ordered_ws] = "ordered"
    mgr.ws_rooms[ordered_ws] = set()
    await asyncio.gather(*(mgr.send_personal(ordered_ws, {"seq": k}) for k in range(6)))
    assert [m["seq"] for m in ordered_ws.collector] == [0, 1, 2, 3, 4, 5]

    # Disconnect releases _socket_locks and _last_presence_touch entries.
    mgr._last_presence_touch["ordered"] = time.monotonic()
    await mgr.disconnect(ordered_ws)
    assert ordered_ws not in mgr._socket_locks
    assert "ordered" not in mgr._last_presence_touch
