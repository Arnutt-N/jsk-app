"""Outbound notifications for bookings: LINE to the citizen, Telegram to staff."""
import logging
from typing import Any, Optional

from linebot.v3.messaging import FlexContainer, FlexMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging_utils import correlation_ref, describe_error
from app.db.session import AsyncSessionLocal
from app.models.booking import Booking, service_label
from app.models.user import User
from app.services.booking_email import (
    build_confirmation_email,
    send_booking_email,
)
from app.services.booking_settings import load_booking_config
from app.services.delivery_outcome import DeliveryOutcome, as_outcome
from app.services.flex_messages import build_booking_confirmation
from app.services.line_service import line_service, resolve_raw_for_push
from app.services.telegram_service import telegram_service

logger = logging.getLogger(__name__)

ReminderOutcome = DeliveryOutcome


async def resolve_line_push_target(db: AsyncSession, user) -> str | None:
    """Resolve raw LINE user id for a booking's user, or None for walk-ins."""
    if user is None:
        return None
    if isinstance(user, User) and not user.line_user_id_encrypted:
        return None
    return await resolve_raw_for_push(db, user)


def build_line_reminder_snapshot(booking: Booking) -> dict[str, Any]:
    """Build a JSON-serializable reminder Flex payload snapshot for stable retries."""
    return {
        "alt_text": f"เตือนนัดหมาย {booking.queue_number or ''}".strip(),
        "contents": build_booking_confirmation(booking, title="เตือนนัดหมาย"),
    }


def _is_circuit_open(exc: Exception) -> bool:
    """A locally refused push is definite; every other error is ambiguous."""
    return "circuit is open" in str(exc).lower()


def _is_accepted_retry(exc: Exception) -> bool:
    """LINE can answer 409 with the original acceptance id on a retry."""
    if getattr(exc, "status", None) != 409:
        return False
    headers = getattr(exc, "headers", None) or {}
    return any(
        str(key).lower() == "x-line-accepted-request-id" and bool(value)
        for key, value in dict(headers).items()
    )


def _classify_provider_error(exc: Exception) -> DeliveryOutcome:
    """Classify by structured provider fields, never by digits in text."""
    if _is_circuit_open(exc):
        return DeliveryOutcome.NOT_SENT
    if _is_accepted_retry(exc):
        return DeliveryOutcome.SENT
    status = getattr(exc, "status", None)
    if isinstance(status, int) and 400 <= status < 500:
        return DeliveryOutcome.NOT_SENT
    return DeliveryOutcome.UNKNOWN


async def send_email_channel(
    to_email: str,
    *,
    subject: str,
    body: str,
) -> tuple[DeliveryOutcome, str | None]:
    """Send one prepared booking email without accessing the database."""
    try:
        outcome = as_outcome(await send_booking_email(to_email, subject, body))
        if outcome is DeliveryOutcome.SENT:
            return DeliveryOutcome.SENT, None
        return outcome, outcome.value.lower()
    except Exception as exc:
        logger.error(
            "booking.reminder.email_failed corr=%s err=%s",
            correlation_ref(to_email),
            describe_error(exc),
        )
        classified = _classify_provider_error(exc)
        return classified, describe_error(exc)


async def send_line_channel(
    raw_line_id: str,
    *,
    alt_text: str,
    contents: dict[str, Any],
    retry_key: str | None = None,
) -> tuple[DeliveryOutcome, str | None]:
    """Send one prepared LINE Flex reminder without accessing the database."""
    try:
        container = FlexContainer.from_dict(contents)
        await line_service.push_messages(
            raw_line_id,
            [FlexMessage(alt_text=alt_text, contents=container)],
            retry_key=retry_key,
        )
        return DeliveryOutcome.SENT, None
    except Exception as exc:
        logger.error(
            "booking.reminder.line_push_failed corr=%s err=%s",
            correlation_ref(raw_line_id),
            describe_error(exc),
        )
        classified = _classify_provider_error(exc)
        return classified, describe_error(exc)


async def _push_flex(
    db: AsyncSession, user, alt_text: str, contents: dict, retry_key: str | None = None
) -> bool:
    raw_line_id = await resolve_line_push_target(db, user)
    if not raw_line_id:
        logger.warning(
            "booking.notify.no_line_target corr=%s",
            correlation_ref(getattr(user, "id", None)),
        )
        return False

    container = FlexContainer.from_dict(contents)
    await line_service.push_messages(
        raw_line_id,
        [FlexMessage(alt_text=alt_text, contents=container)],
        retry_key=retry_key,
    )
    return True


async def notify_booking_confirmed(db: AsyncSession, booking: Booking, user, *, push: bool = True) -> bool:
    """Never raises. ``push=False`` when LINE already showed the citizen this booking."""
    try:
        config = await load_booking_config(db)
        sent = False
        if config.email_enabled and booking.email:
            try:
                subject, body = build_confirmation_email(booking)
                if as_outcome(await send_booking_email(booking.email, subject, body)) is DeliveryOutcome.SENT:
                    sent = True
            except Exception as exc:
                logger.error(
                    "booking.notify.email_failed corr=%s err=%s",
                    correlation_ref(getattr(booking, "id", None)),
                    describe_error(exc),
                )
        if push and config.line_enabled:
            try:
                if await _push_flex(
                    db,
                    user,
                    alt_text=f"จองคิวสำเร็จ {booking.queue_number or ''}".strip(),
                    contents=build_booking_confirmation(booking),
                ):
                    sent = True
            except Exception as exc:
                logger.error(
                    "booking.notify.line_push_failed corr=%s err=%s",
                    correlation_ref(getattr(booking, "id", None)),
                    describe_error(exc),
                )
        return sent
    except Exception as exc:
        logger.error(
            "booking.notify.failed corr=%s err=%s",
            correlation_ref(getattr(booking, "id", None)),
            describe_error(exc),
        )
        return False


async def notify_chat_booking(booking_id: int) -> None:
    """The email and staff alert for a booking whose receipt was the chat reply. Never raises."""
    try:
        async with AsyncSessionLocal() as db:
            booking = await db.get(Booking, booking_id)
            if booking is None:
                return
            await notify_booking_confirmed(db, booking, None, push=False)
            await notify_staff_new_booking(db, booking)
    except Exception as exc:
        logger.error(
            "booking.notify.chat_announce_failed corr=%s err=%s",
            correlation_ref(booking_id),
            describe_error(exc),
        )


async def notify_staff_new_booking(
    db: AsyncSession, booking: Booking, contact_name: Optional[str] = None
) -> bool:
    """Telegram alert so staff see the day filling up. Never raises."""
    try:
        text = (
            "มีการจองคิวใหม่\n"
            f"คิว: {booking.queue_number or '-'}\n"
            f"บริการ: {service_label(booking)}\n"
            f"วันเวลา: {booking.booking_date} {booking.booking_time}\n"
            f"ผู้จอง: {contact_name or booking.contact_name or '-'}\n"
            f"โทร: {booking.phone_number or '-'}"
        )
        return await telegram_service.send_alert_message(text, db)
    except Exception as exc:
        logger.error(
            "booking.notify.telegram_failed corr=%s err=%s",
            correlation_ref(getattr(booking, "id", None)),
            describe_error(exc),
        )
        return False
