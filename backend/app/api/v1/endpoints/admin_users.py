"""User management endpoints for admin dashboard."""

import math
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import check_role_permission, get_current_admin, get_current_staff, require_permission
from app.core.audit import create_audit_log
from app.core.email import email_matches, normalize_email
from app.core.permissions import KEY_MANAGE_USERS
from app.core.pii_masking import mask_line_id
from app.core.query_utils import escape_ilike
from app.core.security import (
    assert_bcrypt_compatible,
    get_password_hash_async,
)
from app.db.session import get_db
from app.models.service_request import RequestStatus, ServiceRequest
from app.models.user import User, UserRole
from app.services.auth_session_service import invalidate_credentials
from app.services.super_admin_guard import ensure_active_super_admin
from app.services.user_identity_service import decrypt_user_line_id

router = APIRouter()


# ── Schemas ──────────────────────────────────────────────────────────


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: Optional[str] = None
    email: Optional[str] = None
    display_name: Optional[str] = None
    picture_url: Optional[str] = None
    role: UserRole
    is_active: bool
    line_user_id: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

class UserListResponse(BaseModel):
    users: List[UserOut]
    total: int
    page: int
    per_page: int
    total_pages: int


class UserStatsResponse(BaseModel):
    total: int
    active: int
    inactive: int
    super_admins: int
    admins: int
    agents: int
    users: int


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=8, max_length=72)
    display_name: str = Field(..., min_length=1, max_length=100)
    email: Optional[str] = None
    role: UserRole = UserRole.AGENT

    @field_validator("password")
    @classmethod
    def _check_password_bytes(cls, v: str) -> str:
        return assert_bcrypt_compatible(v)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: str | None) -> str | None:
        return normalize_email(v)


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None
    password: Optional[str] = Field(None, min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def _check_password_bytes(cls, v: Optional[str]) -> Optional[str]:
        return assert_bcrypt_compatible(v) if v is not None else v

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: str | None) -> str | None:
        return normalize_email(v)


class ResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def _check_password_bytes(cls, v: str) -> str:
        return assert_bcrypt_compatible(v)


class UserWorkload(BaseModel):
    id: int
    display_name: Optional[str] = None
    role: UserRole
    # Disabled accounts stay listed, because past work still shows their name.
    # The assign and transfer windows leave them out.
    is_active: bool
    # active_tasks = sum of all OPEN (non-terminal) states the user owns:
    #   PENDING + ACKNOWLEDGED + IN_PROGRESS + AWAITING_APPROVAL
    active_tasks: int
    # PENDING with this user as assignee but not yet acknowledged ("รอรับเรื่อง")
    awaiting_ack_tasks: int
    # ACKNOWLEDGED ("รอดำเนินการ" -- queued)
    acknowledged_tasks: int
    in_progress_tasks: int
    awaiting_approval_tasks: int
    # Legacy alias kept for backwards compat with older frontend code
    pending_tasks: int


# Role check lives in app.api.deps (canonical home shared with the
# access-request review queue) -- see check_role_permission.


# ── Endpoints ────────────────────────────────────────────────────────


@router.get("/stats", response_model=UserStatsResponse)
async def get_user_stats(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """Get user statistics grouped by role and status."""
    result = await db.execute(
        select(
            func.count(User.id).label("total"),
            func.count(User.id).filter(User.is_active.is_(True)).label("active"),
            func.count(User.id).filter(User.is_active.is_(False)).label("inactive"),
            func.count(User.id).filter(User.role == UserRole.SUPER_ADMIN).label("super_admins"),
            func.count(User.id).filter(User.role == UserRole.ADMIN).label("admins"),
            func.count(User.id).filter(User.role == UserRole.AGENT).label("agents"),
            func.count(User.id).filter(User.role == UserRole.USER).label("users"),
        )
    )
    row = result.one()
    return UserStatsResponse(
        total=row.total,
        active=row.active,
        inactive=row.inactive,
        super_admins=row.super_admins,
        admins=row.admins,
        agents=row.agents,
        users=row.users,
    )


@router.get("", response_model=UserListResponse)
async def list_users(
    role: Optional[UserRole] = None,
    search: Optional[str] = None,
    is_active: Optional[bool] = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """List users with pagination and filters."""
    query = select(User)
    count_query = select(func.count(User.id))

    filters = []
    if role:
        filters.append(User.role == role)
    if is_active is not None:
        filters.append(User.is_active == is_active)
    if search:
        escaped_search = escape_ilike(search)
        filters.append(
            or_(
                User.display_name.ilike(f"%{escaped_search}%", escape="\\"),
                User.username.ilike(f"%{escaped_search}%", escape="\\"),
                User.email.ilike(f"%{escaped_search}%", escape="\\"),
            )
        )

    if filters:
        query = query.where(and_(*filters))
        count_query = count_query.where(and_(*filters))

    # Total count
    total_result = await db.execute(count_query)
    total = total_result.scalar_one()
    total_pages = max(1, math.ceil(total / per_page))

    # Paginated results
    offset = (page - 1) * per_page
    query = query.order_by(User.created_at.desc()).offset(offset).limit(per_page)
    result = await db.execute(query)
    users = result.scalars().all()

    return UserListResponse(
        users=[
            UserOut(
                id=u.id,
                username=u.username,
                email=u.email,
                display_name=u.display_name,
                picture_url=u.picture_url,
                role=u.role,
                is_active=u.is_active,
                line_user_id=mask_line_id(
                    decrypt_user_line_id(u) if u.line_user_id_encrypted else None,
                    current_admin.role.value,
                ),
                created_at=u.created_at.isoformat() if u.created_at else None,
                updated_at=u.updated_at.isoformat() if u.updated_at else None,
            )
            for u in users
        ],
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get("/workload", response_model=List[UserWorkload])
async def list_user_workload(
    role: Optional[UserRole] = None,
    search: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    # Staff gate (AGENT/DIRECTOR/HEAD + admins), NOT admin-only: live-chat
    # operators need the operator roster to populate the transfer picker.
    # This endpoint is read-only and exposes no admin-only privilege beyond
    # the auth gate, so widening to staff does not escalate access.
    current_admin: User = Depends(get_current_staff),
):
    """List users with their current workload statistics (used by assignment UI)."""
    # Staff/assignees only — never return LINE customers (UserRole.USER) through
    # this endpoint. It is reachable by AGENT-level staff (transfer picker), and
    # customers are never operators or service-request assignees, so excluding
    # them server-side closes a broken-access-control gap regardless of caller.
    query = select(User).where(User.role != UserRole.USER)

    if role:
        query = query.where(User.role == role)
    if search:
        escaped_search = escape_ilike(search)
        query = query.where(
            or_(
                User.display_name.ilike(f"%{escaped_search}%", escape="\\"),
                User.username.ilike(f"%{escaped_search}%", escape="\\"),
            )
        )

    result = await db.execute(query)
    users = result.scalars().all()

    # Single GROUP BY query for all users' workload stats.
    # Counts each OPEN lifecycle state separately so the dashboard can
    # show the full breakdown (รอรับเรื่อง / รอดำเนินการ / กำลังดำเนินการ / รออนุมัติ).
    user_ids = [u.id for u in users]
    if user_ids:
        from sqlalchemy import case
        stats_query = (
            select(
                ServiceRequest.assigned_agent_id,
                func.count(case((ServiceRequest.status == RequestStatus.PENDING, 1))).label("awaiting_ack"),
                func.count(case((ServiceRequest.status == RequestStatus.ACKNOWLEDGED, 1))).label("acknowledged"),
                func.count(case((ServiceRequest.status == RequestStatus.IN_PROGRESS, 1))).label("in_progress"),
                func.count(case((ServiceRequest.status == RequestStatus.AWAITING_APPROVAL, 1))).label("awaiting_approval"),
            )
            .where(ServiceRequest.assigned_agent_id.in_(user_ids))
            .group_by(ServiceRequest.assigned_agent_id)
        )
        stats_result = await db.execute(stats_query)
        stats_map = {
            row.assigned_agent_id: (row.awaiting_ack, row.acknowledged, row.in_progress, row.awaiting_approval)
            for row in stats_result.all()
        }
    else:
        stats_map = {}

    user_workloads = []
    for user in users:
        awaiting_ack, acknowledged, in_progress, awaiting_approval = stats_map.get(user.id, (0, 0, 0, 0))
        active_tasks = awaiting_ack + acknowledged + in_progress + awaiting_approval
        user_workloads.append(
            UserWorkload(
                id=user.id,
                display_name=user.display_name or user.username,
                role=user.role,
                is_active=user.is_active,
                active_tasks=active_tasks,
                awaiting_ack_tasks=awaiting_ack,
                acknowledged_tasks=acknowledged,
                in_progress_tasks=in_progress,
                awaiting_approval_tasks=awaiting_approval,
                # Legacy alias mirrors awaiting_ack for older frontend
                pending_tasks=awaiting_ack,
            )
        )

    user_workloads.sort(key=lambda x: x.active_tasks)
    return user_workloads


@router.get("/{user_id}", response_model=UserOut)
async def get_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """Get user details by ID."""
    result = await db.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return UserOut(
        id=user.id,
        username=user.username,
        email=user.email,
        display_name=user.display_name,
        picture_url=user.picture_url,
        role=user.role,
        is_active=user.is_active,
        line_user_id=mask_line_id(
            decrypt_user_line_id(user) if user.line_user_id_encrypted else None,
            current_admin.role,
        ),
        created_at=user.created_at.isoformat() if user.created_at else None,
        updated_at=user.updated_at.isoformat() if user.updated_at else None,
    )


@router.post("", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_USERS)),
):
    """Create a new admin/agent user."""
    check_role_permission(current_admin, body.role)

    # Check username uniqueness
    existing = await db.execute(select(User).where(User.username == body.username))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already exists",
        )

    # Check email uniqueness (if provided)
    if body.email:
        existing_email = await db.execute(select(User).where(email_matches(User.email, body.email)))
        if existing_email.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email already exists",
            )

    user = User(
        username=body.username,
        hashed_password=await get_password_hash_async(body.password),
        display_name=body.display_name,
        email=body.email,
        role=body.role,
        is_active=True,
    )
    try:
        db.add(user)
        await db.flush()  # assign user.id before the audit row references it

        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="create_user",
            resource_type="user",
            resource_id=str(user.id),
            details={
                "username": user.username,
                "role": user.role.value if hasattr(user.role, "value") else str(user.role),
            },
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        detail = "Email already exists" if "email" in str(exc).lower() else "Username already exists"
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc
    await db.refresh(user)

    return UserOut(
        id=user.id,
        username=user.username,
        email=user.email,
        display_name=user.display_name,
        picture_url=user.picture_url,
        role=user.role,
        is_active=user.is_active,
        line_user_id=mask_line_id(
            decrypt_user_line_id(user) if user.line_user_id_encrypted else None,
            current_admin.role,
        ),
        created_at=user.created_at.isoformat() if user.created_at else None,
        updated_at=user.updated_at.isoformat() if user.updated_at else None,
    )


@router.put("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    body: UserUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_USERS)),
):
    """Update user details."""
    result = await db.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Cannot edit own role
    if body.role is not None and user.id == current_admin.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot change your own role",
        )

    # Profile-only PUTs (no `role` in the body) must still respect the
    # target's CURRENT role — otherwise an ADMIN could modify DIRECTOR/HEAD
    # accounts (display name, email, is_active) by omitting the role field.
    # Editing your own account is always allowed.
    if user.id != current_admin.id:
        check_role_permission(current_admin, user.role)

    # Check permission for target role changes
    if body.role is not None:
        check_role_permission(current_admin, body.role)

    if body.role is not None or body.is_active is not None:
        await ensure_active_super_admin(
            db,
            user.id,
            body.role if body.role is not None else user.role,
            body.is_active if body.is_active is not None else user.is_active,
        )

    # Snapshot prior values for the audit diff -- captured before mutation.
    prior_display_name = user.display_name
    prior_email = user.email
    prior_role = user.role
    prior_is_active = user.is_active

    email_supplied = "email" in body.model_fields_set

    # Apply updates
    if body.display_name is not None:
        user.display_name = body.display_name
    if email_supplied:
        if body.email:
            existing = await db.execute(
                select(User).where(email_matches(User.email, body.email), User.id != user_id)
            )
            if existing.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Email already exists",
                )
        user.email = body.email
    if body.role is not None:
        user.role = body.role
    if body.is_active is not None:
        # Cannot deactivate self
        if user.id == current_admin.id and body.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot deactivate your own account",
            )
        user.is_active = body.is_active
    if body.password is not None:
        if current_admin.role != UserRole.SUPER_ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only SUPER_ADMIN can change passwords via this endpoint",
            )
        user.hashed_password = await get_password_hash_async(body.password)
        await invalidate_credentials(db, user.id)

    # Field NAMES only (+ role/is_active old->new) -- never the password.
    changed_fields = []
    if body.display_name is not None and user.display_name != prior_display_name:
        changed_fields.append("display_name")
    if email_supplied and user.email != prior_email:
        changed_fields.append("email")
    if body.password is not None:
        changed_fields.append("password")

    audit_details = {"changed_fields": changed_fields}
    role_changed = body.role is not None and user.role != prior_role
    is_active_changed = body.is_active is not None and user.is_active != prior_is_active
    if role_changed:
        audit_details["role"] = {
            "old": prior_role.value if hasattr(prior_role, "value") else str(prior_role),
            "new": user.role.value if hasattr(user.role, "value") else str(user.role),
        }
    if is_active_changed:
        audit_details["is_active"] = {"old": prior_is_active, "new": user.is_active}

    try:
        # The audit helper flushes, so a concurrent email collision can surface
        # here rather than at commit; keep it inside the constraint handler so
        # it still maps to 409 (F13).
        if changed_fields or role_changed or is_active_changed:
            await create_audit_log(
                db=db,
                admin_id=current_admin.id,
                action="update_user",
                resource_type="user",
                resource_id=str(user.id),
                details=audit_details,
            )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        detail = "Email already exists" if "email" in str(exc).lower() else "Username already exists"
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc
    await db.refresh(user)

    return UserOut(
        id=user.id,
        username=user.username,
        email=user.email,
        display_name=user.display_name,
        picture_url=user.picture_url,
        role=user.role,
        is_active=user.is_active,
        line_user_id=mask_line_id(
            decrypt_user_line_id(user) if user.line_user_id_encrypted else None,
            current_admin.role,
        ),
        created_at=user.created_at.isoformat() if user.created_at else None,
        updated_at=user.updated_at.isoformat() if user.updated_at else None,
    )


@router.delete("/{user_id}")
async def delete_user(
    user_id: int,
    hard: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_USERS)),
):
    """Delete a user. Soft delete by default (set is_active=false). Use ?hard=true for hard delete."""
    result = await db.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Cannot delete self
    if user.id == current_admin.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot delete your own account",
        )

    # Check permission for the user's role
    check_role_permission(current_admin, user.role)

    await ensure_active_super_admin(db, user.id, UserRole.USER, False)

    # Capture before mutation -- the row (or its identity) may be gone/reset
    # by the time the response is built.
    username = user.username
    role_value = user.role.value if hasattr(user.role, "value") else str(user.role)

    try:
        if hard:
            await db.delete(user)
        else:
            user.is_active = False

        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="delete_user",
            resource_type="user",
            resource_id=str(user_id),
            details={"username": username, "role": role_value, "hard": hard},
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot hard-delete: user has related records; deactivate instead",
        )
    return {"detail": "User deleted successfully", "hard": hard}


@router.post("/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_USERS)),
):
    """Reset a user's password. SUPER_ADMIN only."""
    if current_admin.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only SUPER_ADMIN can reset passwords",
        )

    # Lock the account first so this path and the self-service reset both take
    # User -> PasswordResetToken in the same order (F18).
    result = await db.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.hashed_password = await get_password_hash_async(body.new_password)
    await invalidate_credentials(db, user.id)

    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="reset_password",
        resource_type="user",
        resource_id=str(user_id),
        details={"username": user.username},
    )
    await db.commit()

    return {"detail": "Password reset successfully"}
