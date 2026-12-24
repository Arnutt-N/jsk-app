"""Turn a confirmed review into exactly one service request."""

from __future__ import annotations

from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.media_file import MediaFile
from app.models.service_request import ServiceRequest
from app.services.chat_intake.contract import (
    ChatIntakeDraft,
    ChatIntakeValidationError,
    resolve_chat_intake,
)
from app.services.chat_intake.storage import note_answer, photo_ids, transition_draft
from app.services.chat_intake.transitions import DraftSnapshot, SubmitDraft
from app.services.consent_text import FIRST_VERSION, load_consent
from app.services.service_request_intake import build_service_request, media_attachment

# The draft answer naming the consent version on the citizen's screen.
CONSENT_FIELD = "consent_version"
CONSENT_CHANGED_TEXT = "ข้อความยินยอมมีการปรับปรุง กรุณาอ่านและยืนยันอีกครั้งค่ะ"
SUBMIT_COMMAND = "ยืนยันส่งเรื่อง"
_ID_FIELDS = ("topic_category_id", "topic_subcategory_id", "province_id", "district_id", "sub_district_id")


def shown_version(draft: DraftSnapshot) -> str:
    """A draft with none noted was shown the first default sentence."""
    return dict(draft.answers).get(CONSENT_FIELD, FIRST_VERSION)


async def consent_to_show(db: AsyncSession, draft: DraftSnapshot) -> tuple[str, DraftSnapshot]:
    """The current sentence, noted on the draft as the one this screen shows.

    Bind the screen's buttons to the returned draft: a changed sentence is a new version.
    """
    consent = await load_consent(db)
    if shown_version(draft) != consent.version:
        draft = await note_answer(db, draft, CONSENT_FIELD, consent.version)
    return consent.text, draft


def _submission_id(owner_id: int, draft_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"line-chat-intake:{owner_id}:{draft_id}"))


async def submitted_request(db: AsyncSession, *, owner_id: int, draft_id: str) -> ServiceRequest | None:
    """The request this draft already became, for a repeated confirm."""
    query = select(ServiceRequest).where(
        ServiceRequest.submission_id == _submission_id(owner_id, draft_id),
        ServiceRequest.user_id == owner_id,
    )
    return (await db.execute(query)).scalar_one_or_none()


def _contract_answers(answers: dict[str, str]) -> dict[str, object]:
    values: dict[str, object] = {
        field: value for field, value in answers.items() if field in ChatIntakeDraft.model_fields
    }
    for field in _ID_FIELDS:
        value = answers.get(field, "")
        if value.isdecimal():
            values[field] = int(value)
    values["media_ids"] = photo_ids(answers)
    return values


async def stored_images(db: AsyncSession, media_ids: list[str] | tuple[UUID, ...]) -> dict[str, str]:
    """id -> filename for the ids that are still stored images."""
    query = select(MediaFile.id, MediaFile.filename).where(
        MediaFile.id.in_([UUID(str(media_id)) for media_id in media_ids]),
        MediaFile.mime_type.startswith("image/"),
    )
    return {str(row.id): row.filename for row in await db.execute(query)}


async def surviving_photos(db: AsyncSession, answers: dict[str, str]) -> list[str]:
    stored = await stored_images(db, photo_ids(answers))
    return [media_id for media_id in photo_ids(answers) if media_id in stored]


async def _attachments(db: AsyncSession, media_ids: tuple[UUID, ...]) -> list[dict]:
    """Stored images only, in the order sent. Raises when one is gone."""
    if not media_ids:
        return []
    names = await stored_images(db, media_ids)
    if len(names) != len(media_ids):
        raise ChatIntakeValidationError({"media_ids": "unavailable_media"})
    return [media_attachment(media_id, names[str(media_id)]) for media_id in media_ids]


async def submit_draft(
    db: AsyncSession,
    *,
    owner_id: int,
    channel: str,
    draft: DraftSnapshot,
    now: datetime,
    event_id: str,
) -> ServiceRequest | None:
    """Close the draft and add its request in one transaction. Caller owns commit.

    Returns None when the draft moved on first. Raises ChatIntakeValidationError,
    leaving the draft untouched, when an answer no longer holds.
    """
    intake = ChatIntakeDraft.from_answers(_contract_answers(dict(draft.answers)))
    resolved = await resolve_chat_intake(intake, db)
    attachments = await _attachments(db, resolved.media_ids)
    closed = await transition_draft(
        db,
        owner_id=owner_id,
        channel=channel,
        draft_id=draft.draft_id,
        expected_version=draft.version,
        action=SubmitDraft(confirmed=True),
        now=now,
        event_id=event_id,
    )
    if closed is None:
        return None
    request = build_service_request(
        resolved.request,
        user_id=owner_id,
        submission_id=_submission_id(owner_id, draft.draft_id),
        details={
            "source": "LINE chat",
            "consent": {
                "version": shown_version(draft),
                "action": SUBMIT_COMMAND,
                "at": now.isoformat(),
                "channel": channel,
            },
        },
        attachments=attachments,
        source="LINE_CHAT",
    )
    db.add(request)
    await db.flush()
    return request
