"""The PDPA sentence citizens are shown, and the version each submission records.

The office collects on a legal basis, so this informs and never asks: no version, old or missing, blocks anyone.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings_service import SettingsService

SETTING_KEY = "PDPA_CONSENT_TEXT"
DEFAULT_TEXT = (
    "ข้อมูลของท่านใช้เพื่อดำเนินการตามเรื่องที่ยื่น "
    "อ่านรายละเอียดและสิทธิของท่านได้ในประกาศความเป็นส่วนตัว"
)
# Every default sentence shipped, oldest first. Append, never remove: open LIFF pages still send old ones.
BUILTIN_VERSIONS = ("liff-pdpa-1", "liff-pdpa-2", "liff-pdpa-3")
FIRST_VERSION, DEFAULT_VERSION = BUILTIN_VERSIONS[0], BUILTIN_VERSIONS[-1]
VERSION_PATTERN = rf"^({'|'.join(BUILTIN_VERSIONS)}|pdpa-[0-9a-f]{{12}})$"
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
