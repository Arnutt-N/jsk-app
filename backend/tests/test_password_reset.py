import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, Request
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints import auth as auth_endpoints
from app.models.user import UserRole
from app.schemas.auth import ForgotPasswordRequest, ResetPasswordConfirm


class _Result:
    def __init__(self, value):
        self._value = value
        self.rowcount = value if isinstance(value, int) else 1

    def scalar_one_or_none(self):
        return None if isinstance(self._value, int) else self._value

    def scalar_one(self):
        value = self.scalar_one_or_none()
        if value is None:
            raise ValueError("no row")
        return value

    def scalars(self):
        return self

    def first(self):
        # F-009: the login lookup resolves via scalars().first(); this fake is
        # shared by auth-adjacent suites, so it must speak both shapes.
        return self.scalar_one_or_none()


class _FakeDB:
    def __init__(self, selects=None):
        self.added = []
        self.selects = list(selects or [])
        self.committed = False
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Result(self.selects.pop(0) if self.selects else None)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def rollback(self):
        pass

    async def commit(self):
        self.committed = True

    async def refresh(self, obj):
        pass


class _FakeRequest:
    class client:
        host = "testclient"


def _user_row(**overrides):
    base = {
        "id": 3,
        "username": "somying01",
        "email": "somying@example.com",
        "role": UserRole.AGENT,
        "display_name": "สมหญิง ใจดี",
        "hashed_password": "hashed",
        "is_active": True,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _token_row(**overrides):
    base = {
        "id": 1,
        "user_id": 3,
        "token_hash": "abc",
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=30),
        "used_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_forgot_password_sends_link_for_known_email():
    db = _FakeDB(selects=[_user_row()])
    with (
        patch.object(
            auth_endpoints.redis_client, "fixed_window_allow", return_value=True
        ),
        patch.object(
            auth_endpoints, "send_booking_email", new=AsyncMock(return_value=True)
        ) as mailer,
    ):
        auth_endpoints.settings.PUBLIC_APP_URL = "https://app.example.test"
        try:
            res = await auth_endpoints.forgot_password(
                ForgotPasswordRequest(username_or_email="somying@example.com"),
                cast(Request, _FakeRequest()),
                cast(AsyncSession, db),
            )
        finally:
            auth_endpoints.settings.PUBLIC_APP_URL = ""

    assert "ส่งลิงก์" in res["detail"]
    tokens = [o for o in db.added if type(o).__name__ == "PasswordResetToken"]
    assert len(tokens) == 1
    mailer.assert_awaited_once()
    assert mailer.await_args is not None
    to, subject, body = mailer.await_args.args
    assert to == "somying@example.com"
    assert "/reset-password?token=" in body


@pytest.mark.asyncio
async def test_forgot_password_same_answer_for_unknown_account():
    db = _FakeDB(selects=[None])
    with (
        patch.object(
            auth_endpoints.redis_client, "fixed_window_allow", return_value=True
        ),
        patch.object(
            auth_endpoints, "send_booking_email", new=AsyncMock(return_value=True)
        ) as mailer,
    ):
        res = await auth_endpoints.forgot_password(
            ForgotPasswordRequest(username_or_email="ghost@example.com"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db),
        )

    assert "ส่งลิงก์" in res["detail"]
    assert [o for o in db.added if type(o).__name__ == "PasswordResetToken"] == []
    mailer.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_consumes_token_once():
    raw = "test-token-value-1234567890"
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    record = _token_row(token_hash=token_hash)
    # New order: read the token, lock the user, then claim the token.
    db = _FakeDB(selects=[record, _user_row(), 1])

    with patch.object(
        auth_endpoints.redis_client, "fixed_window_allow", return_value=True
    ):
        res = await auth_endpoints.reset_password(
            ResetPasswordConfirm(token=raw, new_password="brandnew1"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db),
        )

    from sqlalchemy import Update

    assert "ตั้งรหัสผ่านใหม่แล้ว" in res["detail"]
    assert any(isinstance(s, Update) for s in db.statements)
    assert db.committed is True

    db2 = _FakeDB(selects=[0])
    with (
        patch.object(
            auth_endpoints.redis_client, "fixed_window_allow", return_value=True
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await auth_endpoints.reset_password(
            ResetPasswordConfirm(token=raw, new_password="another11"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db2),
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_reset_password_rejects_expired_token():
    raw = "expired-token-1234567890"
    db = _FakeDB(selects=[0])

    with (
        patch.object(
            auth_endpoints.redis_client, "fixed_window_allow", return_value=True
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await auth_endpoints.reset_password(
            ResetPasswordConfirm(token=raw, new_password="brandnew1"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db),
        )
    assert exc_info.value.status_code == 400
    assert "หมดอายุ" in exc_info.value.detail


@pytest.mark.asyncio
async def test_forgot_password_mints_nothing_without_public_url() -> None:
    db = _FakeDB(selects=[_user_row()])
    with (
        patch.object(
            auth_endpoints.redis_client, "fixed_window_allow", return_value=True
        ),
        patch.object(
            auth_endpoints, "send_booking_email", new=AsyncMock(return_value=True)
        ) as mailer,
    ):
        res = await auth_endpoints.forgot_password(
            ForgotPasswordRequest(username_or_email="somying@example.com"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db),
        )

    assert "ส่งลิงก์" in res["detail"]
    assert [o for o in db.added if type(o).__name__ == "PasswordResetToken"] == []
    mailer.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_is_rate_limited() -> None:
    db = _FakeDB(selects=[])

    with (
        patch.object(
            auth_endpoints.redis_client, "fixed_window_allow", return_value=False
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await auth_endpoints.reset_password(
            ResetPasswordConfirm(token="sometokenvalue123", new_password="brandnew1"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db),
        )
    assert exc_info.value.status_code == 429

# --- lock-order invariant (codex review 20261129 finding 10) ---------------
#
# Issuance inserts a token row whose FK takes a row-share lock on the account
# row. Completion locks the account first too. Both orders must be
# account-first, or issuance and completion deadlock on a crossed pair.

def _first_statement_touching(db: "_FakeDB", table: str):
    from sqlalchemy import Select

    for stmt in db.statements:
        if isinstance(stmt, Select) and table in str(stmt.compile(dialect=postgresql.dialect())):
            return stmt
    return None

@pytest.mark.asyncio
async def test_forgot_password_locks_the_account_before_touching_tokens():
    """Removing `for_update=True` from issuance reintroduces the lock cycle."""
    db = _FakeDB(selects=[_user_row()])
    with (
        patch.object(auth_endpoints.redis_client, "fixed_window_allow", return_value=True),
        patch.object(auth_endpoints, "send_booking_email", new=AsyncMock(return_value=True)),
    ):
        auth_endpoints.settings.PUBLIC_APP_URL = "https://app.example.test"
        try:
            await auth_endpoints.forgot_password(
                ForgotPasswordRequest(username_or_email="somying@example.com"),
                cast(Request, _FakeRequest()),
                cast(AsyncSession, db),
            )
        finally:
            auth_endpoints.settings.PUBLIC_APP_URL = ""

    user_stmt = _first_statement_touching(db, "FROM users")
    assert user_stmt is not None, "issuance must select the account row"
    sql = str(user_stmt.compile(dialect=postgresql.dialect())).upper()
    assert "FOR NO KEY UPDATE" in sql or "FOR KEY SHARE" in sql, (
        "issuance must lock the account row before deleting or inserting tokens"
    )

    # The lock must precede the first token statement.
    first_idx = db.statements.index(user_stmt)
    token_idx = next(
        (i for i, s in enumerate(db.statements)
         if "password_reset_tokens" in str(s.compile(dialect=postgresql.dialect()))),
        None,
    )
    assert token_idx is not None, "issuance must clean up expired tokens"
    assert first_idx < token_idx, "account lock must come before token writes"

@pytest.mark.asyncio
async def test_reset_password_locks_the_account_after_reading_the_token():
    """Completion reads the token unlocked, then locks the account: same order."""
    raw = "order-token-1234567890"
    db = _FakeDB(selects=[_token_row(token_hash=hashlib.sha256(raw.encode()).hexdigest()), _user_row(), 1])

    with patch.object(auth_endpoints.redis_client, "fixed_window_allow", return_value=True):
        await auth_endpoints.reset_password(
            ResetPasswordConfirm(token=raw, new_password="brandnew1"),
            cast(Request, _FakeRequest()),
            cast(AsyncSession, db),
        )

    token_read = _first_statement_touching(db, "password_reset_tokens")
    user_lock = next(
        (s for s in db.statements
         if "FROM users" in str(s.compile(dialect=postgresql.dialect()))
         and "FOR NO KEY UPDATE" in str(s.compile(dialect=postgresql.dialect())).upper()
         or ("FROM users" in str(s.compile(dialect=postgresql.dialect()))
             and "FOR KEY SHARE" in str(s.compile(dialect=postgresql.dialect())).upper())),
        None,
    )
    assert user_lock is not None, "completion must lock the account row"
    # A plain SELECT takes no row lock, so reading the token first is safe.
    assert db.statements.index(token_read) < db.statements.index(user_lock)
