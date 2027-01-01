"""add index ix_bookings_user_id for the queue limit and the citizen's own list

Revision ID: 20270101_02_booking_user_idx
Revises: 20270101_01_debt_submission_id
Create Date: 2027-01-01

Bookings wait while the index builds: about 0.2 s at 200,000 rows.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20270101_02_booking_user_idx"
down_revision: Union[str, Sequence[str], None] = "20270101_01_debt_submission_id"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_bookings_user_id"


def upgrade() -> None:
    op.create_index(_INDEX, "bookings", ["user_id"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="bookings")
