"""F08: the crash window between the webhook commit and the outbox drain.

Covers the two guarantees the crash fix adds:

* a queued LINE reply pre-records UNKNOWN before the drain, so a worker that
  dies before the outcome leaves an honest status instead of "no reply";
* a durable internal-effect intent committed with the message is replayed once
  by the recovery loop after the worker dies.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.v1.endpoints import webhook as webhook_module
from app.core.config import settings
from app.models.message import Message, MessageDirection, SenderRole
from app.models.webhook_effect import WebhookEffect
from app.models.webhook_event import ReplyDeliveryStatus, WebhookEvent
from app.services.outbox import effect_room, effect_sidebar, ephemeral, new_outbox, reply
from app.tasks import webhook_recovery


def _fresh_engine():
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


@pytest.mark.asyncio
async def test_finalize_pre_records_reply_uncertainty():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    event_id = f"evt-reply-{uuid.uuid4().hex[:10]}"
    try:
        async with Session() as db:
            db.add(WebhookEvent(event_id=event_id, event_type="MessageEvent"))
            await db.commit()
            token = await webhook_module._claim_event(db, event_id)
            assert token is not None

            won = await webhook_module._finalize_event(
                db, event_id, token, reply_pending=True
            )
            await db.commit()
            assert won is True

        async with Session() as db:
            row = await db.get(WebhookEvent, event_id)
            assert row.inbound_applied_at is not None
            assert row.reply_status is ReplyDeliveryStatus.UNKNOWN
    finally:
        async with Session() as db:
            await db.execute(delete(WebhookEvent).where(WebhookEvent.event_id == event_id))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_without_a_reply_keeps_the_default_status():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    event_id = f"evt-noreply-{uuid.uuid4().hex[:10]}"
    try:
        async with Session() as db:
            db.add(WebhookEvent(event_id=event_id, event_type="UnfollowEvent"))
            await db.commit()
            token = await webhook_module._claim_event(db, event_id)
            assert token is not None
            assert await webhook_module._finalize_event(db, event_id, token)
            await db.commit()

        async with Session() as db:
            row = await db.get(WebhookEvent, event_id)
            assert row.reply_status is ReplyDeliveryStatus.NONE
    finally:
        async with Session() as db:
            await db.execute(delete(WebhookEvent).where(WebhookEvent.event_id == event_id))
            await db.commit()
        await engine.dispose()


def test_box_has_reply_distinguishes_internal_only_boxes():
    assert webhook_module._box_has_reply([]) is False
    assert webhook_module._box_has_reply(None) is False
    assert webhook_module._box_has_reply([ephemeral(AsyncMock())]) is False
    assert webhook_module._box_has_reply([effect_room(AsyncMock()), effect_sidebar(AsyncMock())]) is False
    assert webhook_module._box_has_reply([reply(AsyncMock())]) is True
    with pytest.raises(TypeError):
        new_outbox().append(AsyncMock())


@pytest.mark.asyncio
async def test_effect_recovery_delivers_each_internal_effect_once(monkeypatch):
    """A crash after the commit leaves the intent; recovery delivers it once."""
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    marker = uuid.uuid4().hex[:10]
    try:
        async with Session() as db:
            message = Message(
                direction=MessageDirection.INCOMING,
                message_type="text",
                content="สวัสดี",
                sender_role=SenderRole.USER,
            )
            db.add(message)
            await db.flush()
            effect = WebhookEffect(
                dedupe_key=f"{marker}:inbound",
                line_user_id="Ucrash00000000000000001",
                message_id=message.id,
                created_at=datetime.now(timezone.utc) - timedelta(seconds=60),
            )
            db.add(effect)
            await db.commit()
            effect_id = effect.id
            message_id = message.id

        ws = SimpleNamespace(
            get_room_id=lambda uid: f"room:{uid}",
            broadcast_to_room=AsyncMock(),
        )
        notify = AsyncMock()
        monkeypatch.setattr("app.services.webhook_effect_service.line_id_hash", lambda uid: f"hash:{uid}")
        monkeypatch.setattr("app.tasks.webhook_recovery.AsyncSessionLocal", lambda: Session())
        monkeypatch.setattr(
            "app.services.message_intake._deps.get_ws_manager", lambda: ws
        )
        monkeypatch.setattr(
            "app.services.message_intake.broadcast.notify_sidebar_from_snapshot",
            notify,
        )

        assert await webhook_recovery._recover_effects() == 1
        ws.broadcast_to_room.assert_awaited_once()
        notify.assert_awaited_once()
        assert notify.await_args.args[0].line_user_id == "Ucrash00000000000000001"

        # A second pass must not deliver a processed effect again.
        assert await webhook_recovery._recover_effects() == 0
        ws.broadcast_to_room.assert_awaited_once()

        async with Session() as db:
            row = await db.get(WebhookEffect, effect_id)
            assert row.processed_at is not None
            assert row.room_delivered_at is not None
            assert row.sidebar_delivered_at is not None
            assert row.attempts == 1
    finally:
        async with Session() as db:
            await db.execute(delete(WebhookEffect).where(WebhookEffect.id == effect_id))
            await db.execute(delete(Message).where(Message.id == message_id))
            await db.commit()
        await engine.dispose()
