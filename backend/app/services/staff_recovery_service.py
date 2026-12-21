"""Zero-SMTP single-use staff password recovery service (T3.1)."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import create_audit_log
from app.core.security import get_password_hash_async
from app.models.staff_recovery_token import StaffRecoveryToken
from app.models.user import User, UserRole
from app.services.auth_session_service import invalidate_credentials

RECOVERY_TOKEN_TTL_MINUTES = 15


def hash_recovery_token(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def is_staff_recovery_command(text: str) -> bool:
    normalized = text.strip().lower()
    return normalized == "/recover" or normalized.startswith("/recover ")


async def issue_recovery_token(
    db: AsyncSession,
    *,
    target_user_id: int,
    issued_by_admin_id: int,
    ttl_minutes: int = RECOVERY_TOKEN_TTL_MINUTES,
    now: datetime | None = None,
) -> tuple[str, StaffRecoveryToken]:
    current_now = now or datetime.now(timezone.utc)
    target = (
        await db.execute(select(User).where(User.id == target_user_id))
    ).scalar_one_or_none()
    if target is None or not target.is_active or target.role == UserRole.USER:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Staff user not found",
        )

    await db.execute(
        update(StaffRecoveryToken)
        .where(
            StaffRecoveryToken.user_id == target_user_id,
            StaffRecoveryToken.used_at.is_(None),
        )
        .values(used_at=current_now)
    )

    raw_token = secrets.token_urlsafe(32)
    record = StaffRecoveryToken(
        user_id=target_user_id,
        issued_by_admin_id=issued_by_admin_id,
        token_hash=hash_recovery_token(raw_token),
        expires_at=current_now + timedelta(minutes=ttl_minutes),
    )
    db.add(record)
    await create_audit_log(
        db,
        admin_id=issued_by_admin_id,
        action="staff_recovery_token_issued",
        resource_type="auth",
        resource_id=str(target_user_id),
        details={"ttl_minutes": ttl_minutes},
    )
    await db.commit()
    await db.refresh(record)
    return raw_token, record


async def consume_recovery_token(
    db: AsyncSession,
    *,
    raw_token: str,
    new_password: str,
    now: datetime | None = None,
) -> User:
    current_now = now or datetime.now(timezone.utc)
    token_hash = hash_recovery_token(raw_token)

    record = (
        await db.execute(
            select(StaffRecoveryToken).where(
                StaffRecoveryToken.token_hash == token_hash,
                StaffRecoveryToken.used_at.is_(None),
                StaffRecoveryToken.expires_at > current_now,
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ลิงก์หรือรหัสกู้คืนไม่ถูกต้องหรือหมดอายุแล้ว",
        )

    # Lock account before burning the token to keep the same User -> Token lock order.
    user = (
        await db.execute(
            select(User).where(User.id == record.user_id).with_for_update()
        )
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ลิงก์หรือรหัสกู้คืนไม่ถูกต้องหรือหมดอายุแล้ว",
        )

    claimed = await db.execute(
        update(StaffRecoveryToken)
        .where(
            StaffRecoveryToken.id == record.id,
            StaffRecoveryToken.used_at.is_(None),
            StaffRecoveryToken.expires_at > current_now,
        )
        .values(used_at=current_now)
        .returning(StaffRecoveryToken.id)
    )
    if claimed.scalar_one_or_none() is None:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ลิงก์หรือรหัสกู้คืนไม่ถูกต้องหรือหมดอายุแล้ว",
        )

    user.hashed_password = await get_password_hash_async(new_password)
    await invalidate_credentials(db, user.id)
    await create_audit_log(
        db,
        admin_id=user.id,
        action="staff_recovery_completed",
        resource_type="auth",
        resource_id=str(user.id),
        details={},
    )
    await db.commit()
    return user
