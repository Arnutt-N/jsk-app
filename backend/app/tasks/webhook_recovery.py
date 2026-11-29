"""F01: replay an acknowledged webhook event after a restart.

The receipt committed before ``200 OK`` must carry a minimal replayable payload
so a crash in the in-process background task does not lose the event until LINE
happens to redeliver it. This module reconstructs LINE event objects from the
stored payload and replays receipts that were never applied.

Payload policy: the fields the handlers read are stored (message id and text)
so inbound effects can re-run; the LINE user id and reply token are not, so a
replay cannot leak an identifier or send to a stale token. Retention is bounded
by ``WEBHOOK_EVENT_TTL``; an expired receipt is not replayed.
"""
import asyncio
import inspect
import logging
import time
from datetime import datetime, timedelta, timezone

from linebot.v3.webhooks import FollowEvent, MessageEvent, PostbackEvent, UnfollowEvent
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.webhook_effect import WebhookEffect
from app.models.webhook_event import WebhookEvent
from app.services.webhook_effect_service import recover_pending_effects

logger = logging.getLogger(__name__)

# A receipt younger than this is still owned by its in-process worker; replaying
# it would race the live task. 30s comfortably covers handler latency.
RECOVERY_GRACE_SECONDS = settings.WEBHOOK_RECOVERY_GRACE_SECONDS

# Poll interval for the recovery loop.
RECOVERY_INTERVAL_SECONDS = settings.WEBHOOK_RECOVERY_INTERVAL_SECONDS

# Cap one purge pass so a large backlog cannot hold a transaction open. The
# loop runs every RECOVERY_INTERVAL_SECONDS, so successive passes drain it.
PURGE_BATCH_SIZE = settings.WEBHOOK_PURGE_BATCH_SIZE

# Cap one receipt/effect-replay pass.
RECEIPT_RECOVERY_BATCH_SIZE = settings.WEBHOOK_RECOVERY_BATCH_SIZE
EFFECT_RECOVERY_BATCH_SIZE = settings.WEBHOOK_EFFECT_RECOVERY_LIMIT

_MAX_DRAIN_LOOPS_PER_TICK = 5

_metrics: dict[str, object] = {
    "last_run_at": None,
    "batches_run": 0,
    "events_recovered_total": 0,
    "events_unrecoverable_total": 0,
    "effects_recovered_total": 0,
    "events_expired_purged_total": 0,
    "effects_expired_purged_total": 0,
    "last_event_batch_size": 0,
    "last_effect_recovered": 0,
    "peak_pending_age_seconds": 0.0,
    "last_duration_ms": 0.0,
}


def get_recovery_metrics() -> dict[str, object]:
    """Return a snapshot copy of in-process recovery counters and timings."""
    return dict(_metrics)


async def get_recovery_health_snapshot(db: AsyncSession) -> dict[str, object]:
    """Return recovery counters plus live backlog/oldest-pending gauges from DB."""
    now = datetime.now(timezone.utc)
    retention = now - timedelta(seconds=settings.WEBHOOK_EVENT_TTL)
    pending_events_row = (
        await db.execute(
            select(
                func.count(WebhookEvent.event_id),
                func.min(WebhookEvent.received_at),
            ).where(
                WebhookEvent.inbound_applied_at.is_(None),
                WebhookEvent.inbound_error.is_(None),
                WebhookEvent.received_at > retention,
            )
        )
    ).one()
    pending_effects_row = (
        await db.execute(
            select(
                func.count(WebhookEffect.id),
                func.min(WebhookEffect.created_at),
            ).where(
                WebhookEffect.processed_at.is_(None),
                WebhookEffect.created_at > retention,
            )
        )
    ).one()

    oldest_candidates = [
        ts for ts in (pending_events_row[1], pending_effects_row[1]) if ts is not None
    ]
    oldest_age = (
        max(0.0, (now - min(oldest_candidates)).total_seconds())
        if oldest_candidates
        else 0.0
    )
    snapshot = get_recovery_metrics()
    snapshot.update(
        {
            "pending_events": int(pending_events_row[0] or 0),
            "pending_effects": int(pending_effects_row[0] or 0),
            "oldest_pending_age_seconds": round(oldest_age, 2),
        }
    )
    return snapshot

# The event classes the dispatcher routes. Anything else has no inbound effect
# and is not stored for replay.
_SUPPORTED_EVENTS = {
    "MessageEvent": MessageEvent,
    "PostbackEvent": PostbackEvent,
    "FollowEvent": FollowEvent,
    "UnfollowEvent": UnfollowEvent,
}

# Ephemeral LINE tokens authorize a single reply/quote/read action and must not
# be persisted; a replay rebuilds the event without them.
_EPHEMERAL_KEYS = ("replyToken", "quoteToken", "markAsReadToken")


def build_payload(event) -> dict | None:
    """Project a parsed LINE event onto its replayable payload.

    The payload is the SDK event's own dict with ephemeral tokens removed, so
    the recovery consumer rebuilds a real SDK object (``from_dict``) and the
    dispatcher's ``isinstance`` routing works unchanged. Sender id, content
    type, and text are kept because the handlers read them to re-run the
    inbound effect. Rows are purged after ``WEBHOOK_EVENT_TTL`` so the stored
    payload is bounded.
    """
    if type(event).__name__ not in _SUPPORTED_EVENTS:
        return None
    payload = event.to_dict()
    for key in _EPHEMERAL_KEYS:
        payload.pop(key, None)
    message = payload.get("message")
    if isinstance(message, dict):
        for key in _EPHEMERAL_KEYS:
            message.pop(key, None)
    return payload


def event_from_payload(event_type: str, payload: dict | None):
    """Rebuild a real SDK event, or None when the receipt is unreplayable."""
    cls = _SUPPORTED_EVENTS.get(event_type)
    if cls is None or not isinstance(payload, dict):
        return None
    data = dict(payload)
    # Required token fields were stripped at write time; give the model a
    # placeholder so it validates. It is not a real token, so any reply attempt
    # during replay fails harmlessly instead of reaching a LIVE user.
    data.setdefault("replyToken", "")
    message = data.get("message")
    if isinstance(message, dict):
        message = dict(message)
        message.setdefault("quoteToken", "")
        data["message"] = message
    try:
        return cls.from_dict(data)
    except Exception as exc:  # malformed/legacy payload
        logger.error("Cannot rebuild %s from stored payload: %s", event_type, exc)
        return None


async def _purge_expired(db: AsyncSession, retention: datetime) -> tuple[int, int]:
    """Drop one deterministic bounded batch of receipts and effects past TTL."""
    expired_ids = (
        select(WebhookEvent.event_id)
        .where(WebhookEvent.received_at < retention)
        .order_by(WebhookEvent.received_at.asc(), WebhookEvent.event_id.asc())
        .limit(PURGE_BATCH_SIZE)
    )
    evt_res = await db.execute(
        delete(WebhookEvent)
        .where(WebhookEvent.event_id.in_(expired_ids))
        .execution_options(synchronize_session=False)
    )
    expired_effects = (
        select(WebhookEffect.id)
        .where(WebhookEffect.created_at < retention)
        .order_by(WebhookEffect.created_at.asc(), WebhookEffect.id.asc())
        .limit(PURGE_BATCH_SIZE)
    )
    eff_res = await db.execute(
        delete(WebhookEffect)
        .where(WebhookEffect.id.in_(expired_effects))
        .execution_options(synchronize_session=False)
    )
    evt_purged = int(getattr(evt_res, "rowcount", 0) or 0)
    eff_purged = int(getattr(eff_res, "rowcount", 0) or 0)
    _metrics["events_expired_purged_total"] = int(_metrics["events_expired_purged_total"]) + evt_purged
    _metrics["effects_expired_purged_total"] = int(_metrics["effects_expired_purged_total"]) + eff_purged
    return evt_purged, eff_purged


async def _recover_effects_batch() -> tuple[int, bool]:
    """Replay one bounded batch of pending inbound effects without open DB tx."""
    completed, has_more = await recover_pending_effects(
        AsyncSessionLocal,
        limit=EFFECT_RECOVERY_BATCH_SIZE,
        grace_seconds=RECOVERY_GRACE_SECONDS,
        ttl_seconds=settings.WEBHOOK_EVENT_TTL,
        claim_seconds=settings.effective_webhook_effect_claim_seconds,
    )
    _metrics["effects_recovered_total"] = int(_metrics["effects_recovered_total"]) + completed
    _metrics["last_effect_recovered"] = completed
    return completed, has_more


async def _recover_effects() -> int:
    """Replay one bounded batch of internal fan-out intents left unprocessed."""
    completed, _ = await _recover_effects_batch()
    return completed


async def _recover_pending_batch() -> tuple[int, bool]:
    """Claim one bounded oldest-first batch of receipts and replay outside the claim TX."""
    from app.api.v1.endpoints import webhook as webhook_module

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=RECOVERY_GRACE_SECONDS)
    retention = now - timedelta(seconds=settings.WEBHOOK_EVENT_TTL)
    claim_horizon = now - timedelta(seconds=settings.WEBHOOK_EVENT_CLAIM_SECONDS)
    batch_limit = RECEIPT_RECOVERY_BATCH_SIZE

    events = []
    claimed_tokens: dict[str, datetime] = {}
    has_more = False

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(WebhookEvent)
            .where(
                WebhookEvent.inbound_applied_at.is_(None),
                WebhookEvent.inbound_error.is_(None),
                WebhookEvent.received_at < cutoff,
                WebhookEvent.received_at > retention,
                or_(
                    WebhookEvent.inbound_claimed_at.is_(None),
                    WebhookEvent.inbound_claimed_at < claim_horizon,
                ),
            )
            .order_by(WebhookEvent.received_at.asc(), WebhookEvent.event_id.asc())
            .limit(batch_limit)
            .with_for_update(skip_locked=True)
        )
        batch_rows = list(result.scalars().all())
        has_more = len(batch_rows) >= batch_limit

        unrecoverable: list[str] = []
        valid_ids: list[str] = []
        for row in batch_rows:
            age_seconds = (now - row.received_at).total_seconds()
            if age_seconds > float(_metrics["peak_pending_age_seconds"]):
                _metrics["peak_pending_age_seconds"] = round(age_seconds, 2)
            event = event_from_payload(row.event_type, row.payload)
            if event is None:
                unrecoverable.append(row.event_id)
            else:
                valid_ids.append(row.event_id)
                claimed_tokens[row.event_id] = now
                events.append(event)

        if valid_ids:
            await db.execute(
                update(WebhookEvent)
                .where(WebhookEvent.event_id.in_(valid_ids))
                .values(inbound_claimed_at=now)
                .execution_options(synchronize_session=False)
            )

        if unrecoverable:
            logger.warning("Marking %s unreplayable webhook receipt(s)", len(unrecoverable))
            _metrics["events_unrecoverable_total"] = (
                int(_metrics["events_unrecoverable_total"]) + len(unrecoverable)
            )
            await db.execute(
                update(WebhookEvent)
                .where(WebhookEvent.event_id.in_(unrecoverable))
                .values(inbound_error="unrecoverable_payload", inbound_claimed_at=None)
                .execution_options(synchronize_session=False)
            )
        await _purge_expired(db, retention)
        await db.commit()

    if not events:
        _metrics["last_event_batch_size"] = 0
        return 0, has_more and bool(unrecoverable)

    logger.info("Replaying %s pending webhook event(s) after restart", len(events))
    process_fn = webhook_module.process_webhook_events
    if "preclaimed_tokens" in inspect.signature(process_fn).parameters:
        await process_fn(events, preclaimed_tokens=claimed_tokens)
    else:
        await process_fn(events)
    _metrics["events_recovered_total"] = int(_metrics["events_recovered_total"]) + len(events)
    _metrics["last_event_batch_size"] = len(events)
    return len(events), has_more


async def _recover_pending() -> int:
    """Replay one bounded batch of pending receipts."""
    recovered, _ = await _recover_pending_batch()
    return recovered


async def _run_once_with_backpressure() -> tuple[int, bool]:
    start = time.monotonic()
    recovered = await _recover_pending()
    effect_result = await _recover_effects()
    _metrics["batches_run"] = int(_metrics["batches_run"]) + 1
    _metrics["last_run_at"] = datetime.now(timezone.utc).isoformat()
    _metrics["last_duration_ms"] = round((time.monotonic() - start) * 1000, 2)
    eff_count = int(effect_result or 0)
    more = (
        recovered >= RECEIPT_RECOVERY_BATCH_SIZE
        or eff_count >= EFFECT_RECOVERY_BATCH_SIZE
    )
    return recovered, more


async def _run_once() -> int:
    recovered, _ = await _run_once_with_backpressure()
    return recovered


async def run_recovery_loop():
    """Poll for pending receipts and effects, draining bounded backlog immediately."""
    logger.info("Webhook recovery task started")
    while True:
        should_continue = False
        try:
            for _ in range(_MAX_DRAIN_LOOPS_PER_TICK):
                _, should_continue = await _run_once_with_backpressure()
                if not should_continue:
                    break
                await asyncio.sleep(0)
        except Exception as exc:  # noqa: BLE001 -- never die on a bad batch
            logger.error("Webhook recovery error: %s", exc)
        if not should_continue:
            await asyncio.sleep(RECOVERY_INTERVAL_SECONDS)


_scheduler_task: "asyncio.Task | None" = None


async def start_webhook_recovery():
    """Start the recovery background task."""
    global _scheduler_task
    _scheduler_task = asyncio.create_task(run_recovery_loop())
    logger.info("Webhook recovery background task started")
    return _scheduler_task


async def stop_webhook_recovery():
    """Cancel and await the recovery background task."""
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        _scheduler_task.cancel()
        try:
            await _scheduler_task
        except asyncio.CancelledError:
            pass
        logger.info("Webhook recovery background task stopped")
    _scheduler_task = None