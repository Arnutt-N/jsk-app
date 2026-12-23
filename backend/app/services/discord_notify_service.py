"""Optional Discord webhook notifier for staff alerts (PDPA-safe)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.http_timeouts import DEFAULT_TIMEOUT
from app.models.credential import Provider
from app.services.credential_service import credential_service
from app.services.delivery_outcome import DeliveryOutcome
from app.services.notify_settlement import redact_citizen_pii

logger = logging.getLogger(__name__)

_WEBHOOK_HOSTS = frozenset({"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"})


def is_discord_webhook_url(url: str) -> bool:
    """True only for an https Discord webhook, so a saved URL cannot aim the server elsewhere."""
    if "\\" in url or ".." in url:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in _WEBHOOK_HOSTS
        and port in (None, 443)
        and parts.username is None
        and parts.password is None
        and parts.path.startswith("/api/webhooks/")
    )


@dataclass(frozen=True)
class DiscordTarget:
    url: str
    source: str


class DiscordNotifyService:
    async def load_config(self, db: AsyncSession) -> DiscordTarget | None:
        """The saved webhook, else the env one. None when neither is usable."""
        saved = await credential_service.saved_secrets(Provider.DISCORD, db)
        url = (saved or {}).get("webhook_url", "")
        if is_discord_webhook_url(url):
            return DiscordTarget(url, "saved")
        url = settings.DISCORD_WEBHOOK_URL.strip()
        if settings.DISCORD_WEBHOOK_ENABLED and url:
            return DiscordTarget(url, "env")
        return None

    async def send_alert(self, text: str, config: DiscordTarget) -> DeliveryOutcome:
        safe_text = redact_citizen_pii(text)[:2000]
        try:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
                response = await client.post(config.url, json={"content": safe_text})
            if 200 <= response.status_code < 300:
                return DeliveryOutcome.SENT
            if 400 <= response.status_code < 500:
                logger.warning("Discord webhook rejected status=%s", response.status_code)
                return DeliveryOutcome.NOT_SENT
            logger.warning("Discord webhook uncertain status=%s", response.status_code)
            return DeliveryOutcome.UNKNOWN
        except Exception as exc:
            # The message of an HTTP error can carry the webhook URL, which is a secret.
            logger.warning("Discord webhook error: %s", type(exc).__name__)
            return DeliveryOutcome.UNKNOWN


discord_notify_service = DiscordNotifyService()
