"""Durable intent for the internal side effects of one inbound message (F08).

The webhook path commits the inbound message and the applied marker before it
drains the in-memory outbox. A crash in that window would lose the live-chat
room broadcast and the admin sidebar update. Writing one row in the same
transaction lets a recovery pass re-run those effects; ``dedupe_key`` makes the
write idempotent per webhook event.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.sql import func

from app.db.base import Base


class WebhookEffect(Base):
    __tablename__ = "webhook_effects"

    id = Column(Integer, primary_key=True, autoincrement=True)
    dedupe_key = Column(String(128), unique=True, nullable=False)
    line_user_id = Column(String(64), nullable=False)
    message_id = Column(
        Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, nullable=False, server_default="0")
