"""let agents close and reject their requests, and heads reopen them

Revision ID: 20270102_01_request_step_perms
Revises: 20270101_02_booking_user_idx
Create Date: 2027-01-02

Owner decision 2027-01-02. The rows match DEFAULT_POLICY in app.core.permissions.
Reopening is changed only where it still has its old default, so a choice made
in Settings stays.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "20270102_01_request_step_perms"
down_revision: Union[str, Sequence[str], None] = "20270101_02_booking_user_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD = '["SUPER_ADMIN", "ADMIN"]'
_SUPERVISORS = '["SUPER_ADMIN", "ADMIN", "DIRECTOR", "HEAD"]'
_ALL_STAFF = '["SUPER_ADMIN", "ADMIN", "DIRECTOR", "HEAD", "AGENT"]'


def _set_reopen(before: str, after: str, description: str) -> None:
    op.execute(
        f"""
        UPDATE permission_settings
        SET allowed_roles = CASE
                WHEN allowed_roles @> '{before}'::jsonb AND allowed_roles <@ '{before}'::jsonb
                THEN '{after}'::jsonb
                ELSE allowed_roles
            END,
            description = '{description}'
        WHERE key = 'revert_approval'
        """
    )


def upgrade() -> None:
    op.execute(
        f"""
        INSERT INTO permission_settings (key, allowed_roles, description)
        VALUES
            ('complete_request', '{_ALL_STAFF}'::jsonb, 'ปิดคำร้อง (เสร็จสิ้น)'),
            ('reject_request', '{_ALL_STAFF}'::jsonb, 'ปฏิเสธคำร้อง')
        ON CONFLICT (key) DO NOTHING
        """
    )
    _set_reopen(_OLD, _SUPERVISORS, "เปิดคำร้องที่ปิดหรือปฏิเสธแล้วขึ้นมาใหม่")


def downgrade() -> None:
    _set_reopen(_SUPERVISORS, _OLD, "ยกเลิกการอนุมัติ")
    op.execute("DELETE FROM permission_settings WHERE key IN ('complete_request', 'reject_request')")
