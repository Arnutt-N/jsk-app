"""Who the LINE chat intake answers.

LINE_CHAT_INTAKE_ENABLED opens it to everyone. While that is off, it answers only the
accounts named in LINE_CHAT_INTAKE_TEST_USER_IDS, so it can be tried on real LINE first.
"""

from __future__ import annotations

import logging
import re

from app.core.config import settings
from app.services.user_identity_service import line_id_hash

logger = logging.getLogger(__name__)

_LINE_USER_ID = re.compile(r"U[0-9a-f]{32}")


def _listed() -> tuple[list[str], int]:
    """The listed LINE user IDs, and how many entries are not one."""
    entries = [entry.strip() for entry in settings.LINE_CHAT_INTAKE_TEST_USER_IDS.split(",")]
    entries = [entry for entry in entries if entry]
    accounts = [entry for entry in entries if _LINE_USER_ID.fullmatch(entry)]
    return accounts, len(entries) - len(accounts)


def intake_open_for(line_user_id_hash: str | None) -> bool:
    if settings.LINE_CHAT_INTAKE_ENABLED:
        return True
    accounts, _ = _listed()
    return line_user_id_hash in map(line_id_hash, accounts)


def log_intake_access() -> None:
    """Say at startup who the intake answers. Counts only, never the IDs.

    Warnings, because the server configures no logging and drops anything lower.
    """
    if settings.LINE_CHAT_INTAKE_ENABLED:
        logger.warning("LINE chat intake is open to everyone")
        return
    accounts, rejected = _listed()
    if accounts:
        logger.warning("LINE chat intake is open to %d test account(s)", len(accounts))
    if rejected:
        logger.warning(
            "LINE_CHAT_INTAKE_TEST_USER_IDS: ignored %d entries that are not LINE user IDs", rejected
        )
