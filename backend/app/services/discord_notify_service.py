"""Optional Discord webhook notifier for staff alerts (PDPA-safe)."""
from __future__ import annotations

import logging

import httpx

from app.core.config import settings
from app.core.http_timeouts import DEFAULT_TIMEOUT
from app.services.delivery_outcome import DeliveryOutcome
from app.services.notify_settlement import redact_citizen_pii

logger = logging.getLogger(__name__)


class DiscordNotifyService:
    @staticmethod
    def is_configured() -> bool:
        return bool(
            settings.DISCORD_WEBHOOK_ENABLED
            and settings.DISCORD_WEBHOOK_URL.strip()
        )

    async def send_alert(self, text: str) -> DeliveryOutcome:
        if not self.is_configured():
            return DeliveryOutcome.NOT_SENT

        safe_text = redact_citizen_pii(text)[:2000]
        try:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
                response = await client.post(
                    settings.DISCORD_WEBHOOK_URL.strip(),
                    json={"content": safe_text},
                )
            if 200 <= response.status_code < 300:
                return DeliveryOutcome.SENT
            if 400 <= response.status_code < 500:
                logger.warning("Discord webhook rejected status=%s", response.status_code)
                return DeliveryOutcome.NOT_SENT
            logger.warning("Discord webhook uncertain status=%s", response.status_code)
            return DeliveryOutcome.UNKNOWN
        except Exception as exc:
            logger.warning("Discord webhook error: %s", exc)
            return DeliveryOutcome.UNKNOWN


discord_notify_service = DiscordNotifyService()
