"""Who the LINE chat intake answers.

The switch in the admin settings opens it to everyone. Until someone uses that switch, the
server setting LINE_CHAT_INTAKE_ENABLED decides. While it is off, the intake answers only the
accounts named in LINE_CHAT_INTAKE_TEST_USER_IDS, so it can be tried on real LINE first.
"""

from __future__ import annotations

import logging
import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.settings_service import SettingsService
from app.services.user_identity_service import line_id_hash

logger = logging.getLogger(__name__)

SWITCH_KEY = "LINE_CHAT_INTAKE_ENABLED"
_LINE_USER_ID = re.compile(r"U[0-9a-f]{32}")


def _listed() -> tuple[list[str], int]:
    """The listed LINE user IDs, and how many entries are not one."""
    entries = [entry.strip() for entry in settings.LINE_CHAT_INTAKE_TEST_USER_IDS.split(",")]
    entries = [entry for entry in entries if entry]
    accounts = [entry for entry in entries if _LINE_USER_ID.fullmatch(entry)]
    return accounts, len(entries) - len(accounts)


def listed_account_count() -> int:
    return len(_listed()[0])


async def is_switched_on(db: AsyncSession) -> bool:
    # str(): with no stored row the fallback is the boolean server setting.
    return str(await SettingsService.get_setting(db, SWITCH_KEY)).lower() == "true"


async def save_switch(db: AsyncSession, enabled: bool) -> None:
    """Commits."""
    await SettingsService.set_setting(db, SWITCH_KEY, "true" if enabled else "false")


async def intake_open_for(db: AsyncSession, line_user_id_hash: str | None) -> bool:
    if not line_user_id_hash:
        return False
    accounts, _ = _listed()
    return line_user_id_hash in map(line_id_hash, accounts) or await is_switched_on(db)


async def log_intake_access(db: AsyncSession) -> None:
    """Say at startup who the intake answers. Counts only, never the IDs.

    Warnings, because the server configures no logging and drops anything lower.
    """
    if await is_switched_on(db):
        logger.warning("LINE chat intake is open to everyone")
        return
    accounts, rejected = _listed()
    if accounts:
        logger.warning("LINE chat intake is open to %d test account(s)", len(accounts))
    if rejected:
        logger.warning(
            "LINE_CHAT_INTAKE_TEST_USER_IDS: ignored %d entries that are not LINE user IDs", rejected
        )
