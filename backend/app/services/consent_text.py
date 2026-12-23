"""The PDPA sentence citizens agree to, and the version each consent records."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings_service import SettingsService

SETTING_KEY = "PDPA_CONSENT_TEXT"
DEFAULT_TEXT = (
    "ข้อมูลของท่านจะถูกใช้เพื่อการวิเคราะห์และดำเนินการให้ความช่วยเหลือโดยบุคลากรของรัฐ"
    "ที่เกี่ยวข้องเท่านั้น ภายใต้กฎหมายคุ้มครองข้อมูลส่วนบุคคล (PDPA)"
)
DEFAULT_VERSION = "liff-pdpa-1"
VERSION_PATTERN = r"^(liff-pdpa-1|pdpa-[0-9a-f]{12})$"
MAX_LENGTH = 1000


@dataclass(frozen=True)
class Consent:
    text: str
    version: str


def consent_for(text: str) -> Consent:
    if text == DEFAULT_TEXT:
        return Consent(text, DEFAULT_VERSION)
    return Consent(text, f"pdpa-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]}")


async def load_consent(db: AsyncSession) -> Consent:
    return consent_for(await SettingsService.get_setting(db, SETTING_KEY, DEFAULT_TEXT))


async def save_text(db: AsyncSession, text: str) -> None:
    """Commits."""
    await SettingsService.set_setting(db, SETTING_KEY, text)


def liff_consent(version: str) -> dict:
    """What a LIFF submission stores about the sentence it showed."""
    return {
        "version": version,
        "action": "LIFF submit",
        "at": datetime.now(timezone.utc).isoformat(),
        "channel": "LIFF",
    }
