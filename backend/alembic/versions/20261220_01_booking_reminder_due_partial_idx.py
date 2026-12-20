"""add partial index ix_bookings_reminder_due_active for reminder polling

Revision ID: 20261220_01_bk_rem_idx
Revises: 20261129_03_bk_rem
Create Date: 2026-12-20

Supplements ix_bookings_reminder_due with a partial index ordered by
(booking_date, booking_time) covering only active reminder candidates so
get_due_reminders skips completed/cancelled/already-sent historical rows.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261220_01_bk_rem_idx"
down_revision: Union[str, Sequence[str], None] = "20261129_03_bk_rem"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

IX_REMINDER_DUE_ACTIVE = "ix_bookings_reminder_due_active"
PARTIAL_PREDICATE = (
    "status = 'CONFIRMED' AND "
    "(reminder_sent_at IS NULL OR reminder_line_outcome = 'UNKNOWN')"
)


def upgrade() -> None:
    op.create_index(
        IX_REMINDER_DUE_ACTIVE,
        "bookings",
        ["booking_date", "booking_time"],
        unique=False,
        postgresql_where=sa.text(PARTIAL_PREDICATE),
    )


def downgrade() -> None:
    op.drop_index(IX_REMINDER_DUE_ACTIVE, table_name="bookings")
