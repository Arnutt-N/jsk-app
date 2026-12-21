"""Optional secondary LINE OA notifier for staff alerts (PDPA-safe)."""
from __future__ import annotations

import logging

import httpx

from app.core.config import settings
from app.core.http_timeouts import DEFAULT_TIMEOUT
from app.services.delivery_outcome import DeliveryOutcome
from app.services.notify_settlement import redact_citizen_pii

logger = logging.getLogger(__name__)

_LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"


class StaffLineOAService:
    @staticmethod
    def is_configured() -> bool:
        return bool(
            settings.STAFF_LINE_OA_ENABLED
            and settings.STAFF_LINE_OA_CHANNEL_ACCESS_TOKEN.strip()
            and settings.STAFF_LINE_OA_TARGET_ID.strip()
        )

    async def send_alert(
        self,
        text: str,
        *,
        retry_key: str | None = None,
    ) -> DeliveryOutcome:
        if not self.is_configured():
            return DeliveryOutcome.NOT_SENT

        safe_text = redact_citizen_pii(text)[:4000]
        headers = {
            "Authorization": f"Bearer {settings.STAFF_LINE_OA_CHANNEL_ACCESS_TOKEN.strip()}",
            "Content-Type": "application/json",
        }
        if retry_key:
            headers["X-Line-Retry-Key"] = retry_key
        payload = {
            "to": settings.STAFF_LINE_OA_TARGET_ID.strip(),
            "messages": [{"type": "text", "text": safe_text}],
        }

        try:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
                response = await client.post(_LINE_PUSH_URL, headers=headers, json=payload)
            if 200 <= response.status_code < 300:
                return DeliveryOutcome.SENT
            if 400 <= response.status_code < 500:
                logger.warning("Staff LINE OA alert rejected status=%s", response.status_code)
                return DeliveryOutcome.NOT_SENT
            logger.warning("Staff LINE OA alert uncertain status=%s", response.status_code)
            return DeliveryOutcome.UNKNOWN
        except Exception as exc:
            logger.warning("Staff LINE OA alert error: %s", exc)
            return DeliveryOutcome.UNKNOWN


staff_line_oa_service = StaffLineOAService()
