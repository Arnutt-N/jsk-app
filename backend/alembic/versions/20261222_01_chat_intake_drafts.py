"""persist versioned LINE chat intake drafts and applied event IDs"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261222_01_chat_intake"
down_revision: Union[str, Sequence[str], None] = "20261221_01_staff_rec"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "chat_intake_drafts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("channel", sa.String(64), nullable=False),
        sa.Column("draft_id", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("pending_field", sa.String(64), nullable=True),
        sa.Column("answers", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("version > 0", name="ck_chat_intake_drafts_version_positive"),
        sa.CheckConstraint("idle_timeout_seconds > 0", name="ck_chat_intake_drafts_timeout_positive"),
        sa.CheckConstraint(
            "state IN ('notice', 'collecting', 'review', 'paused', 'submitted', 'cancelled', 'expired')",
            name="ck_chat_intake_drafts_state",
        ),
    )
    op.create_index(
        "uq_chat_intake_drafts_active_owner_channel",
        "chat_intake_drafts",
        ["owner_id", "channel"],
        unique=True,
        postgresql_where=sa.text("state IN ('notice', 'collecting', 'review', 'paused')"),
    )
    op.create_index(
        "uq_chat_intake_drafts_owner_channel_draft_id",
        "chat_intake_drafts",
        ["owner_id", "channel", "draft_id"],
        unique=True,
    )
    op.create_table(
        "chat_intake_processed_events",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column(
            "draft_id",
            sa.Integer(),
            sa.ForeignKey("chat_intake_drafts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_chat_intake_processed_events_draft_id", "chat_intake_processed_events", ["draft_id"])


def downgrade() -> None:
    op.drop_index("ix_chat_intake_processed_events_draft_id", table_name="chat_intake_processed_events")
    op.drop_table("chat_intake_processed_events")
    op.drop_index("uq_chat_intake_drafts_owner_channel_draft_id", table_name="chat_intake_drafts")
    op.drop_index("uq_chat_intake_drafts_active_owner_channel", table_name="chat_intake_drafts")
    op.drop_table("chat_intake_drafts")
