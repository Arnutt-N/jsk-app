from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import cast

import pytest

from app.services.chat_intake.transitions import (
    AcknowledgeNotice,
    CancelDraft,
    DraftState,
    PauseForStaff,
    RecordAnswer,
    ResumeIntake,
    ReviewAnswers,
    SubmitDraft,
    TransitionAction,
    TransitionRejected,
    create_draft,
    expire_if_idle,
    transition,
)

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
TIMEOUT = timedelta(minutes=30)


def test_new_draft_starts_at_notice_without_idle_answers() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-1",
        now=NOW,
        idle_timeout=TIMEOUT,
    )

    assert draft.state is DraftState.NOTICE
    assert draft.version == 1
    assert draft.answers == ()
    assert draft.idle_expires_at == NOW + TIMEOUT


def test_notice_must_be_acknowledged_before_collecting_answers() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-2",
        now=NOW,
        idle_timeout=TIMEOUT,
    )

    with pytest.raises(TransitionRejected):
        transition(draft, RecordAnswer(field="topic", value="housing"), now=NOW)

    collecting = transition(draft, AcknowledgeNotice(), now=NOW + timedelta(seconds=1))
    assert collecting.state is DraftState.COLLECTING
    assert collecting.version == 2


def test_answer_transition_is_immutable_and_refreshes_idle_expiry() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-3",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    collecting = transition(draft, AcknowledgeNotice(), now=NOW)

    answered = transition(
        collecting,
        RecordAnswer(field="topic", value="housing"),
        now=NOW + timedelta(minutes=5),
    )
    edited = transition(
        answered,
        RecordAnswer(field="topic", value="safety"),
        now=NOW + timedelta(minutes=6),
    )

    assert edited.answers == (("topic", "safety"),)
    assert collecting.state is DraftState.COLLECTING
    assert collecting.answers == ()
    assert answered.answers == (("topic", "housing"),)
    assert answered.version == collecting.version + 1
    assert answered.idle_expires_at == NOW + timedelta(minutes=35)


def test_pause_requires_resume_confirmation_and_staff_release() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-4",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    collecting = transition(draft, AcknowledgeNotice(), now=NOW)
    with pytest.raises(TransitionRejected):
        transition(draft, PauseForStaff(), now=NOW)
    assert collecting.idle_expires_at == NOW + TIMEOUT
    answered = transition(
        collecting,
        RecordAnswer(field="topic", value="housing"),
        now=NOW + timedelta(seconds=30),
    )
    paused = transition(answered, PauseForStaff(), now=NOW + timedelta(minutes=1))
    with pytest.raises(TransitionRejected):
        transition(paused, PauseForStaff(), now=NOW + timedelta(minutes=2))
    pause_action_time = NOW + timedelta(minutes=2)
    assert transition(paused, CancelDraft(confirmed=False), now=pause_action_time) is paused
    assert transition(paused, CancelDraft(confirmed=True), now=pause_action_time).state is DraftState.CANCELLED

    assert paused.state is DraftState.PAUSED
    assert paused.idle_expires_at == answered.idle_expires_at
    pause_expired = transition(
        paused,
        ResumeIntake(agent_released=True, confirmed=True),
        now=paused.idle_expires_at,
    )
    assert pause_expired.state is DraftState.EXPIRED
    assert pause_expired.answers == ()
    assert (
        transition(
            paused,
            ResumeIntake(agent_released=False, confirmed=True),
            now=NOW + timedelta(minutes=2),
        )
        is paused
    )
    assert (
        transition(
            paused,
            ResumeIntake(agent_released=True, confirmed=False),
            now=NOW + timedelta(minutes=2),
        )
        is paused
    )

    resumed = transition(
        paused,
        ResumeIntake(agent_released=True, confirmed=True),
        now=NOW + timedelta(minutes=2),
    )
    assert resumed.state is DraftState.COLLECTING
    assert resumed.answers == (("topic", "housing"),)
    assert resumed.version == paused.version + 1
    assert resumed.idle_expires_at == NOW + timedelta(minutes=32)


def test_confirmed_cancel_clears_answers_and_blocks_reuse() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-5",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    collecting = transition(draft, AcknowledgeNotice(), now=NOW)
    answered = transition(
        collecting,
        RecordAnswer(field="description", value="synthetic"),
        now=NOW,
    )
    not_cancelled = transition(
        answered,
        CancelDraft(confirmed=False),
        now=NOW + timedelta(minutes=1),
    )
    cancelled = transition(
        not_cancelled,
        CancelDraft(confirmed=True),
        now=NOW + timedelta(minutes=1),
    )

    assert not_cancelled is answered
    assert cancelled.state is DraftState.CANCELLED
    assert cancelled.answers == ()
    assert cancelled.version == answered.version + 1
    with pytest.raises(TransitionRejected):
        transition(cancelled, AcknowledgeNotice(), now=NOW + timedelta(minutes=2))

    notice = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-8",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    assert transition(notice, CancelDraft(confirmed=False), now=NOW) is notice
    assert transition(notice, CancelDraft(confirmed=True), now=NOW).state is DraftState.CANCELLED

    before_deadline = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-8",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    assert expire_if_idle(before_deadline, now=NOW + TIMEOUT - timedelta(seconds=1)) is before_deadline


def test_invalid_draft_creation_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        create_draft(
            owner_key=" ",
            channel="line",
            draft_id="draft-9",
            now=NOW,
            idle_timeout=TIMEOUT,
        )
    with pytest.raises(ValueError):
        create_draft(
            owner_key="synthetic-owner",
            channel="line",
            draft_id="draft-9",
            now=NOW,
            idle_timeout=timedelta(0),
        )


def test_blank_answer_field_is_rejected() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-10",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    collecting = transition(draft, AcknowledgeNotice(), now=NOW)

    with pytest.raises(ValueError):
        transition(collecting, RecordAnswer(field=" ", value="synthetic"), now=NOW)
    with pytest.raises(TypeError):
        transition(collecting, cast("TransitionAction", object()), now=NOW)


def test_expiry_clears_answers_and_blocks_reuse_at_boundary() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-6",
        now=NOW,
        idle_timeout=TIMEOUT,
    )
    collecting = transition(draft, AcknowledgeNotice(), now=NOW)
    answered = transition(
        collecting,
        RecordAnswer(field="topic", value="housing"),
        now=NOW,
    )

    expired = expire_if_idle(answered, now=NOW + TIMEOUT)
    late_answer = transition(
        answered,
        RecordAnswer(field="description", value="too late"),
        now=NOW + TIMEOUT,
    )

    assert late_answer.state is DraftState.EXPIRED
    assert late_answer.answers == ()
    assert expired.state is DraftState.EXPIRED
    assert expired.answers == ()
    assert expired.version == answered.version + 1
    assert expire_if_idle(expired, now=NOW + TIMEOUT + timedelta(days=1)) is expired
    with pytest.raises(TransitionRejected):
        transition(expired, ResumeIntake(agent_released=True, confirmed=True), now=NOW)


def test_transition_rejects_naive_current_time() -> None:
    draft = create_draft(
        owner_key="synthetic-owner",
        channel="line",
        draft_id="draft-7",
        now=NOW,
        idle_timeout=TIMEOUT,
    )

    with pytest.raises(ValueError):
        transition(draft, AcknowledgeNotice(), now=datetime(2026, 12, 22, 9, 0))


def _collecting(*answers: tuple[str, str]):
    draft = create_draft(
        owner_key="synthetic-owner", channel="line", draft_id="draft-flow", now=NOW, idle_timeout=TIMEOUT
    )
    draft = transition(draft, AcknowledgeNotice(), now=NOW)
    for field, value in answers:
        draft = transition(draft, RecordAnswer(field=field, value=value), now=NOW)
    return draft


def test_answer_records_the_next_pending_field() -> None:
    draft = transition(_collecting(), RecordAnswer("district_id", "7", next_field="sub_district_id"), now=NOW)

    assert draft.pending_field == "sub_district_id"


@pytest.mark.parametrize(
    ("edited", "kept"),
    [
        ("province_id", {"topic_category_id", "topic_subcategory_id", "province_id"}),
        ("district_id", {"topic_category_id", "topic_subcategory_id", "province_id", "district_id"}),
        ("topic_category_id", {"topic_category_id", "province_id", "district_id", "sub_district_id"}),
    ],
)
def test_changing_a_parent_answer_drops_only_its_dependents(edited: str, kept: set[str]) -> None:
    fields = ("topic_category_id", "topic_subcategory_id", "province_id", "district_id", "sub_district_id")
    draft = _collecting(*((field, "1") for field in fields))

    changed = transition(draft, RecordAnswer(edited, "2"), now=NOW)
    repeated = transition(draft, RecordAnswer(edited, "1"), now=NOW)

    assert {field for field, _ in changed.answers} == kept
    assert {field for field, _ in repeated.answers} == set(fields)


def test_review_then_confirmed_submit_is_terminal_and_clears_answers() -> None:
    draft = _collecting(("description", "synthetic"))
    with pytest.raises(TransitionRejected):
        transition(draft, SubmitDraft(confirmed=True), now=NOW)

    review = transition(draft, ReviewAnswers(), now=NOW)
    assert review.state is DraftState.REVIEW
    assert transition(review, SubmitDraft(confirmed=False), now=NOW) is review
    submitted = transition(review, SubmitDraft(confirmed=True), now=NOW)

    assert submitted.state is DraftState.SUBMITTED
    assert submitted.answers == ()
    assert expire_if_idle(submitted, now=NOW + TIMEOUT) is submitted
    with pytest.raises(TransitionRejected):
        transition(submitted, CancelDraft(confirmed=True), now=NOW)


def test_review_is_refused_while_a_field_is_pending() -> None:
    draft = transition(_collecting(), RecordAnswer("district_id", "7", next_field="sub_district_id"), now=NOW)

    with pytest.raises(TransitionRejected):
        transition(draft, ReviewAnswers(), now=NOW)


def test_review_draft_can_be_edited_paused_and_cancelled() -> None:
    review = transition(_collecting(("description", "old")), ReviewAnswers(), now=NOW)

    edited = transition(review, RecordAnswer("description", "new"), now=NOW)
    paused = transition(review, PauseForStaff(), now=NOW)
    resumed = transition(paused, ResumeIntake(agent_released=True, confirmed=True), now=NOW)

    assert edited.state is DraftState.COLLECTING
    assert edited.answers == (("description", "new"),)
    assert resumed.state is DraftState.COLLECTING
    assert resumed.answers == review.answers
    assert transition(review, CancelDraft(confirmed=True), now=NOW).state is DraftState.CANCELLED
