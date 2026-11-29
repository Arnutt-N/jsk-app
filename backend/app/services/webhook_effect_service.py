"""Durable inbound live-chat fan-out effects and multi-worker recovery helpers."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.message import Message
from app.models.user import User
from app.models.webhook_effect import WebhookEffect
from app.schemas.ws_events import WSEventType
from app.services.delivery_outcome import DeliveryOutcome
from app.services.outbox import OutboxKind
from app.services.user_identity_service import line_id_hash

logger = logging.getLogger(__name__)

MAX_EFFECT_ERROR_LEN = 255
_DEFAULT_BACKOFF_STEPS = (10, 20, 40, 60)


@dataclass(frozen=True)
class InboundEffectSnapshot:
    """Plain-value message and sender snapshot safe to use after DB commit/close."""

    dedupe_key: str
    event_id: str | None
    line_user_id: str
    message_id: int
    message_type: str
    content: str | None
    payload: dict[str, Any] | None
    direction: str
    sender_role: str | None
    created_at_iso: str
    user_id: int | None
    display_name: str | None
    picture_url: str | None
    chat_mode: str | None
    room_delivered: bool = False
    sidebar_delivered: bool = False


def _enum_str(value: Any, default: str | None = None) -> str | None:
    if value is None:
        return default
    return value.value if hasattr(value, "value") else str(value)


def snapshot_from_saved_message(
    *,
    event_id: str | None,
    line_user_id: str,
    user: Any,
    saved_message: Any,
    dedupe_key: str | None = None,
    room_delivered: bool = False,
    sidebar_delivered: bool = False,
) -> InboundEffectSnapshot:
    """Extract an ORM-free snapshot from committed or about-to-commit models."""
    created_at = getattr(saved_message, "created_at", None)
    if created_at is not None and hasattr(created_at, "isoformat"):
        created_at_iso = created_at.isoformat()
    else:
        created_at_iso = datetime.now(timezone.utc).isoformat()

    resolved_dedupe_key = dedupe_key or (f"{event_id}:inbound" if event_id else "")
    direction = _enum_str(getattr(saved_message, "direction", None), "INCOMING") or "INCOMING"
    sender_role = _enum_str(getattr(saved_message, "sender_role", None), "USER")
    chat_mode = _enum_str(getattr(user, "chat_mode", None), None)

    return InboundEffectSnapshot(
        dedupe_key=resolved_dedupe_key,
        event_id=event_id,
        line_user_id=line_user_id,
        message_id=int(saved_message.id),
        message_type=str(getattr(saved_message, "message_type", None) or "text"),
        content=getattr(saved_message, "content", None),
        payload=getattr(saved_message, "payload", None),
        direction=direction,
        sender_role=sender_role,
        created_at_iso=created_at_iso,
        user_id=getattr(user, "id", None),
        display_name=getattr(user, "display_name", None),
        picture_url=getattr(user, "picture_url", None),
        chat_mode=chat_mode,
        room_delivered=room_delivered,
        sidebar_delivered=sidebar_delivered,
    )


def build_new_message_ws_payload(
    snapshot: InboundEffectSnapshot,
    *,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build WebSocket ``new_message`` payload from an ORM-free snapshot."""
    msg_payload: dict[str, Any] = {
        "id": snapshot.message_id,
        "line_user_id": snapshot.line_user_id,
        "direction": snapshot.direction,
        "content": snapshot.content,
        "message_type": snapshot.message_type,
        "sender_role": snapshot.sender_role or "USER",
        "created_at": snapshot.created_at_iso,
    }
    if snapshot.payload is not None:
        msg_payload["payload"] = snapshot.payload
    return {
        "type": WSEventType.NEW_MESSAGE.value,
        "payload": msg_payload,
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
    }


def _backoff_seconds_expr(attempts_expr):
    return case(
        (attempts_expr <= 1, _DEFAULT_BACKOFF_STEPS[0]),
        (attempts_expr == 2, _DEFAULT_BACKOFF_STEPS[1]),
        (attempts_expr == 3, _DEFAULT_BACKOFF_STEPS[2]),
        else_=_DEFAULT_BACKOFF_STEPS[3],
    )


async def record_inbound_effect(
    db: AsyncSession,
    event_id: str | None,
    line_user_id: str,
    message_id: int | None,
    *,
    claim_token: datetime | None = None,
) -> datetime | None:
    """Persist durable inbound effect intent idempotently for this webhook event."""
    if not event_id or message_id is None:
        return None
    token = claim_token or datetime.now(timezone.utc)
    dedupe_key = f"{event_id}:inbound"
    stmt = (
        pg_insert(WebhookEffect)
        .values(
            dedupe_key=dedupe_key,
            line_user_id=line_user_id,
            message_id=message_id,
            claimed_at=token,
        )
        .on_conflict_do_nothing(index_elements=[WebhookEffect.dedupe_key])
        .returning(WebhookEffect.claimed_at)
    )
    result = await db.execute(stmt)
    claimed = result.scalar_one_or_none()
    if hasattr(claimed, "__await__"):
        claimed = await claimed
    return claimed


async def acquire_live_effect_claim(
    db: AsyncSession,
    dedupe_key: str,
    *,
    claim_token: datetime | None = None,
) -> datetime | None:
    """Atomically claim a pending effect row before post-commit fan-out."""
    token = claim_token or datetime.now(timezone.utc)
    claim_seconds = settings.effective_webhook_effect_claim_seconds
    claim_horizon = func.now() - func.make_interval(0, 0, 0, 0, 0, 0, claim_seconds)
    result = await db.execute(
        update(WebhookEffect)
        .where(
            WebhookEffect.dedupe_key == dedupe_key,
            WebhookEffect.processed_at.is_(None),
            or_(
                WebhookEffect.claimed_at.is_(None),
                WebhookEffect.claimed_at < claim_horizon,
            ),
        )
        .values(claimed_at=token)
        .returning(WebhookEffect.claimed_at)
    )
    claimed = result.scalar_one_or_none()
    if hasattr(claimed, "__await__"):
        claimed = await claimed
    return claimed


async def deliver_room_effect(
    snapshot: InboundEffectSnapshot,
    *,
    ws_manager: Any | None = None,
) -> None:
    """Deliver inbound room WS broadcast using zero DB state."""
    from app.services.message_intake._deps import get_ws_manager

    ws = ws_manager or get_ws_manager()
    room_id = ws.get_room_id(snapshot.line_user_id)
    await ws.broadcast_to_room(room_id, build_new_message_ws_payload(snapshot))


async def deliver_sidebar_effect(snapshot: InboundEffectSnapshot) -> None:
    """Deliver inbound sidebar update across workers using zero open DB tx."""
    from app.services.message_intake.broadcast import notify_sidebar_from_snapshot

    await notify_sidebar_from_snapshot(snapshot)


def _format_effect_error(err: str | None) -> str | None:
    if not err:
        return None
    return str(err)[:MAX_EFFECT_ERROR_LEN]


def _target_update_values(
    *,
    room_result: tuple[DeliveryOutcome, str | None] | None,
    sidebar_result: tuple[DeliveryOutcome, str | None] | None,
) -> dict[str, Any]:
    now_expr = func.now()
    values: dict[str, Any] = {
        "attempts": WebhookEffect.attempts + 1,
        "claimed_at": None,
    }

    room_delivered_expr = WebhookEffect.room_delivered_at
    sidebar_delivered_expr = WebhookEffect.sidebar_delivered_at
    room_attempts_expr = WebhookEffect.room_attempts
    sidebar_attempts_expr = WebhookEffect.sidebar_attempts

    if room_result is not None:
        outcome, error = room_result
        room_attempts_expr = WebhookEffect.room_attempts + 1
        values["room_attempts"] = room_attempts_expr
        if outcome == DeliveryOutcome.SENT:
            room_delivered_expr = func.coalesce(WebhookEffect.room_delivered_at, now_expr)
            values["room_delivered_at"] = room_delivered_expr
            values["room_last_error"] = None
        else:
            values["room_last_error"] = _format_effect_error(error or outcome.value)

    if sidebar_result is not None:
        outcome, error = sidebar_result
        sidebar_attempts_expr = WebhookEffect.sidebar_attempts + 1
        values["sidebar_attempts"] = sidebar_attempts_expr
        if outcome == DeliveryOutcome.SENT:
            sidebar_delivered_expr = func.coalesce(
                WebhookEffect.sidebar_delivered_at, now_expr
            )
            values["sidebar_delivered_at"] = sidebar_delivered_expr
            values["sidebar_last_error"] = None
        else:
            values["sidebar_last_error"] = _format_effect_error(error or outcome.value)

    both_delivered = and_(
        room_delivered_expr.is_not(None),
        sidebar_delivered_expr.is_not(None),
    )
    values["processed_at"] = case(
        (both_delivered, func.coalesce(WebhookEffect.processed_at, now_expr)),
        else_=None,
    )

    max_attempts = func.greatest(room_attempts_expr, sidebar_attempts_expr)
    retry_at = now_expr + func.make_interval(
        0, 0, 0, 0, 0, 0, _backoff_seconds_expr(max_attempts)
    )
    values["next_attempt_at"] = case(
        (both_delivered, None),
        else_=retry_at,
    )
    return values


async def record_live_effect_outcomes(
    db: AsyncSession,
    effect_outcomes: dict[tuple[str, OutboxKind], tuple[DeliveryOutcome, str | None]],
    *,
    claim_tokens: dict[str, datetime] | None = None,
) -> int:
    """Persist per-target delivery outcomes for live webhook fan-out."""
    by_key: dict[str, dict[OutboxKind, tuple[DeliveryOutcome, str | None]]] = {}
    for (dedupe_key, kind), result in effect_outcomes.items():
        if not dedupe_key:
            continue
        by_key.setdefault(dedupe_key, {})[kind] = result

    updated = 0
    for dedupe_key, target_map in by_key.items():
        values = _target_update_values(
            room_result=target_map.get(OutboxKind.EFFECT_ROOM),
            sidebar_result=target_map.get(OutboxKind.EFFECT_SIDEBAR),
        )
        filters = [WebhookEffect.dedupe_key == dedupe_key]
        token = claim_tokens.get(dedupe_key) if claim_tokens else None
        if token is not None:
            filters.append(WebhookEffect.claimed_at == token)
        res = await db.execute(
            update(WebhookEffect)
            .where(*filters)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        updated += getattr(res, "rowcount", 0) or 0
    return updated


async def claim_pending_effects(
    db: AsyncSession,
    *,
    limit: int | None = None,
    grace_seconds: int | None = None,
    ttl_seconds: int | None = None,
    claim_seconds: int | None = None,
    claim_token: datetime | None = None,
) -> tuple[list[tuple[WebhookEffect, InboundEffectSnapshot]], bool]:
    """Claim one bounded oldest-first batch of due effects and preload context."""
    batch_limit = limit or settings.WEBHOOK_EFFECT_RECOVERY_LIMIT
    grace = grace_seconds if grace_seconds is not None else settings.WEBHOOK_RECOVERY_GRACE_SECONDS
    ttl = ttl_seconds if ttl_seconds is not None else settings.WEBHOOK_EVENT_TTL
    claim_ttl = (
        claim_seconds
        if claim_seconds is not None
        else settings.effective_webhook_effect_claim_seconds
    )
    now = datetime.now(timezone.utc)
    token = claim_token or now
    retention = now - timedelta(seconds=ttl)
    grace_cutoff = now - timedelta(seconds=grace)
    claim_horizon = now - timedelta(seconds=claim_ttl)

    stmt = (
        select(WebhookEffect)
        .where(
            WebhookEffect.processed_at.is_(None),
            WebhookEffect.created_at > retention,
            WebhookEffect.created_at < grace_cutoff,
            or_(
                WebhookEffect.next_attempt_at.is_(None),
                WebhookEffect.next_attempt_at <= now,
            ),
            or_(
                WebhookEffect.claimed_at.is_(None),
                WebhookEffect.claimed_at < claim_horizon,
            ),
        )
        .order_by(WebhookEffect.created_at.asc(), WebhookEffect.id.asc())
        .limit(batch_limit)
        .with_for_update(skip_locked=True)
    )
    effects = list((await db.execute(stmt)).scalars().all())
    has_more = len(effects) >= batch_limit
    if not effects:
        return [], False

    effect_ids = [effect.id for effect in effects]
    await db.execute(
        update(WebhookEffect)
        .where(WebhookEffect.id.in_(effect_ids))
        .values(claimed_at=token)
        .execution_options(synchronize_session=False)
    )
    for effect in effects:
        effect.claimed_at = token

    message_ids = list({effect.message_id for effect in effects})
    msg_rows = (
        await db.execute(select(Message).where(Message.id.in_(message_ids)))
    ).scalars().all()
    messages_by_id = {int(msg.id): msg for msg in msg_rows}

    user_ids = {int(msg.user_id) for msg in msg_rows if msg.user_id is not None}
    users_by_id: dict[int, User] = {}
    if user_ids:
        user_rows = (
            await db.execute(select(User).where(User.id.in_(list(user_ids))))
        ).scalars().all()
        users_by_id = {int(u.id): u for u in user_rows}

    missing_hashes: dict[str, str] = {}
    for effect in effects:
        msg = messages_by_id.get(int(effect.message_id))
        if msg is not None and msg.user_id is None and effect.line_user_id:
            missing_hashes[effect.line_user_id] = line_id_hash(effect.line_user_id)

    users_by_line_id: dict[str, User] = {}
    if missing_hashes:
        fallback_rows = (
            await db.execute(
                select(User).where(User.line_user_id_hash.in_(list(missing_hashes.values())))
            )
        ).scalars().all()
        by_hash = {u.line_user_id_hash: u for u in fallback_rows}
        for raw_line_id, hashed in missing_hashes.items():
            if hashed in by_hash:
                users_by_line_id[raw_line_id] = by_hash[hashed]

    batch: list[tuple[WebhookEffect, InboundEffectSnapshot]] = []
    for effect in effects:
        message = messages_by_id.get(int(effect.message_id))
        if message is None:
            # Missing parent message is terminal: mark processed on next pass via None check
            logger.warning("Skipping orphaned webhook effect %s (message %s gone)", effect.id, effect.message_id)
            continue
        user = (
            users_by_id.get(int(message.user_id))
            if message.user_id is not None
            else users_by_line_id.get(effect.line_user_id)
        )
        snapshot = snapshot_from_saved_message(
            event_id=None,
            line_user_id=effect.line_user_id,
            user=user,
            saved_message=message,
            dedupe_key=effect.dedupe_key,
            room_delivered=effect.room_delivered_at is not None,
            sidebar_delivered=effect.sidebar_delivered_at is not None,
        )
        batch.append((effect, snapshot))

    return batch, has_more


async def record_effect_recovery_results(
    db: AsyncSession,
    outcomes: list[tuple[int, dict[OutboxKind, tuple[DeliveryOutcome, str | None]]]],
    *,
    claim_token: datetime | None = None,
) -> int:
    """Persist per-target recovery outcomes and count newly completed effects."""
    if not outcomes:
        return 0
    completed = 0
    for effect_id, target_map in outcomes:
        values = _target_update_values(
            room_result=target_map.get(OutboxKind.EFFECT_ROOM),
            sidebar_result=target_map.get(OutboxKind.EFFECT_SIDEBAR),
        )
        filters = [WebhookEffect.id == effect_id]
        if claim_token is not None:
            filters.append(WebhookEffect.claimed_at == claim_token)
        res = await db.execute(
            update(WebhookEffect)
            .where(*filters)
            .values(**values)
            .returning(WebhookEffect.processed_at)
            .execution_options(synchronize_session=False)
        )
        processed_at = res.scalar_one_or_none()
        if hasattr(processed_at, "__await__"):
            processed_at = await processed_at
        if processed_at is not None:
            completed += 1
    return completed


async def recover_pending_effects(
    session_factory: Any,
    *,
    limit: int | None = None,
    grace_seconds: int | None = None,
    ttl_seconds: int | None = None,
    claim_seconds: int | None = None,
) -> tuple[int, bool]:
    """Claim, fan out without holding a DB tx, and finalize one effect batch."""
    claim_token = datetime.now(timezone.utc)
    async with session_factory() as claim_db:
        batch, has_more = await claim_pending_effects(
            claim_db,
            limit=limit,
            grace_seconds=grace_seconds,
            ttl_seconds=ttl_seconds,
            claim_seconds=claim_seconds,
            claim_token=claim_token,
        )
        await claim_db.commit()

    if not batch:
        return 0, False

    results: list[tuple[int, dict[OutboxKind, tuple[DeliveryOutcome, str | None]]]] = []
    for effect, snapshot in batch:
        target_map: dict[OutboxKind, tuple[DeliveryOutcome, str | None]] = {}
        if not snapshot.room_delivered:
            try:
                await deliver_room_effect(snapshot)
                target_map[OutboxKind.EFFECT_ROOM] = (DeliveryOutcome.SENT, None)
            except Exception as exc:
                logger.warning(
                    "Webhook effect %s room recovery failed: %s",
                    effect.id,
                    exc,
                )
                target_map[OutboxKind.EFFECT_ROOM] = (DeliveryOutcome.TEMPORARY_FAILURE, str(exc))

        if not snapshot.sidebar_delivered:
            try:
                await deliver_sidebar_effect(snapshot)
                target_map[OutboxKind.EFFECT_SIDEBAR] = (DeliveryOutcome.SENT, None)
            except Exception as exc:
                logger.warning(
                    "Webhook effect %s sidebar recovery failed: %s",
                    effect.id,
                    exc,
                )
                target_map[OutboxKind.EFFECT_SIDEBAR] = (DeliveryOutcome.TEMPORARY_FAILURE, str(exc))

        if target_map:
            results.append((int(effect.id), target_map))

    if not results:
        return 0, has_more

    async with session_factory() as record_db:
        completed = await record_effect_recovery_results(
            record_db,
            results,
            claim_token=claim_token,
        )
        await record_db.commit()

    return completed, has_more
