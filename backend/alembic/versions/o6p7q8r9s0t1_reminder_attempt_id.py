"""add a stable reminder-attempt id for provider retry dedup

Revision ID: o6p7q8r9s0t1
Revises: n5o6p7q8r9s0
Create Date: 2026-11-29

Reused as the LINE ``x-line-retry-key`` while a reminder attempt is pending, so
a crash after the provider accepted the push does not deliver it twice (F10).
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "o6p7q8r9s0t1"
down_revision: Union[str, Sequence[str], None] = "n5o6p7q8r9s0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bookings",
        sa.Column("reminder_attempt_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bookings", "reminder_attempt_id")
