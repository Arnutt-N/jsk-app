from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.api import deps as api_deps
from app.api.v1.endpoints import health as health_endpoint
from app.main import app


def _admin_override():
    async def _admin():
        return SimpleNamespace(id=1, role="SUPER_ADMIN")

    return _admin


def _ok_db_override():
    class _OkSession:
        async def execute(self, *_a, **_k):
            return None

    async def _db():
        yield _OkSession()

    return _db


def _boom_db_override():
    class _BoomSession:
        async def execute(self, *_a, **_k):
            raise RuntimeError("boom-db-secret")

    async def _db():
        yield _BoomSession()

    return _db


def _call_detailed_health(test_client, *, redis_connected: bool, db_override):
    overrides = app.dependency_overrides
    prev_admin = overrides.get(api_deps.get_current_admin)
    prev_db = overrides.get(api_deps.get_db)
    overrides[api_deps.get_current_admin] = _admin_override()
    overrides[api_deps.get_db] = db_override
    try:
        with (
            patch.object(
                type(health_endpoint.redis_client),
                "is_connected",
                new=property(lambda _self: redis_connected),
            ),
            patch.object(
                health_endpoint.ws_health_monitor,
                "get_health_status",
                new=AsyncMock(return_value={"status": "healthy"}),
            ),
            patch(
                "app.tasks.webhook_recovery.get_recovery_health_snapshot",
                new=AsyncMock(return_value={"status": "healthy"}),
            ),
        ):
            return test_client.get("/api/v1/health/detailed")
    finally:
        if prev_admin is None:
            overrides.pop(api_deps.get_current_admin, None)
        else:
            overrides[api_deps.get_current_admin] = prev_admin
        if prev_db is None:
            overrides.pop(api_deps.get_db, None)
        else:
            overrides[api_deps.get_db] = prev_db


def test_detailed_health_unconfigured_optionals_keep_healthy(
    test_client, monkeypatch
):
    monkeypatch.setattr(health_endpoint.settings, "SMTP_HOST", "")
    monkeypatch.setattr(health_endpoint.settings, "LINE_CHANNEL_ACCESS_TOKEN", "")
    monkeypatch.setattr(health_endpoint.settings, "LINE_CHANNEL_SECRET", "")
    monkeypatch.setattr(health_endpoint.settings, "LINE_LOGIN_CHANNEL_ID", "")

    resp = _call_detailed_health(
        test_client, redis_connected=True, db_override=_ok_db_override()
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    for svc in ("smtp", "line_messaging", "line_login"):
        assert body["services"][svc] == {"status": "unconfigured", "optional": True}


def test_detailed_health_configured_optionals_hide_secrets(
    test_client, monkeypatch
):
    monkeypatch.setattr(health_endpoint.settings, "SMTP_HOST", "smtp.canary.internal")
    monkeypatch.setattr(health_endpoint.settings, "SMTP_PASSWORD", "pw-canary-secret")
    monkeypatch.setattr(
        health_endpoint.settings, "LINE_CHANNEL_ACCESS_TOKEN", "tok-canary-secret"
    )
    monkeypatch.setattr(
        health_endpoint.settings, "LINE_CHANNEL_SECRET", "line-canary-secret"
    )
    monkeypatch.setattr(
        health_endpoint.settings, "LINE_LOGIN_CHANNEL_ID", "2000999888"
    )

    resp = _call_detailed_health(
        test_client, redis_connected=True, db_override=_ok_db_override()
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    for svc in ("smtp", "line_messaging", "line_login"):
        assert body["services"][svc] == {"status": "configured", "optional": True}
    for canary in (
        "smtp.canary.internal",
        "pw-canary-secret",
        "tok-canary-secret",
        "line-canary-secret",
        "2000999888",
    ):
        assert canary not in resp.text


def test_detailed_health_degraded_without_redis_and_unhealthy_without_db(
    test_client, monkeypatch
):
    monkeypatch.setattr(health_endpoint.settings, "SMTP_HOST", "")

    degraded = _call_detailed_health(
        test_client, redis_connected=False, db_override=_ok_db_override()
    )
    assert degraded.status_code == 200
    assert degraded.json()["status"] == "degraded"

    unhealthy = _call_detailed_health(
        test_client, redis_connected=True, db_override=_boom_db_override()
    )
    assert unhealthy.status_code == 200
    assert unhealthy.json()["status"] == "unhealthy"
    assert "boom-db-secret" not in unhealthy.text
