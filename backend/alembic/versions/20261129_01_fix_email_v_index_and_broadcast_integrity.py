"""fix email whitespace index expression and broadcast schedule integrity

Revision ID: 20261129_01_email_bc
Revises: u1u2v3w4x5y6
Create Date: 2026-11-29

1. Replaces PostgreSQL's literal ``E'\\v'`` trim character set (interpreted as
   letter ``v``) with explicit ``chr(...)`` concatenation matching Python's
   ``EMAIL_WHITESPACE`` for normalization and ``uq_users_email_lower``.
2. Quarantines pre-snapshot ``SCHEDULED`` broadcasts to ``INVALID`` so they
   require explicit staff reapproval instead of falling back to editable
   template content at send time.
3. Adds partial index ``ix_broadcasts_scheduled_due`` for due scheduler polls.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy import text

from alembic import op

revision: str = "20261129_01_email_bc"
down_revision: Union[str, Sequence[str], None] = "u1u2v3w4x5y6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WS = "chr(32) || chr(9) || chr(10) || chr(13) || chr(12) || chr(11)"
_PREV_BROKEN_WS = r"E' \t\n\r\f\v'"


def upgrade() -> None:
    conn = op.get_bind()
    dup_count = conn.execute(
        text(
            "SELECT count(*) FROM ("
            f"  SELECT lower(btrim(email, {_WS})) AS canonical FROM users"
            f"  WHERE btrim(email, {_WS}) <> ''"
            "  GROUP BY 1 HAVING count(*) > 1"
            ") AS duplicates"
        )
    ).scalar_one()
    if dup_count:
        raise RuntimeError(
            f"Cannot repair email index: {dup_count} duplicate group(s) differ only "
            "by case or surrounding ASCII whitespace. Resolve before upgrading."
        )

    op.execute("DROP INDEX IF EXISTS uq_users_email_lower")
    op.execute(text(f"UPDATE users SET email = NULL WHERE btrim(email, {_WS}) = ''"))
    op.execute(
        text(
            f"UPDATE users SET email = lower(btrim(email, {_WS})) "
            "WHERE email IS NOT NULL "
            f"AND email IS DISTINCT FROM lower(btrim(email, {_WS}))"
        )
    )
    op.create_index(
        "uq_users_email_lower",
        "users",
        [text(f"lower(btrim(email, {_WS}))")],
        unique=True,
        postgresql_where=text("email IS NOT NULL"),
    )

    op.execute(
        text(
            "UPDATE broadcasts "
            "SET status = 'INVALID' "
            "WHERE status = 'SCHEDULED' AND scheduled_content_snapshot IS NULL"
        )
    )
    op.create_index(
        "ix_broadcasts_scheduled_due",
        "broadcasts",
        ["scheduled_at", "id"],
        postgresql_where=sa.text("status = 'SCHEDULED' AND scheduled_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_broadcasts_scheduled_due", table_name="broadcasts")
    op.execute("DROP INDEX IF EXISTS uq_users_email_lower")
    op.create_index(
        "uq_users_email_lower",
        "users",
        [text(f"lower(btrim(email, {_PREV_BROKEN_WS}))")],
        unique=True,
        postgresql_where=text("email IS NOT NULL"),
    )
