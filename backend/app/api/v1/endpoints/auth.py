import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import NoReturn, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, get_current_user, get_db
from app.core.audit import create_audit_log
from app.core.config import settings
from app.core.cookie_auth import (
    CSRF_COOKIE,
    REFRESH_COOKIE,
    clear_auth_cookies,
    issue_csrf_token,
    set_auth_cookies,
)
from app.core.email import email_matches, normalize_email
from app.core.http_rate_limit import http_rate_limit
from app.core.rate_limiter import SlidingWindowLimiter
from app.core.redis_client import redis_client
from app.core.security import (
    SESSION_FAMILY_CLAIM,
    create_access_token,
    get_password_hash_async,
    verify_password_async,
    verify_token,
)
from app.models.access_request import AccessRequest, AccessRequestStatus
from app.models.password_reset_token import PasswordResetToken
from app.models.user import User, UserRole
from app.schemas.access_request import AccessRequestCreate
from app.schemas.auth import (
    AuthUserResponse,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LoginResponse,
    ResetPasswordConfirm,
    TokenResponse,
    WsTicketResponse,
)
from app.services.auth_session_service import (
    WS_TICKET_TTL_SECONDS,
    RotationOutcome,
    create_session_family,
    invalidate_credentials,
    mint_ws_ticket,
    revoke_family,
    rotate_refresh_session,
)
from app.services.booking_email import send_booking_email
from app.services.delivery_outcome import DeliveryOutcome, as_outcome

router = APIRouter()

logger = logging.getLogger(__name__)

# Roles allowed to authenticate into the admin console. DIRECTOR and HEAD were
# added 2026-05-04 alongside the request workflow split; they share ADMIN-level
# access and must be able to both log in and refresh their token. VIEWER is the
# read-only auditor: it must log in to use the allowed GET menus, but carries no
# write permission (enforced by the permission matrix, not by this list).
_ADMIN_AUTH_ROLES = [
    UserRole.SUPER_ADMIN,
    UserRole.ADMIN,
    UserRole.DIRECTOR,
    UserRole.HEAD,
    UserRole.AGENT,
    UserRole.VIEWER,
]

# Shared by /migrate-session and /ws-ticket. Backed by Redis (shared across
# workers) via a fixed-window counter, so the limit holds for the whole
# deployment rather than per instance; when Redis is unavailable it falls back
# to this in-process SlidingWindowLimiter (still limits, but per worker).
# Endpoints key their bucket with a per-route prefix so the two routes never
# share a bucket for the same user.
# POST /auth/login attempts per (IP+username) before 429 (M1 review fix).
# Settings-driven so the E2E workflow can raise the limit: its whole suite
# shares one client IP + the seeded admin username (~20 logins per run).
AUTH_RATE_LIMIT = settings.AUTH_LOGIN_RATE_LIMIT
AUTH_RATE_WINDOW = settings.AUTH_LOGIN_RATE_WINDOW
auth_rate_limiter = SlidingWindowLimiter(
    max_events=AUTH_RATE_LIMIT, window_seconds=AUTH_RATE_WINDOW
)


async def _auth_rate_limit_exceeded(key: str) -> bool:
    """True when `key` has exhausted its window and the request should 429.

    Tries the shared Redis bucket first; on Redis unavailability degrades to
    the in-process limiter above rather than failing open.
    """
    allowed = await redis_client.fixed_window_allow(
        f"ratelimit:auth:{key}",
        max_events=AUTH_RATE_LIMIT,
        window_seconds=AUTH_RATE_WINDOW,
    )
    if allowed is None:
        allowed = auth_rate_limiter.is_allowed(key)
    return not allowed

# Bearer-only credential extraction for /migrate-session -- deliberately NOT
# the mode-aware get_current_user dependency, so a cookie can never satisfy
# this endpoint (FR4: "accepts only Authorization: Bearer access-token auth").
_bearer_only = HTTPBearer(auto_error=False)


def _to_auth_user(user: User, *, csrf_token: Optional[str] = None) -> AuthUserResponse:
    return AuthUserResponse(
        id=user.id,
        username=user.username,
        role=user.role,
        display_name=user.display_name,
        csrf_token=csrf_token,
    )


def _mask_username(username: str) -> str:
    """Mask a username for audit `details` -- first 2 chars + ellipsis, never
    the full value (P0.3 fail-closed redaction philosophy)."""
    return (username or "")[:2] + "…"


async def _load_admin_user(
    db: AsyncSession, user_id: int, *, for_update: bool = False
) -> Optional[User]:
    stmt = select(User).where(
        User.id == user_id,
        User.role.in_(_ADMIN_AUTH_ROLES),
    )
    if for_update:
        # populate_existing: the caller may hold this row from before the lock.
        stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


_DUMMY_PASSWORD_HASH = "$2b$10$pqS9jurIH9EAmLQJsO/cp.4zuUlV4B8CnvhccIR7p.6TBpiY.o4c2"


async def _find_admin_by_identifier(
    db: AsyncSession, identifier: str, *, for_update: bool = False
) -> Optional[User]:
    """Find a console user by username OR email (case-insensitive)."""
    username_stmt = select(User).where(
        User.role.in_(_ADMIN_AUTH_ROLES),
        User.username == identifier,
    )
    if for_update:
        username_stmt = username_stmt.with_for_update(key_share=True)
    by_username = await db.execute(username_stmt)
    found = by_username.scalars().first()
    if found is not None:
        return found

    email = normalize_email(identifier)
    if email is None:
        return None
    email_stmt = select(User).where(
        User.role.in_(_ADMIN_AUTH_ROLES),
        email_matches(User.email, identifier),
    )
    if for_update:
        email_stmt = email_stmt.with_for_update(key_share=True)
    by_email = await db.execute(email_stmt)
    return by_email.scalars().first()


def _issue_access_token(user_id: int, family_id: str) -> str:
    """Access token tied to its session family, so logout ends it at once."""
    return create_access_token(
        subject=user_id,
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
        additional_claims={SESSION_FAMILY_CLAIM: family_id},
    )


async def _login_failed(db: AsyncSession, username_masked: str) -> NoReturn:
    """Audit + reject any failed login. Never reveals which check failed."""
    await create_audit_log(
        db,
        admin_id=None,
        action="login_failed",
        resource_type="auth",
        resource_id=None,
        details={"username_masked": username_masked},
    )
    await db.commit()
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid username or password",
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    payload: LoginRequest,
    response: Response,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> LoginResponse:
    username_masked = _mask_username(payload.username)

    # Throttle credential attempts BEFORE any DB/password work — /login was the
    # only auth route without a limiter (unlimited online password guessing).
    # Same limiter as migrate-session/ws-ticket (Redis bucket, in-process
    # fallback), keyed per client IP + username.
    if await _auth_rate_limit_exceeded(
        f"login:{request.client.host if request.client else 'unknown'}:{payload.username}"
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts, try again later",
        )

    user = await _find_admin_by_identifier(db, payload.username)
    if not user or not user.hashed_password:
        # F-010: without this the not-found path skipped bcrypt entirely, so
        # response time told an attacker whether the username exists. Verify
        # against a fixed dummy hash so both paths cost the same.
        await verify_password_async(payload.password, _DUMMY_PASSWORD_HASH)
        await _login_failed(db, username_masked)

    if not await verify_password_async(payload.password, user.hashed_password):
        await _login_failed(db, username_masked)

    if not user.is_active:
        await _login_failed(db, username_masked)

    refresh_token, family_id = await create_session_family(db, user.id)
    access_token = _issue_access_token(user.id, family_id)
    csrf_token = issue_csrf_token()
    set_auth_cookies(response, access=access_token, refresh=refresh_token, csrf=csrf_token)

    await create_audit_log(
        db,
        admin_id=user.id,
        action="login_success",
        resource_type="auth",
        resource_id=str(user.id),
        details={"username_masked": username_masked},
    )
    await db.commit()

    # Cookie-only: tokens live in HttpOnly cookies, never in the response body.
    return LoginResponse(
        access_token="",
        refresh_token="",
        token_type="bearer",
        csrf_token=csrf_token,
        user=_to_auth_user(user),
    )


# The first admin comes from seeding, so the form can never mint owners.
REQUESTABLE_ROLES = frozenset({UserRole.AGENT, UserRole.DIRECTOR, UserRole.HEAD})

RESET_TOKEN_TTL_MINUTES = 30


def _hash_reset_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@router.post("/request-access", status_code=status.HTTP_201_CREATED)
async def request_access(
    payload: AccessRequestCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """A request is not an account: nothing here can sign in."""
    ip = request.client.host if request.client else "unknown"
    if await _auth_rate_limit_exceeded(f"request-access:{ip}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="ส่งคำขอถี่เกินไป กรุณาลองใหม่ภายหลัง",
        )
    if payload.requested_role not in REQUESTABLE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="บทบาทนี้ต้องให้แอดมินสร้างให้โดยตรง",
        )
    req = AccessRequest(
        display_name=payload.display_name.strip(),
        username=payload.username.strip(),
        email=normalize_email(payload.email),
        phone_number=payload.phone_number.strip() if payload.phone_number else None,
        requested_role=payload.requested_role,
        reason=payload.reason.strip() if payload.reason else None,
        status=AccessRequestStatus.PENDING,
    )
    db.add(req)
    await create_audit_log(
        db,
        admin_id=None,
        action="access_requested",
        resource_type="access_request",
        resource_id=None,
        details={
            "username_masked": _mask_username(req.username),
            "role": req.requested_role.value,
        },
    )
    await db.commit()
    await db.refresh(req)
    return {"detail": "ส่งคำขอแล้ว รอแอดมินอนุมัติ", "request_id": req.id}


@router.post("/forgot-password")
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Email a one-time reset link. Always answers success, even when nothing
    matches, so the response never reveals whether an account exists."""
    ip = request.client.host if request.client else "unknown"
    if await _auth_rate_limit_exceeded(f"forgot-password:{ip}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="ส่งคำขอถี่เกินไป กรุณาลองใหม่ภายหลัง",
        )
    identifier = payload.username_or_email
    # Canonical lock order (User -> PasswordResetToken via FOR NO KEY UPDATE)
    # prevents deadlocks against concurrent reset_password / update_user / refresh.
    user = await _find_admin_by_identifier(db, identifier, for_update=True)
    email_task: tuple[str, str, str, int] | None = None
    if (
        user is not None
        and user.is_active
        and user.email
        and settings.PUBLIC_APP_URL
    ):
        now = datetime.now(timezone.utc)
        await db.execute(
            delete(PasswordResetToken).where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.expires_at < now,
            )
        )
        raw = secrets.token_urlsafe(32)
        expires = now + timedelta(minutes=RESET_TOKEN_TTL_MINUTES)
        db.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=_hash_reset_token(raw),
                expires_at=expires,
            )
        )
        link = f"{settings.PUBLIC_APP_URL.rstrip('/')}/reset-password?token={raw}"
        subject = "ตั้งรหัสผ่านใหม่"
        body = (
            f"สวัสดี {user.display_name or user.username}\n\n"
            "กดลิงก์นี้เพื่อตั้งรหัสผ่านใหม่ "
            f"(ใช้ได้ {RESET_TOKEN_TTL_MINUTES} นาที ใช้ได้ครั้งเดียว)\n"
            f"{link}\n\n"
            "ถ้าไม่ได้ขอเอง ไม่ต้องทำอะไร\n"
            "ข้อความนี้ส่งอัตโนมัติ กรุณาอย่าตอบกลับ"
        )
        await create_audit_log(
            db,
            admin_id=user.id,
            action="password_reset_requested",
            resource_type="auth",
            resource_id=str(user.id),
            details={"token_issued": True},
        )
        await db.commit()
        email_task = (user.email, subject, body, user.id)
    else:
        await create_audit_log(
            db,
            admin_id=None,
            action="password_reset_requested",
            resource_type="auth",
            resource_id=None,
            details={"username_masked": _mask_username(identifier)},
        )
        await db.commit()

    # Send email only AFTER token commit so an aborted transaction never emails a token.
    if email_task is not None:
        recipient_email, subject, body, target_user_id = email_task
        try:
            outcome = await send_booking_email(recipient_email, subject, body)
            if as_outcome(outcome) is not DeliveryOutcome.SENT:
                logger.error("password reset email failed for user_id=%s", target_user_id)
        except Exception as exc:
            logger.error(
                "password reset email raised for user_id=%s: %s",
                target_user_id,
                type(exc).__name__,
            )
    return {"detail": "ถ้ามีบัญชีที่ตรงกัน ระบบส่งลิงก์ไปทางอีเมลแล้ว"}


@router.post("/reset-password")
async def reset_password(
    payload: ResetPasswordConfirm,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Consume a reset token and set a new password. One generic error for
    every failure so tokens cannot be probed."""
    ip = request.client.host if request.client else "unknown"
    if await _auth_rate_limit_exceeded(f"reset-password:{ip}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="ส่งคำขอถี่เกินไป กรุณาลองใหม่ภายหลัง",
        )
    now = datetime.now(timezone.utc)
    token_hash = _hash_reset_token(payload.token)

    async def _fail_invalid() -> None:
        await db.rollback()
        await create_audit_log(
            db,
            admin_id=None,
            action="password_reset_failed",
            resource_type="auth",
            resource_id=None,
            details={},
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ลิงก์ไม่ถูกต้องหรือหมดอายุแล้ว",
        )

    record = (
        await db.execute(
            select(PasswordResetToken).where(
                PasswordResetToken.token_hash == token_hash,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > now,
            )
        )
    ).scalar_one_or_none()
    if record is None:
        await _fail_invalid()

    # Lock the account BEFORE claiming the token. The staff reset path locks
    # the user first as well, so both paths share the same
    # User -> PasswordResetToken order and cannot deadlock (F18).
    user = await _load_admin_user(db, record.user_id, for_update=True)
    if user is None or not user.is_active:
        await _fail_invalid()

    claimed = await db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.id == record.id,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > now,
        )
        .values(used_at=now)
    )
    if (claimed.rowcount or 0) == 0:
        await _fail_invalid()

    user.hashed_password = await get_password_hash_async(payload.new_password)
    await invalidate_credentials(db, user.id)
    await create_audit_log(
        db,
        admin_id=user.id,
        action="password_reset_completed",
        resource_type="auth",
        resource_id=str(user.id),
        details={},
    )
    await db.commit()
    return {"detail": "ตั้งรหัสผ่านใหม่แล้ว เข้าสู่ระบบได้เลย"}


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Let signed-in staff replace their own password. Every session ends, this
    one too, so whoever knew the old password is out."""
    if await _auth_rate_limit_exceeded(f"change-password:{current_user.id}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="ลองหลายครั้งเกินไป กรุณาลองใหม่ภายหลัง",
        )
    user = await _load_admin_user(db, current_user.id, for_update=True)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )

    # 400 and not 401: the browser answers a 401 by ending the session.
    if not user.hashed_password or not await verify_password_async(
        payload.current_password, user.hashed_password
    ):
        await create_audit_log(
            db,
            admin_id=user.id,
            action="password_change_failed",
            resource_type="auth",
            resource_id=str(user.id),
            details={},
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="รหัสผ่านปัจจุบันไม่ถูกต้อง",
        )
    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="รหัสผ่านใหม่ต้องไม่ซ้ำกับรหัสเดิม",
        )

    user.hashed_password = await get_password_hash_async(payload.new_password)
    await invalidate_credentials(db, user.id)
    await create_audit_log(
        db,
        admin_id=user.id,
        action="password_changed",
        resource_type="auth",
        resource_id=str(user.id),
        details={},
    )
    await db.commit()
    clear_auth_cookies(response)
    return {"detail": "เปลี่ยนรหัสผ่านแล้ว กรุณาเข้าสู่ระบบด้วยรหัสใหม่"}


class StaffRecoveryIssueRequest(BaseModel):
    user_id: int


class StaffRecoveryIssueResponse(BaseModel):
    token: str
    expires_at: datetime
    user_id: int


class StaffRecoveryConsumeRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)
    new_password: str = Field(..., min_length=8, max_length=200)


@router.post(
    "/staff-recovery/issue",
    response_model=StaffRecoveryIssueResponse,
    dependencies=[Depends(http_rate_limit("auth-reset-password"))],
)
async def staff_recovery_issue(
    payload: StaffRecoveryIssueRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
) -> StaffRecoveryIssueResponse:
    if current_admin.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super admin privileges required",
        )
    from app.services.staff_recovery_service import issue_recovery_token

    raw_token, record = await issue_recovery_token(
        db,
        target_user_id=payload.user_id,
        issued_by_admin_id=current_admin.id,
    )
    return StaffRecoveryIssueResponse(
        token=raw_token,
        expires_at=record.expires_at,
        user_id=record.user_id,
    )


@router.post(
    "/staff-recovery/consume",
    dependencies=[Depends(http_rate_limit("auth-reset-password"))],
)
async def staff_recovery_consume(
    payload: StaffRecoveryConsumeRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    from app.services.staff_recovery_service import consume_recovery_token

    await consume_recovery_token(
        db,
        raw_token=payload.token,
        new_password=payload.new_password,
    )
    return {"detail": "ตั้งรหัสผ่านใหม่แล้ว เข้าสู่ระบบได้เลย"}


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    refresh_token = request.cookies.get(REFRESH_COOKIE)

    if not refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing refresh token",
        )

    payload = verify_token(refresh_token)
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    subject = payload.get("sub")
    if not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    try:
        _ = int(subject)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    # Cookie-only refresh tokens are session-backed by construction: they are
    # issued exclusively by create_session_family and always carry a jti
    # claim. A token without jti cannot originate from this backend anymore.
    if not payload.get("jti"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    rotation = await rotate_refresh_session(db, payload)

    if rotation.outcome == RotationOutcome.REUSE_DETECTED:
        await create_audit_log(
            db,
            admin_id=rotation.user_id,
            action="refresh_reuse_detected",
            resource_type="auth",
            resource_id=str(rotation.user_id) if rotation.user_id else None,
            details={"family_id": rotation.family_id},
        )
        await db.commit()
        clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    if rotation.outcome == RotationOutcome.INVALID:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    user = await _load_admin_user(db, rotation.user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    access_token = _issue_access_token(user.id, rotation.family_id)
    csrf_token = issue_csrf_token()
    set_auth_cookies(
        response, access=access_token, refresh=rotation.refresh_token, csrf=csrf_token
    )

    await create_audit_log(
        db,
        admin_id=user.id,
        action="refresh_rotated",
        resource_type="auth",
        resource_id=str(user.id),
        details={"family_id": rotation.family_id},
    )
    await db.commit()

    # Cookie-only: rotated tokens live in the cookies, never in the body.
    return TokenResponse(
        access_token="",
        refresh_token="",
        token_type="bearer",
        csrf_token=csrf_token,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Clear auth cookies and revoke the presented session's family.

    No CSRF requirement (it only destroys state). Idempotent: a
    request with no refresh cookie still clears cookies and returns 204.

    Mutates the FastAPI-injected `response` in place and returns None --
    constructing and returning a brand-new `Response(...)` here would
    silently discard the Set-Cookie headers `clear_auth_cookies` sets below
    (FastAPI only carries over the injected response's headers when the
    endpoint does NOT return its own Response object).
    """
    refresh_cookie = request.cookies.get(REFRESH_COOKIE)
    family_id: Optional[str] = None
    admin_id: Optional[int] = None

    if refresh_cookie:
        payload = verify_token(refresh_cookie)
        if payload and payload.get("type") == "refresh" and payload.get("family"):
            family_id = payload.get("family")
            await revoke_family(db, family_id)
            subject = payload.get("sub")
            try:
                admin_id = int(subject) if subject else None
            except (TypeError, ValueError):
                admin_id = None

    clear_auth_cookies(response)

    await create_audit_log(
        db,
        admin_id=admin_id,
        action="logout",
        resource_type="auth",
        resource_id=str(admin_id) if admin_id else None,
        details={"family_id": family_id} if family_id else {},
    )
    await db.commit()

    response.status_code = status.HTTP_204_NO_CONTENT
    return None


@router.post("/migrate-session", response_model=TokenResponse)
async def migrate_session(
    response: Response,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_only),
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """Exchange a Bearer access token for a cookie session (FR4).

    Bearer-only by construction (see `_bearer_only` above) -- a cookie can
    never satisfy this endpoint's auth. This is the sole remaining Bearer
    surface in the app, kept deliberately for one-time migration of legacy
    localStorage tokens.
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = verify_token(credentials.credentials)
    # A legacy token never names a session family. One that does was copied from
    # a cookie, and trading it here would outlive that session's logout.
    if (
        not payload
        or payload.get("type") != "access"
        or payload.get(SESSION_FAMILY_CLAIM)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    subject = payload.get("sub")
    try:
        user_id = int(subject)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = await _load_admin_user(db, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if await _auth_rate_limit_exceeded(f"migrate:{user.id}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many session-migration attempts, try again later",
        )

    refresh_token, family_id = await create_session_family(db, user.id)
    csrf_token = issue_csrf_token()
    access_token = _issue_access_token(user.id, family_id)
    set_auth_cookies(response, access=access_token, refresh=refresh_token, csrf=csrf_token)

    await create_audit_log(
        db,
        admin_id=user.id,
        action="migrate_session",
        resource_type="auth",
        resource_id=str(user.id),
        details={"family_id": family_id},
    )
    await db.commit()

    # Cookie-only: tokens live in the cookies, never in the body.
    return TokenResponse(
        access_token="",
        refresh_token="",
        token_type="bearer",
        csrf_token=csrf_token,
    )


@router.post("/ws-ticket", response_model=WsTicketResponse)
async def issue_ws_ticket(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> WsTicketResponse:
    """Mint a single-use, short-lived WebSocket auth ticket (FR6).

    Cookie-authenticated via get_current_user. Rate-limited like
    migrate-session.
    """
    if await _auth_rate_limit_exceeded(f"ws-ticket:{current_user.id}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many ticket requests, try again later",
        )

    ticket = await mint_ws_ticket(db, current_user.id)

    await create_audit_log(
        db,
        admin_id=current_user.id,
        action="ws_ticket_mint",
        resource_type="auth",
        resource_id=str(current_user.id),
        details={},
    )
    await db.commit()

    return WsTicketResponse(ticket=ticket, expires_in=WS_TICKET_TTL_SECONDS)


@router.get("/me", response_model=AuthUserResponse)
async def me(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> AuthUserResponse:
    csrf_token: Optional[str] = None
    if getattr(request.state, "auth_token_source", None) == "cookie":
        csrf_token = request.cookies.get(CSRF_COOKIE)
    return _to_auth_user(current_user, csrf_token=csrf_token)
