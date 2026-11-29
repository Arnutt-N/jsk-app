"""Count-only preflight check for database rollout and data hygiene.

Reports aggregate row counts without printing emails, identifiers, or secrets.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import text

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.email import EMAIL_WHITESPACE_SQL  # noqa: E402
from app.db.session import AsyncSessionLocal  # noqa: E402


async def collect_preflight_counts() -> dict[str, int]:
    ws = EMAIL_WHITESPACE_SQL
    async with AsyncSessionLocal() as db:
        email_counts = (
            await db.execute(
                text(
                    "SELECT "
                    "  count(*) FILTER (WHERE email IS NOT NULL) AS users_with_email, "
                    "  count(*) FILTER ("
                    "    WHERE email IS NOT NULL AND ("
                    "      split_part(email, '@', 1) LIKE 'v%' "
                    "      OR split_part(email, '@', 1) LIKE '%v'"
                    "    )"
                    "  ) AS boundary_v_emails, "
                    "  count(*) FILTER ("
                    "    WHERE email IS NOT NULL AND strpos(email, chr(11)) > 0"
                    "  ) AS vertical_tab_emails, "
                    "  count(*) FILTER ("
                    f"    WHERE email IS NOT NULL AND btrim(email, {ws}) = ''"
                    "  ) AS blank_whitespace_emails "
                    "FROM users"
                )
            )
        ).mappings().one()

        dup_groups = (
            await db.execute(
                text(
                    "SELECT count(*) FROM ("
                    f"  SELECT lower(btrim(email, {ws})) FROM users "
                    f"  WHERE email IS NOT NULL AND btrim(email, {ws}) <> '' "
                    "  GROUP BY 1 HAVING count(*) > 1"
                    ") AS groups"
                )
            )
        ).scalar_one()

        legacy_scheduled = (
            await db.execute(
                text(
                    "SELECT count(*) FROM broadcasts "
                    "WHERE status = 'SCHEDULED' AND scheduled_content_snapshot IS NULL"
                )
            )
        ).scalar_one()

        unprocessed_effects = (
            await db.execute(
                text("SELECT count(*) FROM webhook_effects WHERE processed_at IS NULL")
            )
        ).scalar_one()

        unresolved_reminders = (
            await db.execute(
                text(
                    "SELECT count(*) FROM bookings "
                    "WHERE reminder_claimed_at IS NOT NULL OR reminder_failed_at IS NOT NULL"
                )
            )
        ).scalar_one()

    return {
        "users_with_email": int(email_counts["users_with_email"]),
        "boundary_v_emails": int(email_counts["boundary_v_emails"]),
        "vertical_tab_emails": int(email_counts["vertical_tab_emails"]),
        "blank_whitespace_emails": int(email_counts["blank_whitespace_emails"]),
        "duplicate_canonical_email_groups": int(dup_groups),
        "legacy_scheduled_without_snapshot": int(legacy_scheduled),
        "unprocessed_webhook_effects": int(unprocessed_effects),
        "bookings_with_reminder_state": int(unresolved_reminders),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Count-only preflight check (zero PII).")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if blockers exist.")
    args = parser.parse_args(argv)
    counts = asyncio.run(collect_preflight_counts())
    print(json.dumps(counts, indent=2))
    if args.strict and (
        counts["duplicate_canonical_email_groups"] > 0
        or counts["legacy_scheduled_without_snapshot"] > 0
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
