from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import verify_env
import verify_schema_extended


def _valid_prod_env() -> dict[str, str]:
    return {
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql+asyncpg://app:pw@db.internal:5432/jsk",
        "REDIS_URL": "redis://cache.internal:6379/0",
        "DEV_AUTH_BYPASS": "false",
        "SECRET_KEY": "k1-" + "a" * 36,
        "ENCRYPTION_KEY": base64.urlsafe_b64encode(b"2" * 32).decode(),
        "LINE_ID_HMAC_KEY": "k3-" + "c" * 36,
        "LINE_CHANNEL_SECRET": "k4-" + "d" * 36,
        "LINE_CHANNEL_ACCESS_TOKEN": "k5-" + "e" * 36,
        "LINE_LOGIN_CHANNEL_ID": "2000123456",
    }


def _codes(violations: list[verify_env.EnvViolation]) -> set[tuple[str, str]]:
    return {(v.key, v.code) for v in violations}


def test_clean_production_env_passes():
    assert verify_env.validate_env(_valid_prod_env()) == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SECRET_KEY", "changeme_" + "x" * 32),
        ("ENCRYPTION_KEY", "your-fernet-key-" + "x" * 24),
        ("LINE_CHANNEL_SECRET", "example_secret_value"),
        ("LINE_ID_HMAC_KEY", "secret_key"),
    ],
)
def test_placeholder_values_rejected(key, value):
    env = _valid_prod_env()
    env[key] = value
    assert (key, "PLACEHOLDER_VALUE") in _codes(verify_env.validate_env(env))


@pytest.mark.parametrize("key", ["SECRET_KEY", "ENCRYPTION_KEY", "LINE_ID_HMAC_KEY"])
def test_short_keys_rejected(key):
    env = _valid_prod_env()
    env[key] = "z" * 31
    violations = verify_env.validate_env(env)
    assert (key, "SHORT_KEY") in _codes(violations)
    assert all("31" not in v.message for v in violations)


def test_invalid_fernet_encryption_key_rejected_in_prod():
    env = _valid_prod_env()
    env["ENCRYPTION_KEY"] = "not-a-valid-fernet-key-" + "x" * 20
    assert ("ENCRYPTION_KEY", "INVALID_FORMAT") in _codes(
        verify_env.validate_env(env)
    )


def test_cross_purpose_key_reuse_rejected():
    env = _valid_prod_env()
    shared = "r" * 40
    env["SECRET_KEY"] = shared
    env["ENCRYPTION_KEY"] = shared
    env["LINE_ID_HMAC_KEY"] = shared
    violations = verify_env.validate_env(env)
    reused = [v for v in violations if v.code == "KEY_REUSED"]
    assert len(reused) == 1
    assert "SECRET_KEY" in reused[0].key
    assert "ENCRYPTION_KEY" in reused[0].key
    assert "LINE_ID_HMAC_KEY" in reused[0].key
    assert shared not in reused[0].message


def test_half_configured_line_pair_detected_in_dev():
    env = {
        "ENVIRONMENT": "development",
        "DATABASE_URL": "postgresql+asyncpg://local:pw@127.0.0.1:5432/jsk",
        "SECRET_KEY": "s" * 40,
        "LINE_CHANNEL_ACCESS_TOKEN": "t" * 40,
    }
    assert ("LINE_CHANNEL_SECRET", "HALF_CONFIGURED") in _codes(
        verify_env.validate_env(env)
    )


def test_half_configured_smtp_detected():
    env = _valid_prod_env()
    env["SMTP_FROM"] = "noreply@example.org"
    assert ("SMTP_HOST", "HALF_CONFIGURED") in _codes(verify_env.validate_env(env))

    env = _valid_prod_env()
    env["SMTP_HOST"] = "smtp.internal"
    assert ("SMTP_FROM", "HALF_CONFIGURED") in _codes(verify_env.validate_env(env))

    env = _valid_prod_env()
    env["SMTP_HOST"] = "smtp.internal"
    env["SMTP_FROM"] = "noreply@example.org"
    env["SMTP_USERNAME"] = "mailer"
    assert ("SMTP_PASSWORD", "HALF_CONFIGURED") in _codes(verify_env.validate_env(env))


def test_production_guards_flag_dev_bypass_local_redis_and_missing_keys():
    env = {
        "ENVIRONMENT": "",
        "DATABASE_URL": "postgresql+asyncpg://app:pw@db.internal:5432/jsk",
        "REDIS_URL": "redis://localhost:6379/0",
        "DEV_AUTH_BYPASS": "true",
        "SECRET_KEY": "s" * 40,
    }
    found = _codes(verify_env.validate_env(env))
    assert ("DEV_AUTH_BYPASS", "UNSAFE_PROD_FLAG") in found
    assert ("REDIS_URL", "LOCAL_REDIS_IN_PROD") in found
    for required_key in (
        "ENCRYPTION_KEY",
        "LINE_ID_HMAC_KEY",
        "LINE_CHANNEL_SECRET",
        "LINE_CHANNEL_ACCESS_TOKEN",
        "LINE_LOGIN_CHANNEL_ID",
    ):
        assert (required_key, "MISSING_REQUIRED") in found


def test_cli_never_leaks_secret_values(tmp_path: Path, capsys):
    canary_placeholder = "changeme_CANARY_777"
    canary_short = "short_CANARY_888"
    canary_reused = "reused_CANARY_999_01234567890123456789"
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "\n".join(
            [
                "ENVIRONMENT=production",
                "DATABASE_URL=postgresql+asyncpg://u:db_CANARY_111@db.internal:5432/jsk",
                "REDIS_URL=redis://127.0.0.1:6379/0",
                f"SECRET_KEY={canary_reused}",
                f"ENCRYPTION_KEY={canary_reused}",
                f"LINE_ID_HMAC_KEY={canary_short}",
                f"LINE_CHANNEL_SECRET={canary_placeholder}",
                "LINE_CHANNEL_ACCESS_TOKEN=tok_CANARY_222_" + "x" * 24,
                "LINE_LOGIN_CHANNEL_ID=2000123456",
            ]
        ),
        encoding="utf-8",
    )

    rc = verify_env.main(["--env-file", str(env_file), "--mode", "production"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert rc == 1
    assert "[FAIL]" in combined
    for canary in (
        canary_placeholder,
        canary_short,
        canary_reused,
        "db_CANARY_111",
        "tok_CANARY_222",
    ):
        assert canary not in combined


class _FakeResult:
    def __init__(self, rows=None, scalar_val=None):
        self._rows = rows or []
        self._scalar = scalar_val

    def fetchall(self):
        return list(self._rows)

    def scalar(self):
        return self._scalar


class _FakeSchemaDB:
    def __init__(self, invalid_indexes=None, unvalidated_constraints=None):
        self.invalid_indexes = invalid_indexes or []
        self.unvalidated_constraints = unvalidated_constraints or []

    async def execute(self, stmt):
        sql = str(stmt).lower()
        if "information_schema.columns" in sql:
            return _FakeResult(
                rows=[
                    ("priority",),
                    ("due_date",),
                    ("completed_at",),
                    ("assigned_by_id",),
                ]
            )
        if "information_schema.tables" in sql:
            return _FakeResult(scalar_val=1)
        if "pg_index" in sql:
            return _FakeResult(rows=self.invalid_indexes)
        if "pg_constraint" in sql:
            return _FakeResult(rows=self.unvalidated_constraints)
        raise AssertionError(f"unexpected query: {sql}")


@pytest.mark.asyncio
async def test_collect_schema_health_passes_when_catalog_clean():
    lines, ok = await verify_schema_extended.collect_schema_health(_FakeSchemaDB())
    assert ok is True
    assert any("indisvalid = false): 0 (OK)" in line for line in lines)
    assert any("convalidated = false): 0 (OK)" in line for line in lines)


@pytest.mark.asyncio
async def test_collect_schema_health_fails_on_invalid_index():
    lines, ok = await verify_schema_extended.collect_schema_health(
        _FakeSchemaDB(invalid_indexes=[("bookings", "ix_bookings_broken")])
    )
    assert ok is False
    assert any("INVALID INDEX: bookings.ix_bookings_broken" in line for line in lines)


@pytest.mark.asyncio
async def test_collect_schema_health_fails_on_unvalidated_constraint():
    lines, ok = await verify_schema_extended.collect_schema_health(
        _FakeSchemaDB(unvalidated_constraints=[("bookings", "ck_bookings_pos", "c")])
    )
    assert ok is False
    assert any(
        "UNVALIDATED CONSTRAINT: bookings.ck_bookings_pos (c)" in line
        for line in lines
    )
