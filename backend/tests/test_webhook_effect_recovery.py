"""F08 + #05: per-target internal fan-out recovery and idempotent intent storage."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import webhook_effect_service
from app.services.delivery_outcome import DeliveryOutcome
from app.services.outbox import OutboxKind
from app.tasks import webhook_recovery


def _snapshot(**overrides):
    values = dict(
        dedupe_key="evt-1:inbound",
        event_id="evt-1",
        line_user_id="U1",
        message_id=10,
        message_type="text",
        content="hi",
        payload=None,
        direction="INCOMING",
        sender_role="USER",
        created_at_iso=datetime.now(timezone.utc).isoformat(),
        user_id=1,
        display_name="User 1",
        picture_url=None,
        chat_mode="BOT",
        room_delivered=False,
        sidebar_delivered=False,
    )
    values.update(overrides)
    return webhook_effect_service.InboundEffectSnapshot(**values)


def _effect(**overrides):
    values = dict(
        id=1,
        message_id=10,
        line_user_id="U1",
        processed_at=None,
        room_delivered_at=None,
        sidebar_delivered_at=None,
        attempts=0,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=60),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class _DummySession:
    def __init__(self):
        self.committed = 0
        self.executed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        self.executed.append(stmt)
        return SimpleNamespace(scalar_one_or_none=lambda: "ok")

    async def commit(self):
        self.committed += 1


@pytest.mark.asyncio
async def test_recovery_replays_only_undelivered_target_and_commits(monkeypatch):
    effect = _effect(room_delivered_at=datetime.now(timezone.utc))
    snapshot = _snapshot(room_delivered=True, sidebar_delivered=False)
    sessions = [_DummySession(), _DummySession()]

    monkeypatch.setattr(
        webhook_recovery,
        "AsyncSessionLocal",
        lambda: sessions.pop(0),
    )
    monkeypatch.setattr(
        webhook_effect_service,
        "claim_pending_effects",
        AsyncMock(return_value=([(effect, snapshot)], False)),
    )
    room_deliver = AsyncMock()
    sidebar_deliver = AsyncMock()
    monkeypatch.setattr(webhook_effect_service, "deliver_room_effect", room_deliver)
    monkeypatch.setattr(webhook_effect_service, "deliver_sidebar_effect", sidebar_deliver)

    recorded = []

    async def fake_record(_db, results, *, claim_token=None):
        recorded.extend(results)
        return len(results)

    monkeypatch.setattr(webhook_effect_service, "record_effect_recovery_results", fake_record)

    count = await webhook_recovery._recover_effects()

    assert count == 1
    room_deliver.assert_not_awaited()
    sidebar_deliver.assert_awaited_once_with(snapshot)
    assert len(recorded) == 1
    effect_id, outcome_map = recorded[0]
    assert effect_id == 1
    assert OutboxKind.EFFECT_ROOM not in outcome_map
    assert outcome_map[OutboxKind.EFFECT_SIDEBAR][0] == DeliveryOutcome.SENT


@pytest.mark.asyncio
async def test_recovery_records_failure_and_keeps_effect_unprocessed(monkeypatch):
    effect = _effect()
    snapshot = _snapshot()
    sessions = [_DummySession(), _DummySession()]

    monkeypatch.setattr(
        webhook_recovery,
        "AsyncSessionLocal",
        lambda: sessions.pop(0),
    )
    monkeypatch.setattr(
        webhook_effect_service,
        "claim_pending_effects",
        AsyncMock(return_value=([(effect, snapshot)], False)),
    )
    monkeypatch.setattr(webhook_effect_service, "deliver_room_effect", AsyncMock())
    monkeypatch.setattr(
        webhook_effect_service,
        "deliver_sidebar_effect",
        AsyncMock(side_effect=RuntimeError("websocket down")),
    )

    recorded = []

    async def fake_record(_db, results, *, claim_token=None):
        recorded.extend(results)
        return 0

    monkeypatch.setattr(webhook_effect_service, "record_effect_recovery_results", fake_record)

    count = await webhook_recovery._recover_effects()

    assert count == 0
    assert len(recorded) == 1
    _, outcome_map = recorded[0]
    assert outcome_map[OutboxKind.EFFECT_ROOM] == (DeliveryOutcome.SENT, None)
    assert outcome_map[OutboxKind.EFFECT_SIDEBAR][0] == DeliveryOutcome.TEMPORARY_FAILURE
    assert "websocket down" in outcome_map[OutboxKind.EFFECT_SIDEBAR][1]


@pytest.mark.asyncio
async def test_record_inbound_effect_compiles_pg_upsert_or_skips():
    db = _DummySession()

    assert await webhook_effect_service.record_inbound_effect(db, None, "U1", 7) is None
    assert db.executed == []

    res = await webhook_effect_service.record_inbound_effect(db, "evt-1", "U1", 7)
    assert res == "ok"
    assert len(db.executed) == 1
    sql = str(db.executed[0].compile(compile_kwargs={"literal_binds": True}))
    assert "ON CONFLICT (dedupe_key) DO NOTHING" in sql
    assert "evt-1:inbound" in sql
