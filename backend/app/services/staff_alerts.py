"""Staff alerts whose channels an admin chooses per alert type.

Handoff, SLA and health alerts keep their own channel rules and are not listed here.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.services.discord_notify_service import discord_notify_service
from app.services.notify_settlement import dispatch_with_settlement, format_pdpa_safe_alert
from app.services.settings_service import SettingsService
from app.services.staff_line_oa_service import staff_line_oa_service
from app.services.telegram_service import telegram_service

logger = logging.getLogger(__name__)

CHANNELS = ("line", "telegram", "discord")
REQUEST_SUPPLEMENT = "request_supplement"
ALERT_TYPES = (REQUEST_SUPPLEMENT,)


def _setting_key(alert_type: str) -> str:
    return f"staff_alert_channels:{alert_type}"


async def enabled_channels(db: AsyncSession, alert_type: str) -> tuple[str, ...]:
    """Every channel until an admin saves a choice."""
    stored = await SettingsService.get_setting(db, _setting_key(alert_type), ",".join(CHANNELS))
    chosen = set(stored.split(","))
    return tuple(channel for channel in CHANNELS if channel in chosen)


async def save_channels(db: AsyncSession, alert_type: str, channels: Iterable[str]) -> None:
    """Commits."""
    await SettingsService.set_setting(db, _setting_key(alert_type), ",".join(channels))


async def channel_sender(db: AsyncSession, channel: str, text: str) -> Callable[[], Awaitable[object]] | None:
    """A ready send for one channel, or None when it is not connected."""
    if channel == "telegram":
        await telegram_service.load_credentials(db)
        if not (telegram_service.bot_token and telegram_service.chat_id):
            return None
        return partial(telegram_service.send_alert_message, text, db)
    service = {"line": staff_line_oa_service, "discord": discord_notify_service}[channel]
    config = await service.load_config(db)
    return None if config is None else partial(service.send_alert, text, config)


async def send_staff_alert(alert_type: str, text: str) -> None:
    """Send on the channels chosen for this type. Never raises."""
    try:
        async with AsyncSessionLocal() as db:
            senders = {}
            for channel in await enabled_channels(db, alert_type):
                if send := await channel_sender(db, channel, text):
                    senders[channel] = send
            await dispatch_with_settlement(senders)
    except Exception as exc:
        logger.error("Staff alert failed type=%s error=%s", alert_type, type(exc).__name__)


async def notify_request_supplement(request_id: int, photo_count: int) -> None:
    text = format_pdpa_safe_alert(
        REQUEST_SUPPLEMENT, summary=f"request=#{request_id} photos={photo_count}"
    )
    await send_staff_alert(REQUEST_SUPPLEMENT, text)
