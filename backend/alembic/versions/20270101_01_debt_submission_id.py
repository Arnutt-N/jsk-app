"""add debt_mediation_requests.submission_id, so a retried submission returns the saved case

Revision ID: 20270101_01_debt_submission_id
Revises: 20261226_01_booking_topic
Create Date: 2027-01-01
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20270101_01_debt_submission_id"
down_revision: Union[str, Sequence[str], None] = "20261226_01_booking_topic"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_debt_mediation_requests_submission_id"


def upgrade() -> None:
    op.add_column("debt_mediation_requests", sa.Column("submission_id", sa.String(length=36), nullable=True))
    op.create_index(_INDEX, "debt_mediation_requests", ["submission_id"], unique=True)


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="debt_mediation_requests")
    op.drop_column("debt_mediation_requests", "submission_id")
