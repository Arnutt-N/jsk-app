"""snapshot the approved content at schedule time

Revision ID: r9s0t1u2v3w4
Revises: p7q8r9s0t1u2
Create Date: 2026-11-29

Serialized LINE messages captured when a broadcast is scheduled. A scheduled
send replays this snapshot, so an OBJECT_REF template edit after approval
cannot change the outgoing content (F17).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "u1u2v3w4x5y6"
down_revision: Union[str, Sequence[str], None] = "p7q8r9s0t1u2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "broadcasts",
        sa.Column(
            "scheduled_content_snapshot",
            postgresql.JSONB(),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("broadcasts", "scheduled_content_snapshot")