"""add booking_reminder_channels and per-channel scalar reminder outcomes

Revision ID: 20261129_03_bk_rem
Revises: 20261129_02_wh_fx
Create Date: 2026-11-29

1. Creates ``booking_reminder_channels`` to isolate email vs LINE reminder
   outcomes, frozen recipient/payload snapshots, and 23h55m LINE retry keys.
2. Adds nullable scalar projection columns on ``bookings`` for fast list/detail
   serialization and drops ``bookings.reminder_attempt_id``.
3. Backfills ``reminder_latest_outcome`` and ``reminder_latest_at`` from
   existing ``reminder_sent_at`` / ``reminder_failed_at`` timestamps.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy import text

from alembic import op

revision: str = "20261129_03_bk_rem"
down_revision: Union[str, Sequence[str], None] = "20261129_02_wh_fx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "booking_reminder_channels",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), server_default="NOT_SENT", nullable=False),
        sa.Column("attempt_id", sa.String(length=64), nullable=True),
        sa.Column("first_submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recipient_encrypted", sa.Text(), nullable=True),
        sa.Column("payload_snapshot", sa.JSON(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "booking_id",
            "channel",
            name="uq_booking_reminder_channels_booking_channel",
        ),
    )
    op.create_index(
        "ix_booking_reminder_channels_booking_id",
        "booking_reminder_channels",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        "ix_booking_reminder_channels_outcome",
        "booking_reminder_channels",
        ["outcome"],
        unique=False,
    )

    op.add_column("bookings", sa.Column("reminder_latest_outcome", sa.String(length=16), nullable=True))
    op.add_column("bookings", sa.Column("reminder_latest_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("reminder_email_outcome", sa.String(length=16), nullable=True))
    op.add_column("bookings", sa.Column("reminder_email_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("reminder_line_outcome", sa.String(length=16), nullable=True))
    op.add_column("bookings", sa.Column("reminder_line_sent_at", sa.DateTime(timezone=True), nullable=True))

    op.execute(
        text(
            "UPDATE bookings "
            "SET reminder_latest_outcome = CASE "
            "    WHEN reminder_failed_at IS NOT NULL "
            "         AND (reminder_sent_at IS NULL OR reminder_failed_at > reminder_sent_at) "
            "        THEN 'NOT_SENT' "
            "    WHEN reminder_sent_at IS NOT NULL AND reminder_failed_at IS NOT NULL "
            "        THEN 'UNKNOWN' "
            "    WHEN reminder_sent_at IS NOT NULL "
            "        THEN 'SENT' "
            "    ELSE NULL "
            "END, "
            "reminder_latest_at = CASE "
            "    WHEN reminder_failed_at IS NOT NULL "
            "         AND (reminder_sent_at IS NULL OR reminder_failed_at > reminder_sent_at) "
            "        THEN reminder_failed_at "
            "    ELSE reminder_sent_at "
            "END "
            "WHERE reminder_sent_at IS NOT NULL OR reminder_failed_at IS NOT NULL"
        )
    )

    op.drop_column("bookings", "reminder_attempt_id")


def downgrade() -> None:
    op.add_column("bookings", sa.Column("reminder_attempt_id", sa.String(length=64), nullable=True))

    op.drop_column("bookings", "reminder_line_sent_at")
    op.drop_column("bookings", "reminder_line_outcome")
    op.drop_column("bookings", "reminder_email_sent_at")
    op.drop_column("bookings", "reminder_email_outcome")
    op.drop_column("bookings", "reminder_latest_at")
    op.drop_column("bookings", "reminder_latest_outcome")

    op.drop_index("ix_booking_reminder_channels_outcome", table_name="booking_reminder_channels")
    op.drop_index("ix_booking_reminder_channels_booking_id", table_name="booking_reminder_channels")
    op.drop_table("booking_reminder_channels")
