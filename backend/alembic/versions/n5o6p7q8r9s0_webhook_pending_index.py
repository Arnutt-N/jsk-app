"""index the pending webhook receipts the recovery loop scans

Revision ID: n5o6p7q8r9s0
Revises: m4n5o6p7q8r9
Create Date: 2026-11-29

The recovery poll filters on ``inbound_applied_at IS NULL AND
inbound_error IS NULL`` and ``received_at``. A partial index aligned with that
predicate keeps the scan bounded as the receipt table grows (F19).
"""
from typing import Sequence, Union

from alembic import op

revision: str = "n5o6p7q8r9s0"
down_revision: Union[str, Sequence[str], None] = "m4n5o6p7q8r9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_webhook_events_pending "
        "ON webhook_events (received_at) "
        "WHERE inbound_applied_at IS NULL AND inbound_error IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_webhook_events_pending")
