from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from _cli_utils import emit_report, ensure_backend_on_path, resolve_output_path

ensure_backend_on_path()

from scripts._script_safety import print_script_header  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify service-request related schema additions.")
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional path to write the verification report. Defaults to stdout only.",
    )
    return parser


async def collect_schema_health(db) -> tuple[list[str], bool]:
    from sqlalchemy import text

    output: list[str] = []
    ok = True

    result = await db.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='service_requests'"
        )
    )
    columns = [row[0] for row in result.fetchall()]
    output.append(f"service_requests columns: {columns}")

    for column in ["priority", "due_date", "completed_at", "assigned_by_id"]:
        if column in columns:
            output.append(f"Column '{column}' exists.")
        else:
            output.append(f"Column '{column}' is MISSING.")
            ok = False

    result = await db.execute(
        text(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_name='request_comments'"
        )
    )
    if result.scalar() > 0:
        output.append("Table 'request_comments' exists.")
    else:
        output.append("Table 'request_comments' is MISSING.")
        ok = False

    invalid_idx_result = await db.execute(
        text(
            "SELECT tbl.relname AS table_name, idx.relname AS index_name "
            "FROM pg_index i "
            "JOIN pg_class idx ON idx.oid = i.indexrelid "
            "JOIN pg_class tbl ON tbl.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
            "WHERE n.nspname = 'public' AND i.indisvalid = false "
            "ORDER BY tbl.relname, idx.relname"
        )
    )
    invalid_indexes = invalid_idx_result.fetchall()
    if invalid_indexes:
        ok = False
        for table_name, index_name in invalid_indexes:
            output.append(f"INVALID INDEX: {table_name}.{index_name}")
    else:
        output.append("Invalid indexes (pg_index.indisvalid = false): 0 (OK)")

    unvalidated_result = await db.execute(
        text(
            "SELECT tbl.relname AS table_name, con.conname, con.contype "
            "FROM pg_constraint con "
            "JOIN pg_class tbl ON tbl.oid = con.conrelid "
            "JOIN pg_namespace n ON n.oid = tbl.relnamespace "
            "WHERE n.nspname = 'public' "
            "AND con.contype IN ('c', 'f') "
            "AND con.convalidated = false "
            "ORDER BY tbl.relname, con.conname"
        )
    )
    unvalidated = unvalidated_result.fetchall()
    if unvalidated:
        ok = False
        for table_name, conname, contype in unvalidated:
            output.append(f"UNVALIDATED CONSTRAINT: {table_name}.{conname} ({contype})")
    else:
        output.append(
            "Unvalidated CHECK/FK constraints (pg_constraint.convalidated = false): 0 (OK)"
        )

    return output, ok


async def collect_report_lines() -> tuple[list[str], bool]:
    from app.db.session import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            return await collect_schema_health(db)
    except Exception as exc:
        return [f"Error during verification: {exc}"], False


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    output_path = resolve_output_path(args.output)
    print_script_header("Verify extended request schema", apply=False)
    lines, ok = asyncio.run(collect_report_lines())
    emit_report(lines, output_path)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
