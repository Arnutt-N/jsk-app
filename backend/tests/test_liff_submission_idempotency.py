"""LIFF case submission must be idempotent per x-submission-id, on both forms.

Two POSTs with the same submission id from the same verified caller must return
the original case, not create a duplicate. A different id creates a second
case, a concurrent same-id race yields one row, and a different caller reusing
the id gets 409. Uses the real DB (unique index + IntegrityError replay), the
same surface as test_admin_bookings_idempotency.py.
"""

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps
from app.api.v1.endpoints import liff as liff_module
from app.core.config import settings
from app.models.debt_mediation import DebtMediationRequest
from app.models.service_request import SUBMISSION_ID_MAX_LENGTH, ServiceRequest
from app.models.user import User, UserRole
from app.schemas.debt_mediation_liff import DebtMediationCreate
from app.schemas.service_request_liff import ServiceRequestCreate
from app.services.consent_text import DEFAULT_VERSION, FIRST_VERSION
from app.services.user_identity_service import line_id_hash, populate_surrogate
from tests.test_contact_name_trio import _debt_kwargs

SUB_A = "UfidA00000000000000000000000001"
SUB_B = "UfidB00000000000000000000000001"
TOKEN_A = "tok-fid-A"
TOKEN_B = "tok-fid-B"
TOKEN_MAP = {TOKEN_A: SUB_A, TOKEN_B: SUB_B}


def _service_request_body(marker: str) -> dict:
    return {
        "topic_category": "ร้องเรียน/ร้องทุกข์",
        "description": f"pytest-fid-{marker}",
        "firstname": "ทดสอบ",
    }


def _debt_mediation_body(marker: str) -> dict:
    return _debt_kwargs(prefix="นาย", firstname="ทดสอบ", lastname="ส่งซ้ำ", counterparty_name=f"pytest-fid-{marker}")


@dataclass(frozen=True)
class Form:
    endpoint: str
    handler: Callable[..., Any]
    model: Any
    schema: Any
    body: Callable[[str], dict]


@pytest.fixture(
    params=[
        Form(
            "/api/v1/liff/service-requests",
            liff_module.create_service_request,
            ServiceRequest,
            ServiceRequestCreate,
            _service_request_body,
        ),
        Form(
            "/api/v1/liff/debt-mediation",
            liff_module.create_debt_mediation_request,
            DebtMediationRequest,
            DebtMediationCreate,
            _debt_mediation_body,
        ),
    ],
    ids=["service_request", "debt_mediation"],
)
def form(request) -> Form:
    return request.param


def _fresh_engine():
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


def _patch_line_verify(monkeypatch) -> None:
    fake_client = MagicMock()

    async def _post(url, **kwargs):
        token = (kwargs.get("data") or {}).get("id_token")
        if token not in TOKEN_MAP:
            resp = MagicMock()
            resp.status_code = 401
            resp.text = "bad token"
            return resp
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"sub": TOKEN_MAP[token]}
        return resp

    fake_client.post = _post
    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=fake_client)
    fake_cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(liff_module.httpx, "AsyncClient", MagicMock(return_value=fake_cm))


async def _seed_user(sub: str, suffix: str) -> int:
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as session:
            # Reuse a prior run's row if present (unique username/hash), so a
            # crashed test does not poison the next run.
            from app.services.user_identity_service import resolve_by_line_id

            existing = await resolve_by_line_id(session, sub)
            if existing is not None:
                return existing.id
            user = User(
                username=f"px-fid-{suffix}-{uuid.uuid4().hex[:8]}",
                display_name="PX FID",
                role=UserRole.USER,
                is_active=True,
            )
            populate_surrogate(user, sub)
            session.add(user)
            await session.commit()
            return user.id
    finally:
        await engine.dispose()


async def _rows_for(form: Form, submission_id: str) -> list[int]:
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as session:
            result = await session.execute(
                select(form.model.id).where(form.model.submission_id == submission_id)
            )
            return list(result.scalars().all())
    finally:
        await engine.dispose()


async def _cleanup(form: Form, submission_ids: list[str]) -> None:
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as session:
            await session.execute(
                delete(form.model).where(form.model.submission_id.in_(submission_ids))
            )
            await session.commit()
    finally:
        await engine.dispose()


@pytest.fixture
def seeded_users():
    """One-time seed; ids returned for identity assertions."""
    a = asyncio.run(_seed_user(SUB_A, "a"))
    b = asyncio.run(_seed_user(SUB_B, "b"))
    return a, b


@pytest.fixture
def db_override():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _fresh_get_db():
        async with Session() as session:
            yield session

    app = pytest.importorskip("app.main").app
    app.dependency_overrides[deps.get_db] = _fresh_get_db
    yield
    app.dependency_overrides.clear()
    # engine disposal deferred to GC-safe asyncio loop close in each test


@pytest.mark.asyncio
async def test_replay_same_submission_id_returns_original_case(
    form, test_client, monkeypatch, seeded_users, db_override
):
    marker = uuid.uuid4().hex[:10]
    sid = f"sub-fid-replay-{marker}"
    monkeypatch.setattr(settings, "LIFF_STRICT_MODE", True)
    _patch_line_verify(monkeypatch)
    try:
        body = form.body(marker)
        hdr = {"x-liff-id-token": TOKEN_A, "x-submission-id": sid}
        first = test_client.post(form.endpoint, json=body, headers=hdr)
        second = test_client.post(form.endpoint, json=body, headers=hdr)
        assert first.status_code == 201, first.text
        assert second.status_code == 201, second.text
        assert second.json() == first.json()
        assert len(await _rows_for(form, sid)) == 1
    finally:
        await _cleanup(form, [sid])


@pytest.mark.asyncio
async def test_changed_payload_conflict_has_machine_readable_code(
    form, test_client, monkeypatch, seeded_users, db_override
):
    marker = uuid.uuid4().hex[:10]
    sid = f"sub-fid-conflict-{marker}"
    monkeypatch.setattr(settings, "LIFF_STRICT_MODE", True)
    _patch_line_verify(monkeypatch)
    try:
        hdr = {"x-liff-id-token": TOKEN_A, "x-submission-id": sid}
        original = test_client.post(form.endpoint, json=form.body(marker), headers=hdr)
        edited = test_client.post(form.endpoint, json=form.body(f"{marker}-edited"), headers=hdr)
        assert original.status_code == 201, original.text
        assert edited.status_code == 409, edited.text
        detail = edited.json()["detail"]
        assert detail["code"] == liff_module.SUBMISSION_CONFLICT_CODE
        assert len(await _rows_for(form, sid)) == 1
    finally:
        await _cleanup(form, [sid])


@pytest.mark.asyncio
async def test_different_submission_ids_create_two_rows(
    form, test_client, monkeypatch, seeded_users, db_override
):
    marker = uuid.uuid4().hex[:10]
    sid1 = f"sub-fid-two-a-{marker}"
    sid2 = f"sub-fid-two-b-{marker}"
    monkeypatch.setattr(settings, "LIFF_STRICT_MODE", True)
    _patch_line_verify(monkeypatch)
    try:
        hdr1 = {"x-liff-id-token": TOKEN_A, "x-submission-id": sid1}
        hdr2 = {"x-liff-id-token": TOKEN_A, "x-submission-id": sid2}
        first = test_client.post(form.endpoint, json=form.body(marker), headers=hdr1)
        second = test_client.post(form.endpoint, json=form.body(marker), headers=hdr2)
        assert first.status_code == 201, first.text
        assert second.status_code == 201, second.text
        assert first.json()["id"] != second.json()["id"]
        assert len(await _rows_for(form, sid1)) == 1
        assert len(await _rows_for(form, sid2)) == 1
    finally:
        await _cleanup(form, [sid1, sid2])


@pytest.mark.asyncio
async def test_mismatched_identity_gets_409(
    form, test_client, monkeypatch, seeded_users, db_override
):
    marker = uuid.uuid4().hex[:10]
    sid = f"sub-fid-ident-{marker}"
    monkeypatch.setattr(settings, "LIFF_STRICT_MODE", True)
    _patch_line_verify(monkeypatch)
    try:
        own = test_client.post(
            form.endpoint,
            json=form.body(marker),
            headers={"x-liff-id-token": TOKEN_A, "x-submission-id": sid},
        )
        other = test_client.post(
            form.endpoint,
            json=form.body(marker),
            headers={"x-liff-id-token": TOKEN_B, "x-submission-id": sid},
        )
        assert own.status_code == 201, own.text
        assert other.status_code == 409, other.text
        assert marker not in other.text, "another citizen must not see the saved case"
        assert len(await _rows_for(form, sid)) == 1
    finally:
        await _cleanup(form, [sid])


@pytest.mark.asyncio
async def test_concurrent_same_submission_id_yields_one_row(form, monkeypatch, seeded_users):
    """Real DB race: two coroutines with separate sessions, one id, one row."""
    marker = uuid.uuid4().hex[:10]
    sid = f"sub-fid-race-{marker}"
    _patch_line_verify(monkeypatch)

    try:
        first, second = await _submit_twice_at_once(form, marker, sid, TOKEN_A)
        assert first.id == second.id
        assert len(await _rows_for(form, sid)) == 1
    finally:
        await _cleanup(form, [sid])


async def _submit_twice_at_once(form: Form, marker: str, sid: str, token: str):
    payload = form.schema(**form.body(marker))

    async def _call():
        async with AsyncSession(_fresh_engine()) as session:
            return await form.handler(
                payload, db=session, x_liff_id_token=token, x_submission_id=sid
            )

    return await asyncio.gather(_call(), _call())


@pytest.mark.asyncio
async def test_first_ever_submission_raced_by_its_own_retry_yields_one_row(form, monkeypatch):
    """The citizen has no user row yet, so both attempts also race to create it."""
    marker = uuid.uuid4().hex[:10]
    sid, sub, token = f"sub-fid-new-{marker}", f"UfidNew{marker}", f"tok-fid-{marker}"
    monkeypatch.setitem(TOKEN_MAP, token, sub)
    monkeypatch.setattr("app.core.line_client.get_line_bot_api", MagicMock(side_effect=RuntimeError("offline")))
    _patch_line_verify(monkeypatch)
    try:
        first, second = await _submit_twice_at_once(form, marker, sid, token)
        assert first.id == second.id
        assert len(await _rows_for(form, sid)) == 1
    finally:
        await _cleanup(form, [sid])
        async with AsyncSession(_fresh_engine()) as session:
            await session.execute(delete(User).where(User.line_user_id_hash == line_id_hash(sub)))
            await session.commit()


@pytest.mark.asyncio
async def test_retry_after_the_privacy_sentence_changed_is_still_a_replay(
    form, test_client, monkeypatch, seeded_users, db_override
):
    marker = uuid.uuid4().hex[:10]
    sid = f"sub-fid-notice-{marker}"
    _patch_line_verify(monkeypatch)
    hdr = {"x-liff-id-token": TOKEN_A, "x-submission-id": sid}
    try:
        first = test_client.post(form.endpoint, json={**form.body(marker), "consent_version": FIRST_VERSION}, headers=hdr)
        second = test_client.post(form.endpoint, json={**form.body(marker), "consent_version": DEFAULT_VERSION}, headers=hdr)
        assert first.status_code == 201, first.text
        assert second.json() == first.json()
    finally:
        await _cleanup(form, [sid])


@pytest.mark.asyncio
async def test_oversized_submission_id_is_refused(form, test_client, monkeypatch, seeded_users, db_override):
    _patch_line_verify(monkeypatch)
    response = test_client.post(
        form.endpoint, json=form.body("long"), headers={"x-liff-id-token": TOKEN_A, "x-submission-id": "x" * (SUBMISSION_ID_MAX_LENGTH + 1)}
    )
    assert response.status_code == 422, response.text
