"""F08: internal fan-out intents survive a crash between commit and drain."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.message_intake.message_handler import _record_inbound_effect
from app.tasks import webhook_recovery


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        return _Result(self.rows)

    async def commit(self):
        self.committed = True


def _effect(**overrides):
    values = dict(
        id=1,
        message_id=10,
        line_user_id="U1",
        processed_at=None,
        attempts=0,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=60),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_recovery_replays_and_marks_an_unprocessed_effect(monkeypatch):
    effect = _effect()
    db = _Session([effect])
    monkeypatch.setattr("app.tasks.webhook_recovery.AsyncSessionLocal", lambda: db)
    delivered = []

    async def fake_deliver(_db, item):
        delivered.append(item.id)

    monkeypatch.setattr(webhook_recovery, "_deliver_effect", fake_deliver)

    count = await webhook_recovery._recover_effects()

    assert count == 1
    assert delivered == [1]
    assert effect.processed_at is not None
    assert effect.attempts == 1
    assert db.committed is True


@pytest.mark.asyncio
async def test_recovery_keeps_a_failed_effect_for_the_next_pass(monkeypatch):
    effect = _effect()
    db = _Session([effect])
    monkeypatch.setattr("app.tasks.webhook_recovery.AsyncSessionLocal", lambda: db)

    async def failing_deliver(_db, _item):
        raise RuntimeError("websocket down")

    monkeypatch.setattr(webhook_recovery, "_deliver_effect", failing_deliver)

    count = await webhook_recovery._recover_effects()

    assert count == 0
    assert effect.processed_at is None
    assert effect.attempts == 1
    assert db.committed is True


def test_record_inbound_effect_uses_one_dedupe_key_per_event():
    db = SimpleNamespace(add=MagicMock())

    _record_inbound_effect(db, SimpleNamespace(webhook_event_id="evt-1"), "U1", 7)

    row = db.add.call_args.args[0]
    assert row.dedupe_key == "evt-1:inbound"
    assert row.line_user_id == "U1"
    assert row.message_id == 7


def test_record_inbound_effect_skips_without_an_event_id():
    db = SimpleNamespace(add=MagicMock())

    _record_inbound_effect(db, SimpleNamespace(webhook_event_id=None), "U1", 7)

    db.add.assert_not_called()
