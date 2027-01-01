"""Public (LIFF) appointment booking endpoints.

Unlike the older `/liff/service-requests` route, the LIFF ID token is required
here unconditionally — there are no legacy clients to keep working, and every
route either writes a booking or reads one citizen's own data, so an unverified
caller has nothing legitimate to do. The verified `sub` claim is the only source
of identity; nothing in the request body is trusted to say who the caller is.
"""
import logging
from datetime import date as date_type
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.liff import verify_liff_token
from app.core.config import settings
from app.core.http_rate_limit import http_rate_limit
from app.db.session import get_db
from app.models.booking import Booking, BookingStatus
from app.schemas.booking import (
    AvailabilityOut,
    AvailabilityRangeOut,
    BookingCreate,
    BookingOptionsOut,
    BookingOut,
    BookingUpdateIn,
    DayAvailabilityOut,
    SlotOut,
)
from app.services import booking_service
from app.services.booking_notifications import (
    notify_booking_confirmed,
    notify_staff_new_booking,
)
from app.services.booking_service import (
    MAX_AVAILABILITY_RANGE_DAYS,
    BookingConfig,
    BookingNotCancellableError,
    BookingWindowError,
    DuplicateBookingError,
    SlotFullError,
    SlotUnavailableError,
    TooManyBookingsError,
    UnknownServiceTypeError,
)
from app.services.booking_settings import load_booking_config
from app.services.friend_service import friend_service
from app.services.user_identity_service import resolve_by_line_id

logger = logging.getLogger(__name__)

# The page reads this code to show the booking an earlier try saved.
ALREADY_SAVED_CODE = "BOOKING_ALREADY_SAVED"
_REQUESTED_FIELDS = (
    "service_type",
    "service_topic",
    "booking_date",
    "booking_time",
    "contact_name",
    "phone_number",
    "note",
    "email",
)

router = APIRouter()

_submit_rate_limit = Depends(
    http_rate_limit(
        "liff-booking",
        max_events=settings.LIFF_SUBMIT_RATE_LIMIT,
        window_seconds=settings.LIFF_SUBMIT_RATE_WINDOW,
    )
)
_read_rate_limit = Depends(
    http_rate_limit(
        "liff-booking-read",
        max_events=settings.LIFF_BOOKING_READ_RATE_LIMIT,
        window_seconds=settings.LIFF_BOOKING_READ_RATE_WINDOW,
    )
)


async def require_line_user_id(x_liff_id_token: Optional[str] = Header(None)) -> str:
    """Verified LINE user id, or 401. Identity never comes from the body."""
    if not x_liff_id_token:
        raise HTTPException(status_code=401, detail="LIFF ID token required")
    return await verify_liff_token(x_liff_id_token)


def _reject_if_closed(config: BookingConfig) -> None:
    if not config.enabled:
        raise HTTPException(status_code=503, detail="ระบบจองคิวยังไม่เปิดให้บริการ")


async def _require_booking_enabled(db: AsyncSession) -> BookingConfig:
    config = await load_booking_config(db)
    _reject_if_closed(config)
    return config


@router.get(
    "/options",
    response_model=BookingOptionsOut,
    summary="Bookable services and the date window",
    dependencies=[_read_rate_limit],
)
async def get_booking_options(
    db: AsyncSession = Depends(get_db),
    _line_user_id: str = Depends(require_line_user_id),
):
    config = await _require_booking_enabled(db)
    return BookingOptionsOut(
        service_types=list(config.service_types),
        service_topics={name: list(topics) for name, topics in config.service_topics.items()},
        advance_days=config.advance_days,
        blackout_dates=sorted(config.blackout_dates),
        max_range_days=MAX_AVAILABILITY_RANGE_DAYS,
        max_upcoming_bookings=booking_service.MAX_UPCOMING_BOOKINGS,
        email_enabled=config.email_enabled,
        line_enabled=config.line_enabled,
    )


@router.get(
    "/availability",
    response_model=AvailabilityOut,
    summary="List bookable slots for a service on a date",
    dependencies=[_read_rate_limit],
)
async def get_availability(
    service_type: str = Query(min_length=1, max_length=200),
    target_date: date_type = Query(alias="date"),
    db: AsyncSession = Depends(get_db),
    _line_user_id: str = Depends(require_line_user_id),
):
    config = await _require_booking_enabled(db)
    try:
        slots = await booking_service.get_availability(
            db, service_type=service_type, target_date=target_date, config=config
        )
    except UnknownServiceTypeError:
        raise HTTPException(status_code=404, detail="ไม่พบบริการที่เลือก")

    return AvailabilityOut(
        service_type=service_type,
        date=target_date,
        slots=[
            SlotOut(
                time=slot.start,
                capacity=slot.capacity,
                booked=slot.booked,
                remaining=slot.remaining,
                is_full=slot.is_full,
            )
            for slot in slots
        ],
    )


@router.get(
    "/availability/range",
    response_model=AvailabilityRangeOut,
    summary="Open/full status per day across a date window",
    dependencies=[_read_rate_limit],
)
async def get_availability_range(
    service_type: str = Query(min_length=1, max_length=200),
    range_start: date_type = Query(alias="from"),
    range_end: date_type = Query(alias="to"),
    db: AsyncSession = Depends(get_db),
    _line_user_id: str = Depends(require_line_user_id),
):
    """Day-level availability so the strip can disable closed/full days up front.

    No per-slot detail here — the citizen still gets the slot grid from the
    single-day `/availability` once a day is actually selected.
    """
    if range_start > range_end:
        raise HTTPException(status_code=422, detail="ช่วงวันที่ไม่ถูกต้อง")
    if (range_end - range_start).days > MAX_AVAILABILITY_RANGE_DAYS:
        raise HTTPException(status_code=422, detail="ช่วงวันที่ยาวเกินไป")

    config = await _require_booking_enabled(db)
    try:
        days = await booking_service.get_availability_range(
            db,
            service_type=service_type,
            start_date=range_start,
            end_date=range_end,
            config=config,
        )
    except UnknownServiceTypeError:
        raise HTTPException(status_code=404, detail="ไม่พบบริการที่เลือก")

    return AvailabilityRangeOut(
        service_type=service_type,
        days=[DayAvailabilityOut.model_validate(day) for day in days],
    )


def _replay_booking(saved: Booking, payload: BookingCreate, user_id: int) -> BookingOut:
    """Answer a retry with the booking its first try saved, and only to its owner."""
    if saved.user_id != user_id:
        raise HTTPException(status_code=409, detail="จองคิวไม่สำเร็จ กรุณาปิดหน้านี้แล้วเปิดใหม่")
    receipt = BookingOut.model_validate(saved)
    is_same_request = all(
        (getattr(saved, field) or None) == (getattr(payload, field) or None) for field in _REQUESTED_FIELDS
    )
    if saved.status != BookingStatus.CONFIRMED or not is_same_request:
        raise HTTPException(
            status_code=409,
            detail={
                "code": ALREADY_SAVED_CODE,
                "message": "คำขอก่อนหน้านี้บันทึกแล้ว",
                "booking": receipt.model_dump(mode="json"),
            },
        )
    return receipt


@router.post(
    "",
    response_model=BookingOut,
    status_code=201,
    summary="Book an appointment slot",
    dependencies=[_submit_rate_limit],
)
async def create_booking(
    payload: BookingCreate,
    db: AsyncSession = Depends(get_db),
    line_user_id: str = Depends(require_line_user_id),
):
    # Read before the citizen lock, which then is not held during a settings lookup.
    config = await load_booking_config(db)
    user = await friend_service.get_or_create_user(line_user_id, db, commit=False)
    # Before any check on what is open now: an earlier try may be saved already.
    if payload.idempotency_key:
        saved = await booking_service.find_saved_attempt(db, user.id, payload.idempotency_key)
        if saved is not None:
            return _replay_booking(saved, payload, user.id)
    _reject_if_closed(config)
    if payload.email and not config.email_enabled:
        raise HTTPException(status_code=422, detail="ปิดรับอีเมลไว้ในการตั้งค่า")
    day_hours = await booking_service.load_day_hours(db, payload.booking_date.weekday())

    try:
        booking = await booking_service.create_booking(
            db,
            user_id=user.id,
            service_type=payload.service_type,
            service_topic=payload.service_topic,
            booking_date=payload.booking_date,
            booking_time=payload.booking_time,
            contact_name=payload.contact_name,
            phone_number=payload.phone_number,
            note=payload.note,
            email=payload.email,
            idempotency_key=payload.idempotency_key,
            config=config,
            day_hours=day_hours,
        )
    except UnknownServiceTypeError:
        raise HTTPException(status_code=404, detail="ไม่พบบริการที่เลือก")
    except BookingWindowError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"จองล่วงหน้าได้ไม่เกิน {exc.args[0]} วัน กรุณาเลือกวันใหม่",
        )
    except SlotUnavailableError:
        raise HTTPException(status_code=400, detail="ช่วงเวลาที่เลือกไม่เปิดให้จอง")
    except SlotFullError:
        raise HTTPException(status_code=409, detail="ช่วงเวลานี้เต็มแล้ว กรุณาเลือกเวลาอื่น")
    except DuplicateBookingError:
        raise HTTPException(status_code=409, detail="ท่านจองช่วงเวลานี้ไว้แล้ว")
    except TooManyBookingsError:
        # 403 keeps the page on the review: another time would be refused too.
        raise HTTPException(
            status_code=403,
            detail=(
                f"ท่านมีคิวล่วงหน้าครบ {booking_service.MAX_UPCOMING_BOOKINGS} คิวแล้ว จึงจองเพิ่มไม่ได้ "
                "หากต้องการยกเลิกคิวเดิม กรุณายกเลิกจากรายการคิวล่วงหน้าของฉัน หรือติดต่อเจ้าหน้าที่ในแชท LINE"
            ),
        )

    # Commit first: the booking is the durable outcome, and notifications are
    # best-effort. Sending before the commit would risk telling a citizen their
    # appointment is confirmed when the transaction later fails.
    await db.commit()
    await db.refresh(booking)

    await notify_booking_confirmed(db, booking, user)
    await notify_staff_new_booking(db, booking)

    return BookingOut.model_validate(booking)


@router.get(
    "/me",
    response_model=List[BookingOut],
    summary="List my bookings",
    dependencies=[_read_rate_limit],
)
async def list_my_bookings(
    db: AsyncSession = Depends(get_db),
    line_user_id: str = Depends(require_line_user_id),
    include_past: bool = Query(default=False),
):
    user = await resolve_by_line_id(db, line_user_id)
    if user is None:
        return []
    bookings = await booking_service.list_user_bookings(
        db, user.id, include_past=include_past
    )
    return [BookingOut.model_validate(b) for b in bookings]


@router.post(
    "/{booking_id}/cancel",
    response_model=BookingOut,
    summary="Cancel my booking",
    dependencies=[_submit_rate_limit],
)
async def cancel_my_booking(
    booking_id: int = Path(ge=1),
    db: AsyncSession = Depends(get_db),
    line_user_id: str = Depends(require_line_user_id),
):
    user = await resolve_by_line_id(db, line_user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="ไม่พบการจอง")

    booking = await db.get(Booking, booking_id)
    # Same 404 for "does not exist" and "belongs to someone else": a different
    # status would let a caller probe which booking ids are real.
    if booking is None or booking.user_id != user.id:
        raise HTTPException(status_code=404, detail="ไม่พบการจอง")

    try:
        await booking_service.cancel_booking(db, booking)
    except BookingNotCancellableError:
        raise HTTPException(status_code=409, detail="การจองนี้ยกเลิกไม่ได้แล้ว")

    await db.commit()
    await db.refresh(booking)
    return BookingOut.model_validate(booking)


@router.patch(
    "/{booking_id}",
    response_model=BookingOut,
    summary="Update my booking contact info",
    dependencies=[_submit_rate_limit],
)
async def update_my_booking(
    payload: BookingUpdateIn,  # required: missing body -> FastAPI 422
    booking_id: int = Path(ge=1),
    db: AsyncSession = Depends(get_db),
    line_user_id: str = Depends(require_line_user_id),
):
    user = await resolve_by_line_id(db, line_user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="ไม่พบการจอง")

    booking = await db.get(Booking, booking_id)
    # Same 404 for "does not exist" and "belongs to someone else", exactly
    # like cancel: a different status would let a caller probe booking ids.
    if booking is None or booking.user_id != user.id:
        raise HTTPException(status_code=404, detail="ไม่พบการจอง")

    if payload.email:
        config = await load_booking_config(db, fresh=True)
        if not config.email_enabled:
            raise HTTPException(status_code=422, detail="ปิดรับอีเมลไว้ในการตั้งค่า")

    try:
        await booking_service.update_booking_contact(
            db,
            booking,
            contact_name=payload.contact_name,
            phone_number=payload.phone_number,
            note=payload.note,
            email=payload.email,
            fields_set=payload.model_fields_set,
        )
    except BookingNotCancellableError:
        raise HTTPException(status_code=409, detail="การจองนี้แก้ไขไม่ได้แล้ว")

    logger.info(
        "Booking %s contact info updated by user %s", booking.id, user.id
    )
    await db.commit()
    await db.refresh(booking)
    return BookingOut.model_validate(booking)
