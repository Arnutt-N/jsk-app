"""Optional secondary LINE OA notifier for staff alerts (PDPA-safe)."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.http_timeouts import DEFAULT_TIMEOUT
from app.models.credential import Provider
from app.services.credential_service import credential_service
from app.services.delivery_outcome import DeliveryOutcome
from app.services.notify_settlement import redact_citizen_pii

logger = logging.getLogger(__name__)

_LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"


@dataclass(frozen=True)
class LineTarget:
    token: str
    target_id: str
    source: str


class StaffLineOAService:
    async def load_config(self, db: AsyncSession) -> LineTarget | None:
        """The saved channel, else the env one. None when neither is complete."""
        saved = await credential_service.saved_secrets(Provider.STAFF_LINE_OA, db) or {}
        token, target_id = saved.get("channel_access_token", ""), saved.get("target_id", "")
        if token and target_id:
            return LineTarget(token, target_id, "saved")
        return self.env_target()

    def env_target(self) -> LineTarget | None:
        token = settings.STAFF_LINE_OA_CHANNEL_ACCESS_TOKEN.strip()
        target_id = settings.STAFF_LINE_OA_TARGET_ID.strip()
        if settings.STAFF_LINE_OA_ENABLED and token and target_id:
            return LineTarget(token, target_id, "env")
        return None

    async def send_alert(
        self,
        text: str,
        config: LineTarget,
        *,
        retry_key: str | None = None,
    ) -> DeliveryOutcome:
        safe_text = redact_citizen_pii(text)[:4000]
        headers = {
            "Authorization": f"Bearer {config.token}",
            "Content-Type": "application/json",
        }
        if retry_key:
            headers["X-Line-Retry-Key"] = retry_key
        payload = {
            "to": config.target_id,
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
            logger.warning("Staff LINE OA alert error: %s", type(exc).__name__)
            return DeliveryOutcome.UNKNOWN


staff_line_oa_service = StaffLineOAService()
