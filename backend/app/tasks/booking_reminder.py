"""Background task: send advance reminders for upcoming appointments."""
import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging_utils import describe_error
from app.db.session import AsyncSessionLocal
from app.services.booking_service import (
    claim_reminder,
    execute_scheduled_reminder,
    get_due_reminders,
    local_now,
    reminder_window,
)
from app.services.booking_settings import load_booking_config

logger = logging.getLogger(__name__)

REMINDER_INTERVAL_SECONDS = 60


async def run_booking_reminders():
    """Periodically send reminders for appointments entering the lead window."""
    logger.info("Booking reminder scheduler task started")
    while True:
        try:
            async with AsyncSessionLocal() as db:
                await _process_due_reminders(db)
        except Exception as e:
            logger.error("booking.reminder.scheduler_failed err=%s", describe_error(e))
        await asyncio.sleep(REMINDER_INTERVAL_SECONDS)


async def _process_due_reminders(db: AsyncSession):
    """Claim due bookings and execute pending reminder channels."""
    config = await load_booking_config(db, fresh=True)
    if not config.enabled or not config.reminder_enabled:
        return
    if not config.email_enabled and not config.line_enabled:
        logger.debug("Booking reminder scheduler idle: no notification channel enabled")
        return

    window_start, window_end = reminder_window(config, local_now())
    booking_ids = await get_due_reminders(
        db, window_start=window_start, window_end=window_end
    )
    if not booking_ids:
        return

    logger.info("Booking reminder scheduler found %s due booking(s)", len(booking_ids))

    for booking_id in booking_ids:
        try:
            token = await claim_reminder(db, booking_id)
            if token is None:
                await db.commit()
                continue
            await db.commit()

            await execute_scheduled_reminder(
                db,
                booking_id=booking_id,
                token=token,
                config=config,
            )
        except Exception as e:
            logger.error("booking.reminder.failed booking=%s err=%s", booking_id, describe_error(e))
            await db.rollback()


_scheduler_task: "asyncio.Task | None" = None


async def start_booking_reminder_scheduler():
    """Start the booking reminder background task."""
    global _scheduler_task
    _scheduler_task = asyncio.create_task(run_booking_reminders())
    logger.info("Booking reminder background task started")


async def stop_booking_reminder_scheduler():
    """Cancel and await the booking reminder background task."""
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        _scheduler_task.cancel()
        try:
            await _scheduler_task
        except asyncio.CancelledError:
            pass
        logger.info("Booking reminder background task stopped")
    _scheduler_task = None
