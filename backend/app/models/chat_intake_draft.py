from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)

from app.db.base import Base


class ChatIntakeDraft(Base):
    __tablename__ = "chat_intake_drafts"

    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    channel = Column(String(64), nullable=False)
    draft_id = Column(String(64), nullable=False)
    state = Column(String(16), nullable=False)
    version = Column(Integer, nullable=False)
    idle_expires_at = Column(DateTime(timezone=True), nullable=False)
    idle_timeout_seconds = Column(Integer, nullable=False)
    pending_field = Column(String(64), nullable=True)
    answers = Column(JSON, nullable=False, server_default=text("'[]'::json"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        CheckConstraint("version > 0", name="ck_chat_intake_drafts_version_positive"),
        CheckConstraint("idle_timeout_seconds > 0", name="ck_chat_intake_drafts_timeout_positive"),
        CheckConstraint(
            "state IN ('notice', 'collecting', 'review', 'paused', 'submitted', 'cancelled', 'expired')",
            name="ck_chat_intake_drafts_state",
        ),
        Index(
            "uq_chat_intake_drafts_active_owner_channel",
            "owner_id",
            "channel",
            unique=True,
            postgresql_where=text("state IN ('notice', 'collecting', 'review', 'paused')"),
        ),
        Index("uq_chat_intake_drafts_owner_channel_draft_id", "owner_id", "channel", "draft_id", unique=True),
    )


class ChatIntakeProcessedEvent(Base):
    __tablename__ = "chat_intake_processed_events"

    event_id = Column(String(64), primary_key=True)
    draft_id = Column(
        Integer,
        ForeignKey("chat_intake_drafts.id", ondelete="CASCADE"),
        nullable=False,
    )
    processed_at = Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (Index("ix_chat_intake_processed_events_draft_id", "draft_id"),)
