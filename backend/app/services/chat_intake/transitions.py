"""Pure, immutable lifecycle transitions for LINE intake drafts."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TypeAlias


class DraftState(StrEnum):
    NOTICE = "notice"
    COLLECTING = "collecting"
    REVIEW = "review"
    SUBMITTED = "submitted"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class DraftSnapshot:
    owner_key: str
    channel: str
    draft_id: str
    state: DraftState
    version: int
    idle_expires_at: datetime
    idle_timeout: timedelta
    answers: tuple[tuple[str, str], ...]
    pending_field: str | None = None


ACTIVE_STATES = (DraftState.NOTICE, DraftState.COLLECTING, DraftState.REVIEW, DraftState.PAUSED)

PAUSABLE_STATES = (DraftState.COLLECTING, DraftState.REVIEW)

# The answer that sets a booking apart from a report.
BOOKING_MARKER = ("draft_kind", "booking")
# pending_field value while waiting for the citizen to confirm a cancel.
CONFIRM_CANCEL = "confirm_cancel"

# Answers that stop being valid when their parent answer changes. Field names
# follow the chat intake contract and the booking request.
_DEPENDENT_FIELDS = {
    "topic_category_id": ("topic_subcategory_id",),
    "province_id": ("district_id", "sub_district_id"),
    "district_id": ("sub_district_id",),
    "media_ids": ("media_offer",),
    "service_type": ("service_topic", "booking_date", "booking_time"),
    "booking_date": ("booking_time",),
}


@dataclass(frozen=True, slots=True)
class AcknowledgeNotice:
    offered_photos: str = ""


@dataclass(frozen=True, slots=True)
class RecordAnswer:
    field: str
    value: str
    next_field: str | None = None
    complete: bool = False


@dataclass(frozen=True, slots=True)
class AskField:
    """Change what is being asked (back, edit, page, cancel check) without an answer."""

    field: str | None
    complete: bool = False


@dataclass(frozen=True, slots=True)
class ReviewAnswers:
    pass


@dataclass(frozen=True, slots=True)
class SubmitDraft:
    confirmed: bool


@dataclass(frozen=True, slots=True)
class PauseForStaff:
    pass


@dataclass(frozen=True, slots=True)
class ResumeIntake:
    agent_released: bool
    confirmed: bool
    complete: bool = False


@dataclass(frozen=True, slots=True)
class CancelDraft:
    confirmed: bool


TransitionAction: TypeAlias = (
    AcknowledgeNotice | RecordAnswer | AskField | ReviewAnswers | SubmitDraft | PauseForStaff | ResumeIntake | CancelDraft
)


class TransitionRejected(ValueError):
    """Raised when an action is invalid for current lifecycle state."""


def _require_aware(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("current time must be timezone-aware")


def _next_snapshot(
    draft: DraftSnapshot,
    *,
    now: datetime,
    state: DraftState | None = None,
    answers: tuple[tuple[str, str], ...] | None = None,
    refresh_idle: bool = False,
) -> DraftSnapshot:
    next_state = state or draft.state
    return replace(
        draft,
        state=next_state,
        pending_field=draft.pending_field if next_state in ACTIVE_STATES else None,
        version=draft.version + 1,
        answers=draft.answers if answers is None else answers,
        idle_expires_at=now + draft.idle_timeout if refresh_idle else draft.idle_expires_at,
    )


def merge_answer(
    answers: tuple[tuple[str, str], ...], field: str, value: str
) -> tuple[tuple[str, str], ...]:
    """Set one answer, dropping the answers that depended on its old value."""
    # Answering about photos settles the offer even when the list stays the same.
    changed = field == "media_ids" or dict(answers).get(field) != value
    dropped = {field, *(_DEPENDENT_FIELDS.get(field, ()) if changed else ())}
    return (*(item for item in answers if item[0] not in dropped), (field, value))


def create_draft(
    *,
    owner_key: str,
    channel: str,
    draft_id: str,
    now: datetime,
    idle_timeout: timedelta,
) -> DraftSnapshot:
    """Create notice-gated draft. Idle has no persisted draft row/state."""
    _require_aware(now)
    if not all(isinstance(value, str) and value.strip() for value in (owner_key, channel, draft_id)):
        raise ValueError("owner, channel, and draft ID must not be blank")
    if not isinstance(idle_timeout, timedelta) or idle_timeout <= timedelta(0):
        raise ValueError("idle timeout must be a positive duration")
    return DraftSnapshot(
        owner_key=owner_key,
        channel=channel,
        draft_id=draft_id,
        state=DraftState.NOTICE,
        version=1,
        idle_expires_at=now + idle_timeout,
        idle_timeout=idle_timeout,
        answers=(),
    )


def transition(
    draft: DraftSnapshot,
    action: TransitionAction,
    *,
    now: datetime,
) -> DraftSnapshot:
    """Apply one explicit action without mutating input snapshot."""
    _require_aware(now)
    if draft.state not in ACTIVE_STATES:
        raise TransitionRejected(f"draft is terminal: {draft.state}")
    expired = expire_if_idle(draft, now=now)
    if expired is not draft:
        return expired

    if isinstance(action, AcknowledgeNotice):
        if draft.state is not DraftState.NOTICE:
            raise TransitionRejected(f"notice cannot be acknowledged from {draft.state}")
        started = _next_snapshot(draft, now=now, state=DraftState.COLLECTING, refresh_idle=True)
        if not action.offered_photos:
            return started
        # Asked until answered: the question lasts as long as this entry does.
        return replace(started, answers=(("media_offer", action.offered_photos),))

    if isinstance(action, RecordAnswer):
        if draft.state not in {DraftState.COLLECTING, DraftState.REVIEW}:
            raise TransitionRejected("answers require collecting or review state")
        if not isinstance(action.field, str) or not action.field.strip():
            raise ValueError("answer field must not be blank")
        updated = _next_snapshot(
            draft,
            now=now,
            state=DraftState.REVIEW if action.complete else DraftState.COLLECTING,
            answers=merge_answer(draft.answers, action.field, action.value),
            refresh_idle=True,
        )
        return replace(updated, pending_field=action.next_field)

    if isinstance(action, AskField):
        if draft.state not in {*PAUSABLE_STATES, DraftState.PAUSED}:
            raise TransitionRejected(f"nothing can be asked from {draft.state}")
        state = DraftState.REVIEW if action.complete else DraftState.COLLECTING
        if draft.state is DraftState.PAUSED:
            state = DraftState.PAUSED
        updated = _next_snapshot(draft, now=now, state=state, refresh_idle=True)
        return replace(updated, pending_field=action.field)

    if isinstance(action, ReviewAnswers):
        if draft.state is not DraftState.COLLECTING or draft.pending_field is not None:
            raise TransitionRejected("review requires collecting state with no pending field")
        return _next_snapshot(draft, now=now, state=DraftState.REVIEW, refresh_idle=True)

    if isinstance(action, SubmitDraft):
        if draft.state is not DraftState.REVIEW:
            raise TransitionRejected("only reviewed drafts can be submitted")
        if not action.confirmed:
            return draft
        return _next_snapshot(draft, now=now, state=DraftState.SUBMITTED, answers=())

    if isinstance(action, PauseForStaff):
        if draft.state not in PAUSABLE_STATES:
            raise TransitionRejected("only collecting or review drafts can pause")
        return _next_snapshot(draft, now=now, state=DraftState.PAUSED)

    if isinstance(action, ResumeIntake):
        if draft.state is not DraftState.PAUSED:
            raise TransitionRejected("only paused drafts can resume")
        if not action.agent_released or not action.confirmed:
            return draft
        state = DraftState.REVIEW if action.complete else DraftState.COLLECTING
        resumed = _next_snapshot(draft, now=now, state=state, refresh_idle=True)
        return replace(resumed, pending_field=None) if draft.pending_field == CONFIRM_CANCEL else resumed

    if isinstance(action, CancelDraft):
        if not action.confirmed:
            return draft
        return _next_snapshot(draft, now=now, state=DraftState.CANCELLED, answers=())

    raise TypeError(f"unsupported transition action: {type(action).__name__}")


def expire_if_idle(draft: DraftSnapshot, *, now: datetime) -> DraftSnapshot:
    """Expire draft at idle deadline and clear retained answers."""
    _require_aware(now)
    if draft.state not in ACTIVE_STATES:
        return draft
    if now < draft.idle_expires_at:
        return draft
    return _next_snapshot(draft, now=now, state=DraftState.EXPIRED, answers=())
