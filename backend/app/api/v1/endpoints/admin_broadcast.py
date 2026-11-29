from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, require_permission
from app.core.audit import create_audit_log
from app.core.date_windows import InvertedRangeError, optional_range_utc
from app.core.permissions import KEY_MANAGE_BROADCAST
from app.db.session import get_db
from app.models.broadcast import Broadcast, BroadcastStatus, BroadcastType
from app.models.user import User
from app.services.broadcast_service import (
    BroadcastClaimConflict,
    BroadcastValidationError,
    broadcast_service,
)

router = APIRouter()


def _status_value(status_: BroadcastStatus) -> str:
    return status_.value if hasattr(status_, "value") else str(status_)


# ------------------------------------------------------------------ #
#  Schemas
# ------------------------------------------------------------------ #

class BroadcastCreate(BaseModel):
    title: str
    message_type: BroadcastType = BroadcastType.TEXT
    content: dict
    target_audience: str = "all"
    target_filter: Optional[dict] = None
    dry_run: bool = False
    operation_id: Optional[str] = None

    @field_validator("operation_id")
    @classmethod
    def _normalize_operation_id(cls, value: Optional[str]) -> Optional[str]:
        normalized = (value or "").strip()
        return normalized or None


class BroadcastDryRunResponse(BaseModel):
    dry_run: bool = True
    title: str
    message_type: str
    estimated_recipients: Optional[int] = None  # None = ผู้ติดตามทั้งหมด
    messages_valid: bool
    validation_error: Optional[str] = None


class BroadcastUpdate(BaseModel):
    title: Optional[str] = None
    message_type: Optional[BroadcastType] = None
    content: Optional[dict] = None
    target_audience: Optional[str] = None
    target_filter: Optional[dict] = None


class BroadcastResponse(BaseModel):
    id: int
    title: str
    message_type: str
    content: dict
    target_audience: str
    target_filter: Optional[dict] = None
    scheduled_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    status: str
    total_recipients: int
    success_count: int
    failure_count: int
    created_by: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class BroadcastListItem(BaseModel):
    """List projection: the view never reads content or the audience filter."""

    id: int
    title: str
    message_type: str
    target_audience: str
    scheduled_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    status: str
    total_recipients: int
    success_count: int
    failure_count: int
    created_by: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class BroadcastListResponse(BaseModel):
    items: List[BroadcastListItem]
    total: int
    skip: int
    limit: int


class ScheduleRequest(BaseModel):
    scheduled_at: datetime


class ReconcileRequest(BaseModel):
    outcome: str


class BroadcastStatsResponse(BaseModel):
    total: int
    draft: int
    scheduled: int
    completed: int
    failed: int


# ------------------------------------------------------------------ #
#  Endpoints
# ------------------------------------------------------------------ #

@router.get("/stats", response_model=BroadcastStatsResponse)
async def get_broadcast_stats(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    stats = await broadcast_service.get_broadcast_stats(db)
    return stats


@router.get("", response_model=BroadcastListResponse)
async def list_broadcasts(
    status: Optional[str] = Query(None),
    start_date: date | None = Query(None, description="Filter broadcasts created on or after this date (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="Filter broadcasts created on or before this date (YYYY-MM-DD)"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    try:
        start_dt, end_dt = optional_range_utc(start_date, end_date)
    except InvertedRangeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items, total = await broadcast_service.list_broadcasts(
        db, status=status, skip=skip, limit=limit, start_dt=start_dt, end_dt=end_dt,
    )
    return BroadcastListResponse(
        items=[BroadcastListItem.model_validate(b) for b in items],
        total=total,
        skip=skip,
        limit=limit,
    )


async def _find_by_operation_id(db: AsyncSession, operation_id: str) -> Optional[Broadcast]:
    result = await db.execute(
        select(Broadcast).where(Broadcast.operation_id == operation_id)
    )
    return result.scalars().first()


def _replay_broadcast(broadcast: Broadcast, payload: BroadcastCreate, admin_id: int) -> Broadcast:
    if broadcast.created_by != admin_id:
        raise HTTPException(status_code=409, detail="BROADCAST_OPERATION_CONFLICT: owner mismatch")
    same_payload = (
        broadcast.title == payload.title
        and broadcast.message_type == payload.message_type
        and broadcast.content == payload.content
        and broadcast.target_audience == payload.target_audience
        and (broadcast.target_filter or {}) == (payload.target_filter or {})
    )
    if not same_payload:
        raise HTTPException(status_code=409, detail="BROADCAST_OPERATION_CONFLICT: payload mismatch")
    return broadcast


@router.post("", response_model=BroadcastResponse, status_code=201)
async def create_broadcast(
    payload: BroadcastCreate,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    if payload.dry_run:
        validation_error = None
        messages = []
        try:
            messages = await broadcast_service.validate_draft_payload(
                db,
                title=payload.title,
                message_type=payload.message_type,
                content=payload.content,
            )
        except BroadcastValidationError as exc:
            validation_error = str(exc)
        estimated = None
        if payload.target_audience != "all":
            estimated = len((payload.target_filter or {}).get("user_ids", []))
        # JSONResponse directly: bypasses response_model=BroadcastResponse/201
        # declared on this route's decorator.
        return JSONResponse(
            status_code=200,
            content=BroadcastDryRunResponse(
                dry_run=True,
                title=payload.title,
                message_type=payload.message_type.value,
                estimated_recipients=estimated,
                messages_valid=bool(messages) and validation_error is None,
                validation_error=validation_error,
            ).model_dump(mode="json"),
        )

    replayed = False
    if payload.operation_id:
        existing = await _find_by_operation_id(db, payload.operation_id)
        if existing is not None:
            return BroadcastResponse.model_validate(_replay_broadcast(existing, payload, current_admin.id))

    try:
        await broadcast_service.validate_draft_payload(
            db,
            title=payload.title,
            message_type=payload.message_type,
            content=payload.content,
        )
    except BroadcastValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # NOTE: broadcast_service commits internally (shared service, out of this
    # PRD's touch scope) -- the audit row below is a second, immediately-
    # following commit rather than one shared transaction. See
    # p0.3-audit-coverage.prd.md for the accepted deviation.
    try:
        broadcast = await broadcast_service.create_broadcast(
            db,
            title=payload.title,
            message_type=payload.message_type,
            content=payload.content,
            target_audience=payload.target_audience,
            target_filter=payload.target_filter,
            created_by=current_admin.id,
            operation_id=payload.operation_id,
        )
    except IntegrityError:
        await db.rollback()
        if not payload.operation_id:
            raise
        winner = await _find_by_operation_id(db, payload.operation_id)
        if winner is None:
            raise
        broadcast = _replay_broadcast(winner, payload, current_admin.id)
        replayed = True

    if not replayed:
        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="create_broadcast",
            resource_type="broadcast",
            resource_id=str(broadcast.id),
            details={"title": broadcast.title, "status": _status_value(broadcast.status)},
        )
    await db.commit()

    return BroadcastResponse.model_validate(broadcast)


@router.get("/stale-sending", response_model=BroadcastListResponse)
async def list_stale_sending(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    items, total = await broadcast_service.get_stale_sending_page(db, skip=skip, limit=limit)
    return BroadcastListResponse(
        items=[BroadcastListItem.model_validate(b) for b in items],
        total=total,
        skip=skip,
        limit=limit,
    )


@router.get("/{broadcast_id}", response_model=BroadcastResponse)
async def get_broadcast(
    broadcast_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    return BroadcastResponse.model_validate(broadcast)


@router.put("/{broadcast_id}", response_model=BroadcastResponse)
async def update_broadcast(
    broadcast_id: int,
    payload: BroadcastUpdate,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    if broadcast.status != BroadcastStatus.DRAFT:
        raise HTTPException(status_code=400, detail="Can only update drafts")

    update_data = payload.model_dump(exclude_unset=True)
    if "message_type" in update_data or "content" in update_data or "title" in update_data:
        try:
            await broadcast_service.validate_draft_payload(
                db,
                title=update_data.get("title", broadcast.title),
                message_type=update_data.get("message_type", broadcast.message_type),
                content=update_data.get("content", broadcast.content),
            )
        except BroadcastValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        broadcast = await broadcast_service.update_broadcast(db, broadcast, **update_data)
    except BroadcastClaimConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return BroadcastResponse.model_validate(broadcast)


@router.delete("/{broadcast_id}", status_code=204)
async def delete_broadcast(
    broadcast_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    if broadcast.status not in (BroadcastStatus.DRAFT, BroadcastStatus.CANCELLED):
        raise HTTPException(status_code=400, detail="Can only delete drafts or cancelled broadcasts")
    try:
        await broadcast_service.delete_broadcast(db, broadcast)
    except BroadcastClaimConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


@router.post("/{broadcast_id}/send", response_model=BroadcastResponse)
async def send_broadcast(
    broadcast_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    try:
        broadcast = await broadcast_service.send_broadcast(db, broadcast)
    except BroadcastClaimConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except BroadcastValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # Record the resulting status transition regardless of outcome (helps
    # troubleshoot failed sends), then still surface the 502 to the caller.
    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="send_broadcast",
        resource_type="broadcast",
        resource_id=str(broadcast.id),
        details={"title": broadcast.title, "status": _status_value(broadcast.status)},
    )
    await db.commit()

    if broadcast.status == BroadcastStatus.FAILED:
        raise HTTPException(
            status_code=502,
            detail="Broadcast failed to send. Check server logs for details.",
        )
    return BroadcastResponse.model_validate(broadcast)


@router.post("/{broadcast_id}/schedule", response_model=BroadcastResponse)
async def schedule_broadcast(
    broadcast_id: int,
    payload: ScheduleRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    try:
        broadcast = await broadcast_service.schedule_broadcast(db, broadcast, payload.scheduled_at)
    except BroadcastClaimConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="schedule_broadcast",
        resource_type="broadcast",
        resource_id=str(broadcast.id),
        details={
            "title": broadcast.title,
            "status": _status_value(broadcast.status),
            "scheduled_at": broadcast.scheduled_at.isoformat() if broadcast.scheduled_at else None,
        },
    )
    await db.commit()

    return BroadcastResponse.model_validate(broadcast)


@router.post("/{broadcast_id}/resolve", response_model=BroadcastResponse)
async def resolve_stale_sending(
    broadcast_id: int,
    payload: ReconcileRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    try:
        broadcast = await broadcast_service.reconcile_stale_sending(
            db, broadcast, payload.outcome
        )
    except BroadcastClaimConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="resolve_stale_broadcast",
        resource_type="broadcast",
        resource_id=str(broadcast.id),
        details={"outcome": payload.outcome, "status": _status_value(broadcast.status)},
    )
    await db.commit()
    return BroadcastResponse.model_validate(broadcast)


@router.post("/{broadcast_id}/cancel", response_model=BroadcastResponse)
async def cancel_broadcast(
    broadcast_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_MANAGE_BROADCAST)),
):
    broadcast = await broadcast_service.get_broadcast(db, broadcast_id)
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    try:
        broadcast = await broadcast_service.cancel_broadcast(db, broadcast)
    except BroadcastClaimConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="cancel_broadcast",
        resource_type="broadcast",
        resource_id=str(broadcast.id),
        details={"title": broadcast.title, "status": _status_value(broadcast.status)},
    )
    await db.commit()

    return BroadcastResponse.model_validate(broadcast)
