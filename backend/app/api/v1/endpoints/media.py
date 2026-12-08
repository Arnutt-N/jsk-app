import logging
import math
import secrets
import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func as sa_func
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.api.deps import get_current_admin, get_db, require_permission
from app.core.audit import create_audit_log
from app.core.http_rate_limit import http_rate_limit
from app.core.permissions import KEY_IMAGE_RESIZE, KEY_MANAGE_FILES
from app.core.query_utils import escape_ilike
from app.core.redis_client import redis_client
from app.core.security import create_access_token, verify_token
from app.db.session import AsyncSessionLocal
from app.models.media_file import FileCategory, MediaFile, detect_category
from app.schemas.media import ResizeTicketResponse
from app.utils.mime_sniff import sniff_mime


def _safe_filename(filename: str) -> str:
    return filename.replace('"', '').replace('\r', '').replace('\n', '').strip()


class BulkIdsRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100)
from app.core.config import settings
from app.models.user import User

router = APIRouter()

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


def check_private_token(stored: str | None, presented: str | None) -> bool:
    """True เฉพาะฝั่งละ non-empty และตรงกันแบบ constant-time.

    ว่างชนว่างต้องไม่ผ่าน: private file ที่ไม่มี token เก็บ ต้อง 403 เสมอ
    (ห้ามใช้ `or ""` ทั้งสองฝั่งแล้วเทียบ — empty==empty จะกลายเป็นผ่าน).
    """
    if not stored or not presented:
        return False
    return secrets.compare_digest(stored.encode(), presented.encode())

# Admin uploads must serve-safe: the sniffed magic bytes — NOT the spoofable
# client Content-Type — decide the stored mime, and only serve-safe types are
# accepted (parity with the LIFF upload allowlist; review finding M10 — the
# public endpoints serve these bytes without auth). sniff_mime (shared helper)
# is the single enforcement point; the accepted set is JPEG/PNG/PDF.

# Shared limiter dependencies — one bucket per scope across the routes below.
_upload_rate_limit = http_rate_limit(
    "media-upload",
    max_events=settings.MEDIA_UPLOAD_RATE_LIMIT,
    window_seconds=settings.MEDIA_UPLOAD_RATE_WINDOW,
)
_public_file_rate_limit = http_rate_limit(
    "public-file",
    max_events=settings.PUBLIC_FILE_RATE_LIMIT,
    window_seconds=settings.PUBLIC_FILE_RATE_WINDOW,
)


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------
class MediaMetadataUpdate(BaseModel):
    filename: str | None = Field(default=None, min_length=1)
    category: FileCategory | None = None

    @field_validator("filename")
    @classmethod
    def _strip_filename(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if not stripped:
            raise ValueError("filename must not be blank")
        return stripped


# ---------------------------------------------------------------------------
# Helper: serialise a MediaFile row to JSON-safe dict
# ---------------------------------------------------------------------------
def _serialise(media: MediaFile) -> dict:
    public_url = None
    if media.is_public and media.public_token:
        base = settings.SERVER_BASE_URL.rstrip("/") if settings.SERVER_BASE_URL else ""
        public_url = f"{base}/api/v1/public/files/{media.public_token}"
    return {
        "id": str(media.id),
        "filename": media.filename,
        "mime_type": media.mime_type,
        "size_bytes": media.size_bytes,
        "category": media.category.value if media.category else "OTHER",
        "is_public": media.is_public or False,
        "public_token": media.public_token,
        "public_url": public_url,
        "thumbnail_url": media.thumbnail_url,
        "created_at": media.created_at.isoformat() if media.created_at else None,
    }


# ===================================================================
# Public file access (NO auth)
# ===================================================================
@router.get("/public/files/{public_token}", dependencies=[Depends(_public_file_rate_limit)])
async def get_public_file(public_token: str):
    """Serve a file publicly via its unique public token (no auth required)."""
    media = await _load_public_media(public_token)
    return _public_file_response(media)

# LINE Imagemap fetches `{base_url}/{width}`; the seed sets base_url to this
# public-file URL, so the width suffix must answer or the imagemap is dead.
IMAGEMAP_WIDTHS = frozenset({240, 300, 460, 700, 1040})

@router.get(
    "/public/files/{public_token}/{width}",
    dependencies=[Depends(_public_file_rate_limit)],
)
async def get_public_file_imagemap_width(public_token: str, width: int):
    """Answer LINE's imagemap width request for an image already served here."""
    if width not in IMAGEMAP_WIDTHS:
        raise HTTPException(status_code=404, detail="Unsupported imagemap width")
    media = await _load_public_media(public_token)
    if media.mime_type not in ("image/jpeg", "image/png"):
        raise HTTPException(status_code=404, detail="Imagemap source must be JPEG or PNG")
    return _public_file_response(media)

async def _load_public_media(public_token: str) -> MediaFile:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(MediaFile).where(
                MediaFile.public_token == public_token,
                MediaFile.is_public == True,  # noqa: E712
            )
        )
        media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="File not found or not public")
    return media

def _public_file_response(media: MediaFile) -> Response:
    return Response(
        content=media.data,
        media_type=media.mime_type,
        headers={
            # inline preview only for images we sniff-verified can't be
            # HTML; everything else downloads (stored-XSS defense, M10)
            "Content-Disposition": (
                f'inline; filename="{_safe_filename(media.filename)}"'
                if media.mime_type in ("image/jpeg", "image/png")
                else f'attachment; filename="{_safe_filename(media.filename)}"'
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=86400",
        },
    )


# ===================================================================
# Existing media endpoint (kept for backward compat)
# ===================================================================
# NOTE: No auth — used by <img src>, <video src>, <audio src> in frontend.
# UUIDs are unguessable; admin endpoints handle metadata/deletion separately.
# Non-public files require a valid token query parameter.
@router.get("/media/{media_id}", dependencies=[Depends(_public_file_rate_limit)])
async def get_media(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token: str | None = Query(None),
):
    result = await db.execute(select(MediaFile).filter(MediaFile.id == media_id))
    media = result.scalar_one_or_none()

    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    # Constant-time compare (both sides encoded — compare_digest raises
    # TypeError on non-ASCII str); on mismatch a wrong token still 403s.
    # Empty-vs-empty must NOT pass: a private file without a stored token
    # is never servable via /media (admin link/preview generates one).
    if not media.is_public and not check_private_token(media.public_token, token):
        logger.warning("media_forbidden id=%s", media_id)
        raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์ดูไฟล์นี้")

    return Response(
        content=media.data,
        media_type=media.mime_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ===================================================================
# Admin media endpoints
# ===================================================================

@router.get("/admin/media/stats")
async def get_media_stats(
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """Return file count and total size per category, plus overall totals."""
    rows = (
        await db.execute(
            select(
                MediaFile.category,
                sa_func.count(MediaFile.id).label("count"),
                sa_func.coalesce(sa_func.sum(MediaFile.size_bytes), 0).label("total_size"),
            ).group_by(MediaFile.category)
        )
    ).all()

    total_count = 0
    total_size = 0
    by_category: dict = {}
    for row in rows:
        cat = row.category.value if row.category else "OTHER"
        by_category[cat] = {"count": row.count, "total_size": row.total_size}
        total_count += row.count
        total_size += row.total_size

    return {
        "total_count": total_count,
        "total_size": total_size,
        "by_category": by_category,
    }


@router.get("/admin/media")
async def list_media(
    category: str | None = Query(None),
    search: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """List media files with optional category filter, search, and pagination."""
    # Defer the binary payload column — list responses only need metadata.
    query = select(MediaFile).options(defer(MediaFile.data))

    if category and category != "ALL":
        try:
            cat_enum = FileCategory(category.upper())
            query = query.where(MediaFile.category == cat_enum)
        except ValueError:
            pass

    if search:
        escaped_search = escape_ilike(search)
        query = query.where(MediaFile.filename.ilike(f"%{escaped_search}%", escape="\\"))

    # Count
    count_q = select(sa_func.count()).select_from(query.subquery())
    total = (await db.execute(count_q)).scalar() or 0

    # Paginate
    query = query.order_by(MediaFile.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    files = result.scalars().all()

    return {
        "items": [_serialise(f) for f in files],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0,
    }


async def _validate_media_upload(file: UploadFile) -> tuple[bytes, str | None, str]:
    """Read + size-check + sniff an upload; returns (content, mime, filename).

    Raises 413 on oversize (before and after buffering) and 422 when the
    magic bytes are not JPEG/PNG/PDF. Shared by the generic admin upload
    and the resize upload so both enforce the same limits.
    """
    # Reject on the multipart header BEFORE buffering the body — an oversized
    # upload must not be pulled into memory just to be discarded (the
    # post-read check stays as a backstop for missing/lying headers).
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 10MB)")
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 10MB)")
    # Magic bytes decide the stored mime — the client Content-Type is
    # spoofable and these bytes are served publicly (M10).
    mime = sniff_mime(content)
    if mime is None:
        raise HTTPException(
            status_code=422, detail="Only JPEG, PNG, or PDF files are supported"
        )
    filename = file.filename or "untitled"
    return content, mime, filename


async def _store_media_upload(
    db: AsyncSession, content: bytes, mime: str, filename: str
) -> MediaFile:
    """Build and add (not commit) a MediaFile row; the caller owns the tx."""
    media = MediaFile(
        filename=filename,
        mime_type=mime,
        data=content,
        size_bytes=len(content),
        category=detect_category(mime, filename),
    )
    db.add(media)
    return media


@router.post("/admin/media", dependencies=[Depends(_upload_rate_limit)])
async def upload_media(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Upload a file (admin only). Auto-detects category from MIME type.

    Falls back to filename extension when the browser sent a generic
    ``application/octet-stream`` — otherwise ``.jpg``/``.png`` uploads
    end up categorised as OTHER.
    """
    content, mime, filename = await _validate_media_upload(file)
    media = await _store_media_upload(db, content, mime, filename)

    await db.commit()
    await db.refresh(media)

    return _serialise(media)


@router.post("/admin/media/upload", dependencies=[Depends(_upload_rate_limit)])
async def upload_media_alt(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Alias for upload (backward compat)."""
    return await upload_media(file=file, db=db, _admin=_admin)


@router.delete("/admin/media/{media_id}")
async def delete_media(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Delete a media file."""
    result = await db.execute(select(MediaFile).where(MediaFile.id == media_id))
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    filename = media.filename
    category_value = getattr(media, "category", None)
    category = category_value.value if category_value else "OTHER"

    await db.delete(media)
    await create_audit_log(
        db=db,
        admin_id=_admin.id,
        action="delete_media",
        resource_type="media_file",
        resource_id=str(media_id),
        details={"filename": filename, "category": category},
    )
    await db.commit()
    return {"ok": True}


@router.patch("/admin/media/{media_id}")
async def update_media_metadata(
    media_id: uuid.UUID,
    update_data: MediaMetadataUpdate,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Update media file metadata (filename and/or category)."""
    result = await db.execute(select(MediaFile).where(MediaFile.id == media_id))
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    # อัปเดตเฉพาะฟิลด์ที่ส่งมา (exclude_none)
    update_fields = update_data.model_dump(exclude_none=True)
    for field, value in update_fields.items():
        setattr(media, field, value)

    await db.commit()
    await db.refresh(media)
    return _serialise(media)


# ===================================================================
# Image-resize ticket + upload (D7). Must stay ABOVE the dynamic
# `GET /admin/media/{media_id}` route — otherwise "resize-ticket" is
# captured by the UUID path parameter and 422s.
# ===================================================================
RESIZE_TICKET_TTL_SECONDS = 300


async def _reject_resize(
    db: AsyncSession, admin_id: int, status_code: int, detail: str, reason: str
):
    """Audit a handler-level rejection with a fixed reason code, then 4xx/5xx.

    Never records ticket/nonce/filename. Dependency failures (auth/CSRF/
    permission) happen before the handler and produce no audit row.
    """
    try:
        await create_audit_log(db, admin_id, "image_resize_upload_rejected", "media_file",
                               details={"reason": reason})
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=503, detail="บริการอัปโหลดรูปยังไม่พร้อมใช้งาน")
    raise HTTPException(status_code=status_code, detail=detail)


@router.get("/admin/media/resize-ticket", response_model=ResizeTicketResponse)
async def issue_resize_ticket(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_permission(KEY_IMAGE_RESIZE)),
):
    """Issue a short-lived, single-use upload ticket (JWT, 5 minutes)."""
    nonce = secrets.token_urlsafe(24)
    ticket = create_access_token(
        subject=str(admin.id),
        expires_delta=timedelta(minutes=5),
        # create_access_token defaults to type=access; override so this
        # ticket can never authenticate through the cookie path.
        additional_claims={"type": "image_resize_ticket",
                           "purpose": "image_resize", "nonce": nonce},
    )
    try:
        await create_audit_log(db, admin.id, "image_resize_ticket_issued", "media_file",
                               details={"result": "issued"})
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=503, detail="บริการอัปโหลดรูปยังไม่พร้อมใช้งาน")
    return ResizeTicketResponse(ticket=ticket, expires_in=RESIZE_TICKET_TTL_SECONDS)


@router.post("/admin/media/resize", dependencies=[Depends(_upload_rate_limit)])
async def upload_resize_media(
    ticket: Annotated[str, Form()],
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_permission(KEY_IMAGE_RESIZE)),
):
    """Upload a resized image using a signed single-use ticket.

    require_permission -> get_current_user enforces cookie/header CSRF for
    POST. Accepts JPEG/PNG only (the generic media route also allows PDF).
    """
    payload = verify_token(ticket)
    if (not payload or payload.get("type") != "image_resize_ticket"
            or payload.get("purpose") != "image_resize"):
        await _reject_resize(db, admin.id, 401,
                             "ตั๋วอัปโหลดรูปไม่ถูกต้องหรือหมดอายุ", "invalid_ticket")
    if str(payload.get("sub")) != str(admin.id):
        await _reject_resize(db, admin.id, 403,
                             "ตั๋วอัปโหลดรูปไม่ตรงกับผู้ใช้", "wrong_subject")
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce or len(nonce) > 128:
        await _reject_resize(db, admin.id, 401,
                             "ตั๋วอัปโหลดรูปไม่ถูกต้องหรือหมดอายุ", "invalid_ticket")
    try:
        content, mime, filename = await _validate_media_upload(file)
    except HTTPException as exc:
        if exc.status_code == 413:
            await _reject_resize(db, admin.id, 413, "ไฟล์ใหญ่เกิน 10 MB", "invalid_file")
        await _reject_resize(db, admin.id, 422,
                             "รองรับเฉพาะรูป JPEG หรือ PNG", "invalid_file")
    if mime not in {"image/jpeg", "image/png"}:
        await _reject_resize(db, admin.id, 422,
                             "รองรับเฉพาะรูป JPEG หรือ PNG", "invalid_file")
    # Consume only after validation; invalid files do not burn the ticket.
    consumed = await redis_client.set(
        f"image-resize-ticket:{nonce}", "1", seconds=RESIZE_TICKET_TTL_SECONDS, nx=True
    )
    if consumed is False:
        await _reject_resize(db, admin.id, 409,
                             "ตั๋วอัปโหลดรูปนี้ถูกใช้แล้ว", "replay")
    if consumed is not True:
        await _reject_resize(db, admin.id, 503,
                             "บริการอัปโหลดรูปยังไม่พร้อมใช้งาน", "redis_unavailable")
    try:
        media = await _store_media_upload(db, content, mime, filename)
        await db.flush()  # assign media.id before it lands in the audit row
        await create_audit_log(db, admin.id, "image_resize_upload", "media_file",
                               resource_id=str(media.id), details={"result": "success"})
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=503, detail="บริการอัปโหลดรูปยังไม่พร้อมใช้งาน")
    await db.refresh(media)
    return _serialise(media)


@router.get("/admin/media/{media_id}")
async def get_admin_media_detail(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """Get a single media file's metadata."""
    result = await db.execute(select(MediaFile).where(MediaFile.id == media_id))
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    return _serialise(media)


@router.get("/admin/media/{media_id}/download")
async def download_media(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """Download a media file (returns raw bytes)."""
    result = await db.execute(select(MediaFile).where(MediaFile.id == media_id))
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    return Response(
        content=media.data,
        media_type=media.mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{_safe_filename(media.filename)}"',
        },
    )


# ===================================================================
# Public link management
# ===================================================================

@router.post("/admin/media/{media_id}/public")
async def create_public_link(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Generate a public link for a media file."""
    result = await db.execute(select(MediaFile).where(MediaFile.id == media_id))
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    if not media.public_token:
        media.public_token = str(uuid.uuid4())
    media.is_public = True

    # F-006: this flips a citizen's upload to world-readable. The delete path
    # already audits; without this row the most privacy-sensitive transition
    # left no trace.
    await create_audit_log(
        db=db,
        admin_id=_admin.id,
        action="create_public_link",
        resource_type="media_file",
        resource_id=str(media.id),
        details={"filename": media.filename},
    )

    await db.commit()
    await db.refresh(media)

    return _serialise(media)


@router.delete("/admin/media/{media_id}/public")
async def revoke_public_link(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Revoke a public link for a media file."""
    result = await db.execute(select(MediaFile).where(MediaFile.id == media_id))
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    media.is_public = False
    media.public_token = None

    # F-006: same reasoning as create — revoking is the other direction of the
    # same world-readability switch.
    await create_audit_log(
        db=db,
        admin_id=_admin.id,
        action="revoke_public_link",
        resource_type="media_file",
        resource_id=str(media.id),
        details={"filename": media.filename},
    )

    await db.commit()
    await db.refresh(media)

    return _serialise(media)


# ===================================================================
# Bulk operations
# ===================================================================

@router.post("/admin/media/bulk-delete")
async def bulk_delete_media(
    body: BulkIdsRequest,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Delete multiple media files. Body: {"ids": ["uuid", ...]}"""
    uids = []
    for mid in body.ids:
        try:
            uids.append(uuid.UUID(mid))
        except ValueError:
            continue

    deleted = 0
    deleted_ids = []
    if uids:
        # Single fetch without the binary payload column instead of one
        # full-entity SELECT per id.
        result = await db.execute(
            select(MediaFile).where(MediaFile.id.in_(uids)).options(defer(MediaFile.data))
        )
        for media in result.scalars().all():
            await db.delete(media)
            deleted += 1
            deleted_ids.append(str(media.id))

    if deleted:
        await create_audit_log(
            db=db,
            admin_id=_admin.id,
            action="bulk_delete_media",
            resource_type="media_file",
            resource_id="bulk",
            details={"ids": deleted_ids, "count": deleted},
        )

    await db.commit()
    return {"ok": True, "deleted": deleted}


@router.post("/admin/media/bulk-public")
async def bulk_create_public_links(
    body: BulkIdsRequest,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_permission(KEY_MANAGE_FILES)),
):
    """Create public links for multiple files. Body: {"ids": ["uuid", ...]}"""
    uids = []
    for mid in body.ids:
        try:
            uids.append(uuid.UUID(mid))
        except ValueError:
            continue

    updated = 0
    if uids:
        result = await db.execute(
            select(MediaFile).where(MediaFile.id.in_(uids)).options(defer(MediaFile.data))
        )
        for media in result.scalars().all():
            if not media.public_token:
                media.public_token = str(uuid.uuid4())
            media.is_public = True
            updated += 1

    # F-006: one row for the batch (mirrors bulk_delete_media).
    if updated:
        await create_audit_log(
            db=db,
            admin_id=_admin.id,
            action="bulk_create_public_links",
            resource_type="media_file",
            resource_id="bulk",
            details={"ids": [str(u) for u in uids], "count": updated},
        )

    await db.commit()
    return {"ok": True, "updated": updated}


# Legacy upload — requires auth, 10MB limit
@router.post("/media", dependencies=[Depends(_upload_rate_limit)])
async def upload_media_legacy(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_permission(KEY_MANAGE_FILES)),
):
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 10MB)")
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 10MB)")
    # Magic bytes decide the stored mime — the client Content-Type is
    # spoofable and these bytes are served publicly (M10).
    mime = sniff_mime(content)
    if mime is None:
        raise HTTPException(
            status_code=422, detail="Only JPEG, PNG, or PDF files are supported"
        )
    filename = file.filename or "untitled"

    media = MediaFile(
        filename=filename,
        mime_type=mime,
        data=content,
        size_bytes=len(content),
        category=detect_category(mime, filename),
    )

    db.add(media)
    await db.commit()
    await db.refresh(media)

    return {"id": str(media.id), "filename": media.filename}
