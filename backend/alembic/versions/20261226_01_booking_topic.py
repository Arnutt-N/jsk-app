"""add bookings.service_topic, the detail under the shared topic type

Revision ID: 20261226_01_booking_topic
Revises: 20261222_01_chat_intake
Create Date: 2026-12-26
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261226_01_booking_topic"
down_revision: Union[str, Sequence[str], None] = "20261222_01_chat_intake"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("service_topic", sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column("bookings", "service_topic")
