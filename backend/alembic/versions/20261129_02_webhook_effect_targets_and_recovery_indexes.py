"""add webhook effect per-target delivery columns and recovery/purge indexes

Revision ID: 20261129_02_wh_fx
Revises: 20261129_01_email_bc
Create Date: 2026-11-29

1. Splits live-chat room and sidebar fan-out tracking on ``webhook_effects`` so
   a failure in one target retries only that target without re-delivering the
   already-completed target, and adds claim/backoff columns for multi-worker recovery.
2. Replaces pending recovery partial indexes with deterministic ``(ts, id)``
   key-ordered indexes for bounded batching and adds full-table purge and unread
   partial covering indexes.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy import text

from alembic import op

revision: str = "20261129_02_wh_fx"
down_revision: Union[str, Sequence[str], None] = "20261129_01_email_bc"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "webhook_effects",
        sa.Column("room_delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("room_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("room_last_error", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("sidebar_delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("sidebar_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("sidebar_last_error", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "webhook_effects",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.execute(
        text(
            "UPDATE webhook_effects "
            "SET room_delivered_at = processed_at, "
            "    sidebar_delivered_at = processed_at, "
            "    room_attempts = attempts, "
            "    sidebar_attempts = attempts "
            "WHERE processed_at IS NOT NULL"
        )
    )
    op.execute(
        text(
            "UPDATE webhook_effects "
            "SET room_attempts = attempts, "
            "    sidebar_attempts = attempts "
            "WHERE processed_at IS NULL AND attempts > 0"
        )
    )

    op.execute("DROP INDEX IF EXISTS ix_webhook_events_pending")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_events_pending_ordered "
        "ON webhook_events (received_at, event_id) "
        "WHERE inbound_applied_at IS NULL AND inbound_error IS NULL"
    )

    op.execute("DROP INDEX IF EXISTS ix_webhook_effects_pending")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_effects_pending_claim "
        "ON webhook_effects (created_at, id) "
        "WHERE processed_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_effects_created_at "
        "ON webhook_effects (created_at, id)"
    )

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_messages_unread_count "
        "ON messages (user_id, created_at, id) "
        "WHERE direction = 'INCOMING'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_messages_unread_count")
    op.execute("DROP INDEX IF EXISTS ix_webhook_effects_created_at")
    op.execute("DROP INDEX IF EXISTS ix_webhook_effects_pending_claim")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_effects_pending "
        "ON webhook_effects (created_at) "
        "WHERE processed_at IS NULL"
    )
    op.execute("DROP INDEX IF EXISTS ix_webhook_events_pending_ordered")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_events_pending "
        "ON webhook_events (received_at) "
        "WHERE inbound_applied_at IS NULL AND inbound_error IS NULL"
    )

    op.drop_column("webhook_effects", "next_attempt_at")
    op.drop_column("webhook_effects", "claimed_at")
    op.drop_column("webhook_effects", "sidebar_last_error")
    op.drop_column("webhook_effects", "sidebar_attempts")
    op.drop_column("webhook_effects", "sidebar_delivered_at")
    op.drop_column("webhook_effects", "room_last_error")
    op.drop_column("webhook_effects", "room_attempts")
    op.drop_column("webhook_effects", "room_delivered_at")
