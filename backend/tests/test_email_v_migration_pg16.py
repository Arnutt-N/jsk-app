"""PG16 fresh-install and incremental-upgrade parity tests for canonical email (01)."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.email import EMAIL_WHITESPACE_SQL, email_matches, normalize_email
from app.models.broadcast import Broadcast  # noqa: F401
from app.models.user import User, UserRole

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261129_01_fix_email_v_index_and_broadcast_integrity.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("_email_bc_mig", MIGRATION_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_python_normalize_email_handles_vertical_tab_and_preserves_v():
    assert normalize_email("\x0bVeraV@Example.COM\v") == "verav@example.com"
    assert normalize_email("era@x.com") == "era@x.com"
    assert normalize_email("v@x.com") == "v@x.com"
    assert normalize_email(" \t\n\r\f\v ") is None


@pytest.mark.asyncio
async def test_pg16_fresh_install_email_index_and_generic_plan():
    schema = f"test_email_fresh_{uuid.uuid4().hex[:8]}"
    engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))

        async with engine.connect() as conn:
            await conn.execute(text(f"SET search_path TO {schema}"))
            await conn.execute(text("CREATE TABLE organizations (id SERIAL PRIMARY KEY, name VARCHAR)"))
            await conn.run_sync(User.__table__.create)

            for addr in ("vera@x.com", "era@x.com", "verav@x.com", "v@x.com"):
                await conn.execute(
                    text("INSERT INTO users (username, email, role) VALUES (:u, :e, 'ADMIN')"),
                    {"u": addr.split("@")[0], "e": addr},
                )
            await conn.execute(
                text("INSERT INTO users (username, email, role) VALUES ('vtab', :e, 'ADMIN')"),
                {"e": "\x0bmixed@x.com\x0b"},
            )
            await conn.commit()

            matched = (
                await conn.execute(
                    select(User.username).where(
                        User.role.in_([UserRole.ADMIN]),
                        email_matches(User.email, " \x0bMIXED@X.com\v "),
                    )
                )
            ).scalars().all()
            assert matched == ["vtab"]

            vera_only = (
                await conn.execute(select(User.email).where(email_matches(User.email, "vera@x.com")))
            ).scalars().all()
            assert vera_only == ["vera@x.com"]

            with pytest.raises(IntegrityError):
                await conn.execute(
                    text("INSERT INTO users (username, email, role) VALUES ('dup', :e, 'ADMIN')"),
                    {"e": "\x0bVERA@X.COM\t"},
                )
                await conn.commit()
            await conn.rollback()

            await conn.execute(text(f"SET search_path TO {schema}"))
            await conn.execute(
                text(
                    "INSERT INTO users (username, email, role) "
                    "SELECT 'bulk_' || g, 'bulk_' || g || '@example.org', 'USER' "
                    "FROM generate_series(1, 1500) AS g"
                )
            )
            await conn.commit()
            await conn.execute(text("ANALYZE users"))
            await conn.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
            await conn.execute(text("SET LOCAL enable_seqscan = off"))
            plan_lines = (
                await conn.execute(
                    text(
                        "EXPLAIN SELECT id FROM users "
                        f"WHERE email IS NOT NULL AND lower(btrim(email, {EMAIL_WHITESPACE_SQL})) = :target"
                    ),
                    {"target": "bulk_42@example.org"},
                )
            ).scalars().all()
            assert any("uq_users_email_lower" in line for line in plan_lines), plan_lines
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_incremental_upgrade_repairs_index_preserves_v_and_quarantines_schedules():
    mig = _load_migration()
    schema = f"test_email_inc_{uuid.uuid4().hex[:8]}"
    engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
    old_ws = r"E' \t\n\r\f\v'"
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.execute(text(f"SET search_path TO {schema}"))
            await conn.execute(text("CREATE TABLE users (id SERIAL PRIMARY KEY, username VARCHAR, email VARCHAR)"))
            await conn.execute(
                text(
                    f"CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(btrim(email, {old_ws}))) "
                    "WHERE email IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE TYPE broadcaststatus AS ENUM "
                    "('DRAFT','SCHEDULED','SENDING','COMPLETED','FAILED','CANCELLED','INVALID','UNKNOWN')"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE broadcasts ("
                    "  id SERIAL PRIMARY KEY,"
                    "  status broadcaststatus NOT NULL,"
                    "  scheduled_at TIMESTAMPTZ,"
                    "  scheduled_content_snapshot JSONB"
                    ")"
                )
            )
            for u, e in (
                ("u_vera", "vera@x.com"),
                ("u_vtab", "\x0bClean@Example.COM\x0b"),
                ("u_blank", " \x0b\t "),
            ):
                await conn.execute(
                    text("INSERT INTO users (username, email) VALUES (:u, :e)"),
                    {"u": u, "e": e},
                )
            await conn.commit()

            # Prove the broken E'\v' index treated 'vera@x.com' as 'era@x.com' pre-upgrade
            with pytest.raises(IntegrityError):
                await conn.execute(
                    text("INSERT INTO users (username, email) VALUES ('u_era_pre', 'era@x.com')")
                )
                await conn.commit()
            await conn.rollback()
            await conn.execute(text(f"SET search_path TO {schema}"))

            await conn.execute(
                text(
                    "INSERT INTO broadcasts (status, scheduled_at, scheduled_content_snapshot) VALUES "
                    "('SCHEDULED', now() + interval '1 hour', NULL),"
                    "('SCHEDULED', now() + interval '2 hour', '[{\"type\":\"text\",\"text\":\"ok\"}]'::jsonb)"
                )
            )
            await conn.commit()

            def _run_mig(sync_conn):
                ctx = MigrationContext.configure(sync_conn)
                with Operations.context(ctx):
                    mig.upgrade()

            await conn.run_sync(_run_mig)
            await conn.commit()

            # Post-repair: distinct v-boundary addresses coexist cleanly
            for u, e in (
                ("u_era", "era@x.com"),
                ("u_verav", "verav@x.com"),
                ("u_v", "v@x.com"),
            ):
                await conn.execute(
                    text("INSERT INTO users (username, email) VALUES (:u, :e)"),
                    {"u": u, "e": e},
                )
            await conn.commit()

            stored = dict((await conn.execute(text("SELECT username, email FROM users"))).fetchall())
            assert stored["u_vera"] == "vera@x.com"
            assert stored["u_era"] == "era@x.com"
            assert stored["u_verav"] == "verav@x.com"
            assert stored["u_v"] == "v@x.com"
            assert stored["u_vtab"] == "clean@example.com"
            assert stored["u_blank"] is None

            with pytest.raises(IntegrityError):
                await conn.execute(
                    text("INSERT INTO users (username, email) VALUES ('dup2', :e)"),
                    {"e": "\x0bERA@X.COM\x0b"},
                )
                await conn.commit()
            await conn.rollback()

            await conn.execute(text(f"SET search_path TO {schema}"))
            bc_rows = (
                await conn.execute(
                    text("SELECT status::text, scheduled_content_snapshot IS NOT NULL FROM broadcasts ORDER BY id")
                )
            ).fetchall()
            assert bc_rows == [("INVALID", False), ("SCHEDULED", True)]

            idx_defs = dict(
                (
                    await conn.execute(
                        text(
                            "SELECT indexname, indexdef FROM pg_indexes "
                            "WHERE schemaname = :s AND tablename IN ('users', 'broadcasts')"
                        ),
                        {"s": schema},
                    )
                ).fetchall()
            )
            assert "ix_broadcasts_scheduled_due" in idx_defs
            assert "SCHEDULED" in idx_defs["ix_broadcasts_scheduled_due"]
            assert "chr(11)" in idx_defs["uq_users_email_lower"]
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg16_upgrade_aborts_loudly_without_printing_email_on_duplicate_group():
    mig = _load_migration()
    schema = f"test_email_dup_{uuid.uuid4().hex[:8]}"
    engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
    old_ws = r"E' \t\n\r\f\v'"
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.execute(text(f"SET search_path TO {schema}"))
            await conn.execute(text("CREATE TABLE users (id SERIAL PRIMARY KEY, username VARCHAR, email VARCHAR)"))
            await conn.execute(
                text(
                    f"CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(btrim(email, {old_ws}))) "
                    "WHERE email IS NOT NULL"
                )
            )
            await conn.execute(
                text("INSERT INTO users (username, email) VALUES ('a', 'alice@example.com'), ('b', :b)"),
                {"b": "\x0bALICE@example.com\x0b"},
            )
            await conn.commit()

            def _run_mig(sync_conn):
                ctx = MigrationContext.configure(sync_conn)
                with Operations.context(ctx):
                    mig.upgrade()

            with pytest.raises(RuntimeError, match="1 duplicate group"):
                await conn.run_sync(_run_mig)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
