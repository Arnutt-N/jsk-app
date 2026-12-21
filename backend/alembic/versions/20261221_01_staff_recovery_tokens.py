"""add staff_recovery_tokens table for zero-SMTP recovery

Revision ID: 20261221_01_staff_rec
Revises: 20261220_01_bk_rem_idx
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261221_01_staff_rec"
down_revision: Union[str, Sequence[str], None] = "20261220_01_bk_rem_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "staff_recovery_tokens",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("issued_by_admin_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_staff_recovery_tokens_id", "staff_recovery_tokens", ["id"], unique=False)
    op.create_index(
        "ix_staff_recovery_tokens_user_id",
        "staff_recovery_tokens",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_staff_recovery_tokens_token_hash",
        "staff_recovery_tokens",
        ["token_hash"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_staff_recovery_tokens_token_hash", table_name="staff_recovery_tokens")
    op.drop_index("ix_staff_recovery_tokens_user_id", table_name="staff_recovery_tokens")
    op.drop_index("ix_staff_recovery_tokens_id", table_name="staff_recovery_tokens")
    op.drop_table("staff_recovery_tokens")
