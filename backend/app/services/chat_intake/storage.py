"""PostgreSQL-backed draft transitions. Caller owns commit and rollback."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TypeAlias

from sqlalchemy import case, cast, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat_intake_draft import ChatIntakeDraft, ChatIntakeProcessedEvent
from app.models.user import User
from app.services.chat_intake.transitions import (
    ACTIVE_STATES,
    BOOKING_MARKER,
    CONFIRM_CANCEL,
    PAUSABLE_STATES,
    DraftSnapshot,
    DraftState,
    TransitionAction,
    expire_if_idle,
    transition,
)
from app.services.chat_intake.transitions import create_draft as new_draft

_ACTIVE_STATES = tuple(state.value for state in ACTIVE_STATES)
# pending_field left on an expired row that never asked for photos: a report not started, or a booking.
_NO_PHOTOS = "never_started"


def _expire_if_idle(row: ChatIntakeDraft, *, now: datetime) -> DraftSnapshot:
    expired = expire_if_idle(_snapshot(row), now=now)
    if expired.version == row.version:
        return expired
    without_photos = row.state == DraftState.NOTICE.value or list(BOOKING_MARKER) in row.answers
    row.pending_field = _NO_PHOTOS if without_photos else None
    row.state = expired.state.value
    row.version = expired.version
    row.answers = []
    row.updated_at = now
    return expired


def _active_query(owner_id: int, channel: str):
    return (
        select(ChatIntakeDraft)
        .where(
            ChatIntakeDraft.owner_id == owner_id,
            ChatIntakeDraft.channel == channel,
            ChatIntakeDraft.state.in_(_ACTIVE_STATES),
        )
        .execution_options(populate_existing=True)
    )


async def _claim_event(db: AsyncSession, event_id: str, row_id: int) -> bool:
    """Record the event as applied. False means it was already applied."""
    result = await db.execute(
        insert(ChatIntakeProcessedEvent)
        .values(event_id=event_id, draft_id=row_id)
        .on_conflict_do_nothing(index_elements=[ChatIntakeProcessedEvent.event_id])
        .returning(ChatIntakeProcessedEvent.event_id)
    )
    return result.scalar_one_or_none() is not None


async def load_draft(
    db: AsyncSession, *, owner_id: int, channel: str, now: datetime
) -> DraftSnapshot | None:
    query = _active_query(owner_id, channel)
    row = (await db.execute(query)).scalar_one_or_none()
    if row is not None and expire_if_idle(_snapshot(row), now=now).state is DraftState.EXPIRED:
        # Re-read under lock before writing: a concurrent transition may have
        # refreshed or closed this draft. Live drafts are read without a lock.
        row = (await db.execute(query.with_for_update())).scalar_one_or_none()
    if row is None:
        return None
    snapshot = _expire_if_idle(row, now=now)
    if snapshot.state is DraftState.EXPIRED:
        await db.flush()
        return None
    return snapshot


async def pause_open_draft(db: AsyncSession, *, owner_id: int, channel: str, now: datetime) -> None:
    """Pause an open draft. Safe to repeat, so it needs no event ID.

    Runs on every citizen message during staff chat: each one keeps a live draft
    from expiring and drops a cancel question asked before the takeover.
    """
    await db.execute(
        update(ChatIntakeDraft)
        .where(
            ChatIntakeDraft.owner_id == owner_id,
            ChatIntakeDraft.channel == channel,
            ChatIntakeDraft.state.in_([state.value for state in (*PAUSABLE_STATES, DraftState.PAUSED)]),
            ChatIntakeDraft.idle_expires_at > now,
        )
        .values(
            state=DraftState.PAUSED.value,
            # Only the change into paused is a new version.
            version=ChatIntakeDraft.version
            + case((ChatIntakeDraft.state == DraftState.PAUSED.value, 0), else_=1),
            idle_expires_at=literal(now)
            + func.make_interval(0, 0, 0, 0, 0, 0, ChatIntakeDraft.idle_timeout_seconds),
            pending_field=func.nullif(ChatIntakeDraft.pending_field, CONFIRM_CANCEL),
            updated_at=now,
        )
    )


async def note_answer(db: AsyncSession, draft: DraftSnapshot, field: str, value: str) -> DraftSnapshot:
    """Keep a changed fact about the screen being drawn, as a new version so earlier buttons expire.

    Returns the draft to bind the new screen's buttons to.
    """
    query = _active_query(int(draft.owner_key), draft.channel).with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None or (row.draft_id, row.version) != (draft.draft_id, draft.version):
        return draft
    row.answers = [*(pair for pair in row.answers if pair[0] != field), [field, value]]
    row.version += 1
    await db.flush()
    return _snapshot(row)


MAX_PHOTOS = 3


async def append_photo(
    db: AsyncSession, *, owner_id: int, channel: str, media_id: str, now: datetime, limit: int = MAX_PHOTOS
) -> tuple[DraftSnapshot | None, str]:
    """Attach one photo under the row lock, so a burst of uploads loses none.

    Returns (draft, "added" | "duplicate" | "full"), or (None, "") when no draft takes photos.
    """
    row = (await db.execute(_active_query(owner_id, channel).with_for_update())).scalar_one_or_none()
    if row is None:
        return None, ""
    snapshot = _expire_if_idle(row, now=now)
    if snapshot.state not in PAUSABLE_STATES:
        await db.flush()
        return None, ""
    ids = photo_ids(dict(snapshot.answers))
    if media_id in ids:
        return snapshot, "duplicate"
    if len(ids) >= limit:
        return snapshot, "full"
    # Not merge_answer: a new upload must leave an unanswered offer in place.
    kept = [[field, value] for field, value in snapshot.answers if field != "media_ids"]
    row.answers = [*kept, ["media_ids", ",".join([*ids, media_id])]]
    # A changed photo list makes earlier buttons stale.
    row.version += 1
    row.idle_expires_at = now + timedelta(seconds=row.idle_timeout_seconds)
    row.updated_at = now
    await db.flush()
    return _snapshot(row), "added"


async def recently_submitted_draft_id(
    db: AsyncSession, *, owner_id: int, channel: str, now: datetime
) -> str | None:
    """The newest draft, only if it was submitted within its own idle window."""
    row = await _newest_row(db, owner_id, channel)
    if row is None or row.state != DraftState.SUBMITTED.value:
        return None
    age = now - row.updated_at
    return row.draft_id if age <= timedelta(seconds=row.idle_timeout_seconds) else None


async def recently_expired(db: AsyncSession, *, owner_id: int, channel: str, now: datetime) -> bool:
    """Whether the newest draft took photos and lapsed within one more idle window."""
    row = await _newest_row(db, owner_id, channel)
    if row is None or row.state != DraftState.EXPIRED.value or row.pending_field == _NO_PHOTOS:
        return False
    return now - row.idle_expires_at <= timedelta(seconds=row.idle_timeout_seconds)


async def claim_notice(db: AsyncSession, *, owner_id: int, channel: str, notice: str) -> bool:
    """True only the first time this notice is claimed for the newest draft."""
    row = await _newest_row(db, owner_id, channel)
    return row is not None and await _claim_event(db, f"{notice}:{row.id}", row.id)


async def _newest_row(db: AsyncSession, owner_id: int, channel: str) -> ChatIntakeDraft | None:
    query = (
        select(ChatIntakeDraft)
        .where(ChatIntakeDraft.owner_id == owner_id, ChatIntakeDraft.channel == channel)
        .order_by(ChatIntakeDraft.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(query)).scalar_one_or_none()


def photo_ids(answers: Mapping[str, str], field: str = "media_ids") -> list[str]:
    return [value for value in answers.get(field, "").split(",") if value]


async def expire_idle_drafts(db: AsyncSession, *, now: datetime) -> int:
    """Expire abandoned drafts and drop their answers, whoever owns them.

    A transition holding the row lock makes this wait and re-check the deadline.
    """
    without_photos = or_(
        ChatIntakeDraft.state == DraftState.NOTICE.value,
        cast(ChatIntakeDraft.answers, JSONB).contains([list(BOOKING_MARKER)]),
    )
    result = await db.execute(
        update(ChatIntakeDraft)
        .where(ChatIntakeDraft.state.in_(_ACTIVE_STATES), ChatIntakeDraft.idle_expires_at <= now)
        .values(
            state=DraftState.EXPIRED.value,
            version=ChatIntakeDraft.version + 1,
            answers=[],
            pending_field=case((without_photos, _NO_PHOTOS), else_=None),
            updated_at=now,
        )
    )
    return result.rowcount


def _snapshot(row: ChatIntakeDraft) -> DraftSnapshot:
    return DraftSnapshot(
        owner_key=str(row.owner_id),
        channel=row.channel,
        draft_id=row.draft_id,
        state=DraftState(row.state),
        version=row.version,
        idle_expires_at=row.idle_expires_at,
        idle_timeout=timedelta(seconds=row.idle_timeout_seconds),
        answers=tuple((str(field), str(value)) for field, value in row.answers),
        pending_field=row.pending_field,
    )


async def create_draft(
    db: AsyncSession,
    *,
    owner_id: int,
    channel: str,
    draft_id: str,
    now: datetime,
    idle_timeout: timedelta,
    event_id: str | None = None,
    state: DraftState = DraftState.NOTICE,
    answers: tuple[tuple[str, str], ...] = (),
) -> DraftSnapshot | None:
    """A new draft at the notice step, unless its flow starts further on."""
    if owner_id <= 0:
        raise ValueError("owner_id must identify an existing verified owner")
    if not channel.strip() or not draft_id.strip():
        raise ValueError("channel and draft ID must not be blank")
    if event_id is not None and not event_id.strip():
        raise ValueError("event ID must not be blank")
    if not isinstance(idle_timeout, timedelta) or idle_timeout <= timedelta(0):
        raise ValueError("idle timeout must be a positive duration")
    idle_timeout_seconds = idle_timeout.total_seconds()
    if not idle_timeout_seconds.is_integer():
        raise ValueError("idle timeout must be a whole number of seconds")
    owner = await db.get(User, owner_id)
    if owner is None or owner.line_user_id_hash is None:
        raise ValueError("owner_id must identify an existing verified LINE owner")
    snapshot = new_draft(
        owner_key=str(owner_id),
        channel=channel,
        draft_id=draft_id,
        now=now,
        idle_timeout=idle_timeout,
    )
    snapshot = replace(snapshot, state=state, answers=answers)
    active_query = _active_query(owner_id, channel).with_for_update()
    active_row = (await db.execute(active_query)).scalar_one_or_none()
    if active_row is not None:
        if _expire_if_idle(active_row, now=now).state is not DraftState.EXPIRED:
            return None
        await db.flush()

    async with db.begin_nested() as savepoint:
        result = await db.execute(
            insert(ChatIntakeDraft)
            .values(
                owner_id=owner_id,
                channel=channel,
                draft_id=draft_id,
                state=snapshot.state.value,
                version=snapshot.version,
                idle_expires_at=snapshot.idle_expires_at,
                idle_timeout_seconds=int(idle_timeout_seconds),
                answers=[[field, value] for field, value in snapshot.answers],
            )
            .on_conflict_do_nothing()
            .returning(ChatIntakeDraft.id)
        )
        row_id = result.scalar_one_or_none()
        if row_id is None:
            await savepoint.rollback()
            return None
        if event_id is not None and not await _claim_event(db, event_id, row_id):
            await savepoint.rollback()
            return None
    return snapshot


async def transition_draft(
    db: AsyncSession,
    *,
    owner_id: int,
    channel: str,
    draft_id: str,
    expected_version: int,
    action: TransitionAction,
    now: datetime,
    event_id: str,
) -> DraftSnapshot | None:
    if owner_id <= 0 or expected_version <= 0:
        raise ValueError("owner and expected version must be positive")
    if not draft_id.strip() or not event_id.strip():
        raise ValueError("draft and event IDs must not be blank")
    result = await db.execute(
        select(ChatIntakeDraft)
        .where(
            ChatIntakeDraft.owner_id == owner_id,
            ChatIntakeDraft.channel == channel,
            ChatIntakeDraft.draft_id == draft_id,
            ChatIntakeDraft.state.in_(_ACTIVE_STATES),
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    row = result.scalar_one_or_none()
    if row is None or row.version != expected_version:
        return None

    async with db.begin_nested() as savepoint:
        if not await _claim_event(db, event_id, row.id):
            await savepoint.rollback()
            return None

        updated = transition(_snapshot(row), action, now=now)
        if updated.version == row.version:
            return updated
        row.state = updated.state.value
        row.version = updated.version
        row.idle_expires_at = updated.idle_expires_at
        row.answers = [[field, value] for field, value in updated.answers]
        row.pending_field = updated.pending_field
        row.updated_at = now
        await db.flush()
    return updated


Apply: TypeAlias = Callable[[TransitionAction], Awaitable[DraftSnapshot | None]]


def draft_applier(
    db: AsyncSession, draft: DraftSnapshot, *, now: datetime, event_id: str
) -> Apply:
    """Apply actions to this version of the draft. None back means it moved on, or a redelivery."""

    async def apply(action: TransitionAction) -> DraftSnapshot | None:
        return await transition_draft(
            db,
            owner_id=int(draft.owner_key),
            channel=draft.channel,
            draft_id=draft.draft_id,
            expected_version=draft.version,
            action=action,
            now=now,
            event_id=event_id,
        )

    return apply
