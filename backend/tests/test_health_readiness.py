import asyncio
import time

from app.api import deps as api_deps
from app.api.v1.endpoints import health as health_endpoint
from app.main import app

READY_URL = "/api/v1/health/ready"


class _OkSession:
    async def execute(self, *_a, **_k):
        return None


class _BoomSession:
    async def execute(self, *_a, **_k):
        raise RuntimeError("boom-db-host-secret")


class _FakeRedis:
    def __init__(self, *, error=None, delay=0.0):
        self._error = error
        self._delay = delay

    async def ping(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error:
            raise self._error
        return True


def _call_ready(test_client, monkeypatch, *, session, redis):
    async def _db():
        yield session

    previous = app.dependency_overrides.get(api_deps.get_db)
    app.dependency_overrides[api_deps.get_db] = _db
    monkeypatch.setattr(health_endpoint.redis_client, "_redis", redis)
    try:
        return test_client.get(READY_URL)
    finally:
        if previous is None:
            app.dependency_overrides.pop(api_deps.get_db, None)
        else:
            app.dependency_overrides[api_deps.get_db] = previous


def test_ready_is_200_when_database_and_redis_answer(test_client, monkeypatch):
    resp = _call_ready(
        test_client, monkeypatch, session=_OkSession(), redis=_FakeRedis()
    )

    assert resp.status_code == 200
    assert resp.json() == {"status": "healthy", "database": True, "redis": True}


def test_ready_fails_when_ping_fails_despite_connected_flag(test_client, monkeypatch):
    redis = _FakeRedis(error=ConnectionError("connection reset"))
    resp = _call_ready(test_client, monkeypatch, session=_OkSession(), redis=redis)

    assert health_endpoint.redis_client.is_connected is True
    assert resp.status_code == 503
    assert resp.json() == {"status": "unhealthy", "database": True, "redis": False}


def test_ready_fails_when_no_redis_client_exists(test_client, monkeypatch):
    resp = _call_ready(test_client, monkeypatch, session=_OkSession(), redis=None)

    assert resp.status_code == 503
    assert resp.json()["redis"] is False


def test_ready_fails_when_database_is_unavailable(test_client, monkeypatch):
    resp = _call_ready(
        test_client, monkeypatch, session=_BoomSession(), redis=_FakeRedis()
    )

    assert resp.status_code == 503
    assert resp.json() == {"status": "unhealthy", "database": False, "redis": True}
    assert "boom-db-host-secret" not in resp.text


def test_ready_gives_up_on_a_hanging_ping(test_client, monkeypatch):
    monkeypatch.setattr(health_endpoint, "READINESS_REDIS_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    resp = _call_ready(
        test_client, monkeypatch, session=_OkSession(), redis=_FakeRedis(delay=5.0)
    )
    elapsed = time.monotonic() - started

    assert resp.status_code == 503
    assert resp.json()["redis"] is False
    assert elapsed < 2.0
