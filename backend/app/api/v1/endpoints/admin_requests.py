import enum
import uuid
from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_admin,
    get_current_manager_or_viewer,
    get_current_request_worker,
    get_current_request_worker_or_viewer,
)
from app.core.audit import create_audit_log
from app.core.date_windows import bangkok_today_start_utc, day_bounds_utc
from app.core.permissions import (
    KEY_COMPLETE_REQUEST,
    KEY_REJECT_REQUEST,
    can,
    can_assign,
    can_edit_request_details,
    can_revert_approval,
    can_self_assign,
    can_work_on_requests,
    works_only_on_own_requests,
)
from app.core.pii_masking import mask_viewer_contacts, viewer_search_columns
from app.core.query_utils import escape_ilike
from app.core.request_workflow import CLOSED_STATUSES, describe_invalid_transition, requires_override
from app.db.session import get_db
from app.models.audit_log import AuditLog
from app.models.media_file import MediaFile
from app.models.request_comment import RequestComment
from app.models.service_request import RequestPriority, RequestStatus, ServiceRequest
from app.models.user import User
from app.schemas.service_request_liff import (
    RequestCommentCreate,
    RequestCommentResponse,
    RequestOutcome,
    ServiceRequestDetailResponse,
    ServiceRequestResponse,
)

router = APIRouter()


class RequestStats(BaseModel):
    total: int
    pending: int            # PENDING (no assignee) -- "รอมอบหมาย"
    awaiting_ack: int       # PENDING (with assignee) -- "รอรับเรื่อง"
    acknowledged: int       # ACKNOWLEDGED -- "รอดำเนินการ"
    in_progress: int        # IN_PROGRESS -- "กำลังดำเนินการ"
    awaiting_approval: int  # AWAITING_APPROVAL -- "รออนุมัติ"
    completed: int          # COMPLETED -- "เสร็จสิ้น"
    rejected: int           # REJECTED -- "ปฏิเสธ"
    today: int              # created today (any status) -- "เข้ามาวันนี้"

class StatusUpdate(BaseModel):
    status: RequestStatus
    assigned_agent_id: int | None = None


async def _load_request_for(
    db: AsyncSession, request_id: int, current_admin: User, *, for_update: bool = False
) -> ServiceRequest:
    """The request, or 404; 403 when an agent asks for one assigned to somebody else.

    `for_update` locks the row, so that the checks made on it still hold when
    the edit is saved.
    """
    query = select(ServiceRequest).where(ServiceRequest.id == request_id)
    result = await db.execute(query.with_for_update() if for_update else query)
    request = result.scalar_one_or_none()
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")
    if (
        works_only_on_own_requests(current_admin.role)
        and request.assigned_agent_id != current_admin.id
    ):
        raise HTTPException(status_code=403, detail="คำร้องนี้ไม่ได้มอบหมายให้คุณ")
    return request


async def _require_assignable(db: AsyncSession, user_id: int) -> None:
    """Refuse an account that could not open the request it would be given."""
    agent = await db.get(User, user_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Assigned agent not found")
    if not agent.is_active or not can_work_on_requests(agent.role):
        raise HTTPException(
            status_code=422,
            detail="มอบหมายให้บัญชีนี้ไม่ได้ เพราะบัญชีถูกปิดหรือไม่มีสิทธิ์ทำงานกับคำร้อง",
        )


async def _audit_assignment(
    db: AsyncSession,
    current_admin: User,
    request_id: int,
    from_agent_id: int | None,
    to_agent_id: int,
) -> None:
    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="assign",
        resource_type="service_request",
        resource_id=str(request_id),
        details={"from_agent_id": from_agent_id, "to_agent_id": to_agent_id},
    )


# ---------------------------------------------------------------------------
# แหล่งที่มาของคำร้อง
# ---------------------------------------------------------------------------
class RequestSource(str, enum.Enum):
    LIFF = "LIFF"
    ADMIN = "ADMIN"
    PHONE = "PHONE"
    PAPER = "PAPER"
    WALK_IN = "WALK_IN"


class AdminRequestCreate(BaseModel):
    """Schema สำหรับสร้างคำร้องโดยแอดมิน"""
    # ข้อมูลผู้ร้อง
    prefix: str | None = Field(None, max_length=20)
    firstname: str | None = Field(None, max_length=100)
    lastname: str | None = Field(None, max_length=100)
    phone_number: str | None = Field(None, max_length=20)
    email: str | None = Field(None, max_length=254)

    # ที่อยู่ / หน่วยงาน
    agency: str | None = Field(None, max_length=200)
    province: str | None = Field(None, max_length=100)
    district: str | None = Field(None, max_length=100)
    sub_district: str | None = Field(None, max_length=100)

    # หัวข้อ
    topic_category: str | None = Field(None, max_length=100)
    topic_subcategory: str | None = Field(None, max_length=100)
    description: str | None = Field(None, max_length=5000)

    # ไฟล์แนบ (UUID strings ของ MediaFile)
    attachment_ids: list[str] | None = None

    # แหล่งที่มาและลำดับความสำคัญ
    source: RequestSource = RequestSource.ADMIN
    priority: RequestPriority = RequestPriority.MEDIUM

    # มอบหมายให้เจ้าหน้าที่ (ถ้ามี)
    assigned_agent_id: int | None = None


@router.post("", response_model=ServiceRequestResponse)
async def create_request(
    body: AdminRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    """สร้างคำร้องใหม่โดยแอดมิน (รองรับหลายช่องทาง)"""
    if body.assigned_agent_id is not None:
        await _require_assignable(db, body.assigned_agent_id)

    # สร้าง attachments JSONB จาก attachment_ids
    attachments: list[dict] = []
    if body.attachment_ids:
        for aid in body.attachment_ids:
            try:
                media_uuid = uuid.UUID(aid)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid attachment UUID: {aid}",
                )
            result = await db.execute(
                select(MediaFile).where(MediaFile.id == media_uuid)
            )
            media = result.scalar_one_or_none()
            if not media:
                raise HTTPException(
                    status_code=400,
                    detail=f"Attachment not found: {aid}",
                )
            attachments.append({
                "id": str(media.id),
                "filename": media.filename,
                "mime_type": media.mime_type,
                "url": f"/api/v1/media/{media.id}",
            })

    # สร้าง requester_name จาก prefix + firstname + lastname
    name_parts = [p for p in [body.prefix, body.firstname, body.lastname] if p]
    requester_name = " ".join(name_parts) if name_parts else None

    request = ServiceRequest(
        source=body.source.value,
        prefix=body.prefix,
        firstname=body.firstname,
        lastname=body.lastname,
        requester_name=requester_name,
        phone_number=body.phone_number,
        email=body.email,
        agency=body.agency,
        province=body.province,
        district=body.district,
        sub_district=body.sub_district,
        topic_category=body.topic_category,
        topic_subcategory=body.topic_subcategory,
        description=body.description,
        attachments=attachments if attachments else None,
        status=RequestStatus.PENDING,
        priority=body.priority,
        assigned_agent_id=body.assigned_agent_id,
        assigned_by_id=int(current_admin.id) if body.assigned_agent_id else None,
    )

    db.add(request)
    if body.assigned_agent_id is not None:
        await db.flush()
        await _audit_assignment(db, current_admin, request.id, None, body.assigned_agent_id)
    await db.commit()
    await db.refresh(request)
    return request


@router.get("/stats", response_model=RequestStats)
async def get_request_stats(db: AsyncSession = Depends(get_db), current_admin: User = Depends(get_current_manager_or_viewer)):
    """Get summary statistics for admin dashboard.

    Splits PENDING into two display buckets based on assignment:
      - pending:      PENDING + no assignee (or status is NULL legacy rows)
      - awaiting_ack: PENDING + has assignee (assigned but not yet acknowledged)
    """
    pending_no_assignee = (
        (ServiceRequest.status == RequestStatus.PENDING) | (ServiceRequest.status.is_(None))
    ) & (ServiceRequest.assigned_agent_id.is_(None))
    pending_with_assignee = (
        (ServiceRequest.status == RequestStatus.PENDING) & (ServiceRequest.assigned_agent_id.isnot(None))
    )

    today_start = bangkok_today_start_utc()

    query = select(
        func.count(ServiceRequest.id).label("total"),
        func.count(ServiceRequest.id).filter(pending_no_assignee).label("pending"),
        func.count(ServiceRequest.id).filter(pending_with_assignee).label("awaiting_ack"),
        func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.ACKNOWLEDGED).label("acknowledged"),
        func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.IN_PROGRESS).label("in_progress"),
        func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.AWAITING_APPROVAL).label("awaiting_approval"),
        func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.COMPLETED).label("completed"),
        func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.REJECTED).label("rejected"),
        func.count(ServiceRequest.id).filter(ServiceRequest.created_at >= today_start).label("today"),
    )
    result = await db.execute(query)
    row = result.one()
    return RequestStats(**row._asdict())

class MonthlyStats(BaseModel):
    month: str
    count: int

@router.get("/stats/monthly", response_model=list[MonthlyStats])
async def get_monthly_stats(db: AsyncSession = Depends(get_db), current_admin: User = Depends(get_current_manager_or_viewer)):
    """Request counts for the last 12 Bangkok calendar months, gaps as zero."""
    from app.core.date_windows import BANGKOK

    now_bkk = datetime.now(BANGKOK)
    # The 12 months the chart shows, oldest to newest.
    year, month = now_bkk.year, now_bkk.month
    month_keys: list[str] = []
    for _ in range(12):
        month_keys.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    month_keys.reverse()

    start_year, start_month = int(month_keys[0][:4]), int(month_keys[0][5:])
    start_utc = datetime(start_year, start_month, 1, tzinfo=BANGKOK).astimezone(UTC)
    end_year, end_month = now_bkk.year, now_bkk.month + 1
    if end_month == 13:
        end_year, end_month = end_year + 1, 1
    end_utc = datetime(end_year, end_month, 1, tzinfo=BANGKOK).astimezone(UTC)

    month_expr = func.to_char(
        func.timezone("Asia/Bangkok", ServiceRequest.created_at), "YYYY-MM"
    )
    query = (
        select(
            month_expr.label("month"),
            func.count(ServiceRequest.id).label("count"),
        )
        # Bound the grouped input so an old sparse month cannot crowd out a
        # recent one, and so the partial index on created_at is usable (F24).
        .where(ServiceRequest.created_at >= start_utc, ServiceRequest.created_at < end_utc)
        .group_by(month_expr)
    )

    result = await db.execute(query)
    counts = {row.month: row.count for row in result.all()}
    return [MonthlyStats(month=key, count=counts.get(key, 0)) for key in month_keys]

class WorkloadStats(BaseModel):
    agent_name: str
    awaiting_ack_count: int        # PENDING + assignee == this agent ("รอรับเรื่อง")
    acknowledged_count: int        # ACKNOWLEDGED ("รอดำเนินการ")
    in_progress_count: int         # IN_PROGRESS ("กำลังดำเนินการ")
    awaiting_approval_count: int   # AWAITING_APPROVAL ("รออนุมัติ")

@router.get("/stats/workload", response_model=list[WorkloadStats])
async def get_workload_stats(db: AsyncSession = Depends(get_db), current_admin: User = Depends(get_current_manager_or_viewer)):
    """Get workload distribution across agents.

    Counts only OPEN states the agent is responsible for (PENDING with
    assignee, ACKNOWLEDGED, IN_PROGRESS, AWAITING_APPROVAL). COMPLETED
    and REJECTED are excluded -- they are no longer the agent's load.
    """
    query = (
        select(
            User.display_name.label("agent_name"),
            func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.PENDING).label("awaiting_ack_count"),
            func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.ACKNOWLEDGED).label("acknowledged_count"),
            func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.IN_PROGRESS).label("in_progress_count"),
            func.count(ServiceRequest.id).filter(ServiceRequest.status == RequestStatus.AWAITING_APPROVAL).label("awaiting_approval_count"),
        )
        .join(User, ServiceRequest.assigned_agent_id == User.id)
        .group_by(User.display_name)
    )
    result = await db.execute(query)
    return [WorkloadStats(**row._asdict()) for row in result.all()]

class PerformanceStats(BaseModel):
    avg_cycle_time_days: float
    on_time_percentage: float

@router.get("/stats/performance", response_model=PerformanceStats)
async def get_performance_stats(db: AsyncSession = Depends(get_db), current_admin: User = Depends(get_current_manager_or_viewer)):
    """Analyze agent performance."""
    # Simplified calculation for cycle time
    cycle_time_query = select(
        func.avg(
            func.extract('epoch', ServiceRequest.completed_at - ServiceRequest.created_at) / 86400
        ).label("avg_cycle_time_days")
    ).where(ServiceRequest.status == RequestStatus.COMPLETED)
    
    on_time_query = select(
        func.count(ServiceRequest.id).filter(ServiceRequest.completed_at <= ServiceRequest.due_date).label("on_time_count"),
        func.count(ServiceRequest.id).label("total_completed")
    ).where(ServiceRequest.status == RequestStatus.COMPLETED, ServiceRequest.due_date.isnot(None))

    ct_result = await db.execute(cycle_time_query)
    ot_result = await db.execute(on_time_query)
    
    ct_row = ct_result.one()
    ot_row = ot_result.one()
    
    avg_ct = ct_row.avg_cycle_time_days or 0.0
    ot_percent = (ot_row.on_time_count / ot_row.total_completed * 100) if ot_row.total_completed else 100.0
    
    return PerformanceStats(avg_cycle_time_days=round(avg_ct, 2), on_time_percentage=round(ot_percent, 1))


@router.get("", response_model=list[ServiceRequestResponse])
async def list_requests(
    status: RequestStatus | None = None,
    category: str | None = None,
    search: str | None = Query(None, description="Search by name or description; phone for staff roles"),
    start_date: date | None = Query(None, description="Filter requests created on or after this date (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="Filter requests created on or before this date (YYYY-MM-DD)"),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_request_worker_or_viewer)
):
    """List service requests with filtering and search; an agent gets only their own."""
    if start_date and end_date and start_date > end_date:
        raise HTTPException(status_code=400, detail="start_date must not be after end_date")

    # Use join to get assignee name
    query = (
        select(ServiceRequest, User.display_name.label("assignee_name"))
        .outerjoin(User, ServiceRequest.assigned_agent_id == User.id)
        .order_by(ServiceRequest.created_at.desc())
        .offset(skip)
        .limit(limit)
    )

    if works_only_on_own_requests(current_admin.role):
        query = query.where(ServiceRequest.assigned_agent_id == current_admin.id)
    if status:
        query = query.where(ServiceRequest.status == status)
    if category:
        query = query.where(ServiceRequest.topic_category == category)
    
    # F-034: one definition of "a Bangkok calendar day", shared with the audit
    # log and report endpoints. `day_bounds_utc` is applied per bound rather
    # than through `resolve_range`, because this endpoint treats each date as
    # optional independently (a lone end_date is an upper cap with no lower
    # bound) — `resolve_range` fills the missing side, which would quietly
    # invent a bound the caller never asked for.
    if start_date:
        start_dt, _ = day_bounds_utc(start_date)
        query = query.where(ServiceRequest.created_at >= start_dt)
    if end_date:
        _, end_dt = day_bounds_utc(end_date)
        query = query.where(ServiceRequest.created_at < end_dt)
    
    if search:
        escaped = escape_ilike(search)
        columns = viewer_search_columns(
            (ServiceRequest.firstname, ServiceRequest.lastname,
             ServiceRequest.phone_number, ServiceRequest.description),
            current_admin.role,
        )
        query = query.where(
            or_(*(c.ilike(f"%{escaped}%", escape="\\") for c in columns))
        )
        
    result = await db.execute(query)
    
    # Manually construct response to include assignee_name
    requests = []
    for req, assignee_name in result.all():
        req_dict = ServiceRequestResponse.model_validate(req).model_dump()
        req_dict['assignee_name'] = assignee_name
        requests.append(mask_viewer_contacts(req_dict, current_admin.role))
        
    return requests


async def _load_outcome(db: AsyncSession, request: ServiceRequest) -> RequestOutcome | None:
    """The last time the request was closed or rejected, read from the audit log.

    None while the request is open, and for one closed before the log existed.
    """
    if request.status not in CLOSED_STATUSES:
        return None
    row = (await db.execute(
        select(
            func.coalesce(User.display_name, User.username),
            AuditLog.created_at,
            AuditLog.details["reason"].astext,
        )
        .select_from(AuditLog)
        .outerjoin(User, User.id == AuditLog.admin_id)
        .where(
            AuditLog.resource_type == "service_request",
            AuditLog.resource_id == str(request.id),
            AuditLog.details["to_status"].astext == request.status.value,
        )
        .order_by(AuditLog.id.desc())
        .limit(1)
    )).first()
    if row is None:
        return None
    by_name, at, reason = row
    return RequestOutcome(by_name=by_name, at=at, reason=reason)


@router.get("/{request_id}", response_model=ServiceRequestDetailResponse)
async def get_request_detail(request_id: int, db: AsyncSession = Depends(get_db), current_admin: User = Depends(get_current_request_worker_or_viewer)):
    """Get full details of a specific request."""
    request = await _load_request_for(db, request_id, current_admin)
    detail = ServiceRequestDetailResponse.model_validate(request).model_dump()
    detail["outcome"] = await _load_outcome(db, request)
    return mask_viewer_contacts(detail, current_admin.role)

class RequestUpdate(BaseModel):
    # Existing fields
    status: RequestStatus | None = None
    priority: RequestPriority | None = None
    due_date: datetime | None = None
    assigned_agent_id: int | None = None
    assigned_by_id: int | None = None
    unassign: bool = False
    notes: str | None = None
    # Why the request is rejected. Required for that step only.
    reason: str | None = Field(None, max_length=2000)

    # Staff linking: attach a citizen's LINE-bound user to this request (C1).
    user_id: int | None = None
    # Staff unlinking: detach the linked citizen user (mirrors unassign).
    unlink_user: bool = False

    # NEW: Fields for details tab
    topic_category: str | None = None
    topic_subcategory: str | None = None
    description: str | None = None

    # NEW: Fields for contact tab
    prefix: str | None = None
    firstname: str | None = None
    lastname: str | None = None
    phone_number: str | None = None
    email: str | None = None
    sub_district: str | None = None
    district: str | None = None
    province: str | None = None
    agency: str | None = None


# Fields gated by the edit_request_details permission (details + contact tabs).
EDITABLE_DETAIL_CONTACT_FIELDS = (
    "topic_category", "topic_subcategory", "description",
    "prefix", "firstname", "lastname", "phone_number", "email",
    "sub_district", "district", "province", "agency",
)


def _names_new_assignee(update_data, request) -> bool:
    """Whether the edit gives the request to somebody who does not hold it yet."""
    return (
        update_data.assigned_agent_id is not None
        and update_data.assigned_agent_id != request.assigned_agent_id
    )


def _moves_to(status: RequestStatus, update_data, request) -> bool:
    """Whether the edit brings the request into `status` from another one."""
    return update_data.status == status and request.status != status


def _check_closing_steps(update_data, request, current_admin) -> None:
    """Closing and rejecting: who may do it, and the reason a rejection needs."""
    if _moves_to(RequestStatus.COMPLETED, update_data, request) and not can(
        current_admin.role, KEY_COMPLETE_REQUEST
    ):
        raise HTTPException(
            status_code=403,
            detail="การปิดคำร้องต้องผ่านหัวหน้าหรือผู้อำนวยการ กรุณาส่งอนุมัติ",
        )
    if _moves_to(RequestStatus.REJECTED, update_data, request):
        if not can(current_admin.role, KEY_REJECT_REQUEST):
            raise HTTPException(
                status_code=403,
                detail="การปฏิเสธคำร้องต้องให้หัวหน้าหรือผู้อำนวยการเป็นคนทำ",
            )
        if not (update_data.reason or "").strip():
            raise HTTPException(status_code=422, detail="กรุณาระบุเหตุผลการปฏิเสธ")


def _check_assignment_permissions(update_data, request, current_admin) -> None:
    """Permission check on assignment changes."""
    if works_only_on_own_requests(current_admin.role) and (
        update_data.assigned_by_id is not None or update_data.user_id is not None
    ):
        raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์แก้ผู้มอบหมายหรือผู้ใช้ที่ผูกกับคำร้อง")
    is_changing_assignee = (
        _names_new_assignee(update_data, request)
        or (update_data.unassign and request.assigned_agent_id is not None)
    )
    if is_changing_assignee:
        if update_data.unassign:
            # Unassign requires can_assign permission
            if not can_assign(current_admin.role):
                raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์ถอนการมอบหมายงาน")
        else:
            is_self_assign = update_data.assigned_agent_id == current_admin.id
            if is_self_assign and not can_self_assign(current_admin.role):
                raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์รับเรื่องด้วยตนเอง (self-assign)")
            if not is_self_assign and not can_assign(current_admin.role):
                raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์มอบหมายงานให้ผู้อื่น")


def _check_workflow_guards(update_data, request, current_admin) -> tuple[bool, bool]:
    """Revert/details/transition guards.

    Returns (is_revert_from_completed, is_forced_transition).
    """
    # Unlinking the citizen user requires can_assign, mirroring unassign.
    if update_data.unlink_user and not can_assign(current_admin.role):
        raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์ยกเลิกการผูกผู้ใช้กับคำร้อง")
    # Detect revert-from-COMPLETED BEFORE mutating so we can:
    #   1. Reset completed_at symmetrically (it was set to func.now() on entry)
    #   2. Write an audit_log row capturing who unwound the approval
    # Only COMPLETED -> AWAITING_APPROVAL/IN_PROGRESS counts as a "revert" for
    # the audit trail. COMPLETED -> REJECTED is treated as a normal rejection,
    # COMPLETED -> PENDING is reachable only via the existing kebab "ย้อนกลับ
    # รอรับเรื่อง" path which already has its own semantics.
    is_revert_from_completed = (
        update_data.status is not None
        and request.status == RequestStatus.COMPLETED
        and update_data.status in (
            RequestStatus.AWAITING_APPROVAL,
            RequestStatus.IN_PROGRESS,
        )
    )

    is_reopened = (
        update_data.status is not None
        and request.status in CLOSED_STATUSES
        and update_data.status not in CLOSED_STATUSES
    )
    if is_reopened and not can_revert_approval(current_admin.role):
        raise HTTPException(
            status_code=403,
            detail="คุณไม่มีสิทธิ์เปิดคำร้องที่ปิดหรือปฏิเสธแล้วขึ้นมาใหม่",
        )

    # Permission guard: editing details/contact fields requires explicit permission.
    # Checked only when the payload actually carries one of those fields so
    # workflow-only PATCHes (status / assignment / priority) are unaffected.
    is_editing_details = any(
        getattr(update_data, f) is not None for f in EDITABLE_DETAIL_CONTACT_FIELDS
    )
    if is_editing_details and not can_edit_request_details(current_admin.role):
        raise HTTPException(
            status_code=403,
            detail="คุณไม่มีสิทธิ์แก้ไขข้อมูลคำร้อง",
        )

    # Workflow guard: `status` is a state machine, not a free-form field.
    # Until this existed the transition map was frontend-only, so a caller
    # talking to the API directly could PATCH PENDING -> COMPLETED and skip
    # approval entirely.
    #
    # Off-map moves are not blanket-denied, because two of them are real
    # features: the kebab menu offers supervisors "บังคับเสร็จสิ้น"
    # (force-complete from any state) and "ย้อนกลับ รอรับเรื่อง" (send
    # back to the start), both needing `can_assign`. So the
    # rule is: staying on the map needs nothing; leaving it needs
    # supervisor authority and gets recorded as such.
    #
    # Deliberately placed AFTER the permission guards: a caller who may not
    # touch this row should get 403 and learn nothing about its state.
    is_forced_transition = False
    if update_data.status is not None:
        is_forced_transition = requires_override(request.status, update_data.status)
        if is_forced_transition and not can_assign(current_admin.role):
            raise HTTPException(
                status_code=422,
                detail=describe_invalid_transition(request.status, update_data.status),
            )
        _check_closing_steps(update_data, request, current_admin)

    return is_revert_from_completed, is_forced_transition


async def _apply_status_and_assignment(
    request, update_data, db, current_admin, is_revert_from_completed
) -> None:
    """Mutate status/priority/due_date/assignment (+ assign/unassign audit rows)."""
    is_new_assignee = _names_new_assignee(update_data, request)
    if is_new_assignee:
        await _require_assignable(db, update_data.assigned_agent_id)
    if update_data.assigned_by_id is not None:
        assigner = await db.get(User, update_data.assigned_by_id)
        if not assigner:
            raise HTTPException(status_code=404, detail="Assigned-by user not found")
    if update_data.status is not None:
        if _moves_to(RequestStatus.COMPLETED, update_data, request):
            request.completed_at = func.now()
        elif is_revert_from_completed:
            request.completed_at = None  # symmetric reset
        request.status = update_data.status

    if update_data.priority is not None:
        request.priority = update_data.priority
    if update_data.due_date is not None:
        request.due_date = update_data.due_date
    if update_data.unassign:
        prior_agent_id = request.assigned_agent_id
        request.assigned_agent_id = None
        request.assigned_by_id = None
        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="unassign",
            resource_type="service_request",
            resource_id=str(request.id),
            details={
                "from_agent_id": prior_agent_id,
            },
        )
    elif update_data.assigned_agent_id is not None:
        if is_new_assignee:
            await _audit_assignment(
                db, current_admin, request.id,
                request.assigned_agent_id, update_data.assigned_agent_id,
            )
        request.assigned_agent_id = update_data.assigned_agent_id
        # Auto-record who assigned (used for audit / Telegram notification routing)
        if update_data.assigned_agent_id != current_admin.id:
            request.assigned_by_id = current_admin.id
    if update_data.assigned_by_id is not None:
        request.assigned_by_id = update_data.assigned_by_id
    if update_data.unlink_user:
        prior_user_id = request.user_id
        request.user_id = None
        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="unlink_request_user",
            resource_type="service_request",
            resource_id=str(request.id),
            details={
                "from_user_id": prior_user_id,
            },
        )
    elif update_data.user_id is not None:
        linked = await db.get(User, update_data.user_id)
        if not linked:
            raise HTTPException(status_code=404, detail="User not found")
        if request.user_id != update_data.user_id:
            request.user_id = update_data.user_id
            await create_audit_log(
                db=db,
                admin_id=current_admin.id,
                action="link_request_user",
                resource_type="service_request",
                resource_id=str(request.id),
                details={"user_id": update_data.user_id},
            )


def _apply_detail_contact_fields(request, update_data) -> None:
    """Update details-tab + contact-tab fields; recompute requester_name."""
    # Update details tab fields
    if update_data.topic_category is not None:
        request.topic_category = update_data.topic_category
    if update_data.topic_subcategory is not None:
        request.topic_subcategory = update_data.topic_subcategory
    if update_data.description is not None:
        request.description = update_data.description

    # Update contact tab fields
    if update_data.prefix is not None:
        request.prefix = update_data.prefix
    if update_data.firstname is not None:
        request.firstname = update_data.firstname
    if update_data.lastname is not None:
        request.lastname = update_data.lastname
    if update_data.phone_number is not None:
        request.phone_number = update_data.phone_number
    if update_data.email is not None:
        request.email = update_data.email
    if update_data.sub_district is not None:
        request.sub_district = update_data.sub_district
    if update_data.district is not None:
        request.district = update_data.district
    if update_data.province is not None:
        request.province = update_data.province
    if update_data.agency is not None:
        request.agency = update_data.agency

    # Recompute requester_name if any name field changed
    name_fields_changed = any([
        update_data.prefix is not None,
        update_data.firstname is not None,
        update_data.lastname is not None
    ])
    if name_fields_changed:
        name_parts = [p for p in [request.prefix, request.firstname, request.lastname] if p]
        request.requester_name = " ".join(name_parts) if name_parts else None


async def _write_update_audit_logs(
    db,
    request,
    update_data,
    current_admin,
    prior_status,
    is_revert_from_completed,
    is_forced_transition,
    prior_detail_values,
) -> None:
    """Audit rows: status transitions + detail/contact edits."""
    # Audit trail for status transitions. Before this, the table recorded
    # who UNDID an approval but not who granted one -- "who completed this
    # request?" had no answer beyond a bare `completed_at` timestamp.
    #
    # A revert is also a status change, but it has a dedicated, more
    # specific action; the branches are exclusive so every transition
    # yields exactly one row.
    is_status_changed = (
        update_data.status is not None and update_data.status != prior_status
    )
    if is_revert_from_completed:
        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="revert_approval",
            resource_type="service_request",
            resource_id=str(request.id),
            details={
                "from_status": prior_status.value,
                "to_status": update_data.status.value,
                "notes": update_data.notes,
            },
        )
    elif is_status_changed:
        details = {
            # NULL for legacy rows written before the enum existed.
            "from_status": prior_status.value if prior_status else None,
            "to_status": update_data.status.value,
            "notes": update_data.notes,
        }
        if update_data.status == RequestStatus.REJECTED:
            details["reason"] = update_data.reason.strip()
        if is_forced_transition:
            # Skipping steps is allowed for supervisors but never silent:
            # the whole point of enforcing the workflow is being able to
            # answer "was this request approved, or was approval skipped?"
            details["forced"] = True
        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="status_change_forced" if is_forced_transition else "status_change",
            resource_type="service_request",
            resource_id=str(request.id),
            details=details,
        )

    # Audit trail for detail/contact edits: one entry per PATCH covering all
    # fields whose value actually changed (PRD: request-edit-audit-log).
    changed_fields = {
        f: {"old": old, "new": getattr(request, f, None)}
        for f, old in prior_detail_values.items()
        if getattr(request, f, None) != old
    }
    if changed_fields:
        await create_audit_log(
            db=db,
            admin_id=current_admin.id,
            action="edit_request_details",
            resource_type="service_request",
            resource_id=str(request.id),
            details={"fields": changed_fields},
        )


@router.patch("/{request_id}", response_model=ServiceRequestResponse)
async def update_request(
    request_id: int,
    update_data: RequestUpdate,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_request_worker)
):
    """Update request status, priority, due date or assign an agent.

    Authorization (Stage 1, hardcoded; Stage 2 will read from
    permission_settings table):
      - Reassigning to ANOTHER user: requires can_assign(current_admin.role)
      - Self-assigning (assigned_agent_id == current_admin.id):
        requires can_self_assign(current_admin.role)
      - Status transitions, priority, due_date edits: any admin role, and an
        agent on a request assigned to them
      - Closing (-> COMPLETED): requires KEY_COMPLETE_REQUEST
      - Rejecting (-> REJECTED): requires KEY_REJECT_REQUEST and a reason
      - Reopening: requires can_revert_approval(current_admin.role)
      - Skipping steps: requires can_assign(current_admin.role)
      - Details/contact field edits: requires
        can_edit_request_details(current_admin.role)
    """
    request = await _load_request_for(db, request_id, current_admin, for_update=True)

    _check_assignment_permissions(update_data, request, current_admin)

    is_revert_from_completed, is_forced_transition = _check_workflow_guards(
        update_data, request, current_admin
    )
    prior_status = request.status

    # Snapshot current values BEFORE the mutation helpers touch the row, so
    # the audit diff records true old -> new transitions. Only fields
    # present in the payload are candidates.
    prior_detail_values = {
        f: getattr(request, f, None)
        for f in EDITABLE_DETAIL_CONTACT_FIELDS
        if getattr(update_data, f) is not None
    }

    await _apply_status_and_assignment(
        request, update_data, db, current_admin, is_revert_from_completed
    )
    _apply_detail_contact_fields(request, update_data)
    await _write_update_audit_logs(
        db,
        request,
        update_data,
        current_admin,
        prior_status,
        is_revert_from_completed,
        is_forced_transition,
        prior_detail_values,
    )

    await db.commit()
    await db.refresh(request)
    return request

@router.delete("/{request_id}", status_code=204)
async def delete_request(
    request_id: int,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin)
):
    """Delete a service request permanently (audit-logged)."""
    request = await _load_request_for(db, request_id, current_admin)

    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="delete_request",
        resource_type="service_request",
        resource_id=str(request_id),
        details={"topic_category": request.topic_category or None},
    )
    await db.delete(request)
    await db.commit()

@router.post("/{request_id}/comments", response_model=RequestCommentResponse)
async def create_comment(
    request_id: int,
    comment_data: RequestCommentCreate,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_request_worker)
):
    """Add a new internal comment to a request."""
    await _load_request_for(db, request_id, current_admin)

    admin_id = int(current_admin.id)
    comment = RequestComment(
        request_id=request_id,
        user_id=admin_id,
        content=comment_data.content
    )
    db.add(comment)
    await db.commit()
    await db.refresh(comment)

    return RequestCommentResponse(
        id=comment.id,
        request_id=comment.request_id,
        user_id=comment.user_id,
        content=comment.content,
        created_at=comment.created_at,
        updated_at=comment.updated_at,
        display_name=current_admin.display_name or current_admin.username
    )

@router.get("/{request_id}/comments", response_model=list[RequestCommentResponse])
async def list_comments(request_id: int, db: AsyncSession = Depends(get_db), current_admin: User = Depends(get_current_request_worker_or_viewer)):
    """List all internal comments for a specific request."""
    if works_only_on_own_requests(current_admin.role):
        await _load_request_for(db, request_id, current_admin)
    query = (
        select(RequestComment, User.display_name)
        .join(User, RequestComment.user_id == User.id)
        .where(RequestComment.request_id == request_id)
        .order_by(RequestComment.created_at.asc())
    )
    result = await db.execute(query)
    
    comments = []
    for comment, display_name in result.all():
        comments.append(RequestCommentResponse(
            id=comment.id,
            request_id=comment.request_id,
            user_id=comment.user_id,
            content=comment.content,
            created_at=comment.created_at,
            display_name=display_name
        ))
    return comments

