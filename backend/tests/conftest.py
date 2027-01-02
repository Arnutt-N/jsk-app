"""
Shared pytest fixtures for WebSocket and API tests.
"""
import asyncio
import os
import socket
from pathlib import Path
from unittest.mock import DEFAULT, AsyncMock, patch
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROBE_TIMEOUT_SECONDS = 3

if os.name == "nt":
    # Proactor close can spin on pending overlapped IO when session TestClient
    # and pytest-asyncio loops coexist. The suite does not need proactor pipes.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _configure_test_environment() -> None:
    """Default backend tests to local Docker services unless explicitly overridden."""
    os.environ.setdefault(
        "DATABASE_URL",
        "postgresql+asyncpg://postgres:password@127.0.0.1:5432/skn_app_db",
    )
    os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
    os.environ.setdefault("SECRET_KEY", "pytest-secret-key")
    os.environ.setdefault(
        "ENCRYPTION_KEY",
        "zsi41Kqura0QA7xUGAtHnwoAnPP3IAddcu-cb2mfGCA=",
    )
    os.environ.setdefault("ENVIRONMENT", "development")
    os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "pytest-access-token")
    os.environ.setdefault("LINE_CHANNEL_SECRET", "pytest-channel-secret")
    os.environ.setdefault("LINE_LOGIN_CHANNEL_ID", "2000000000")
    os.environ.setdefault("SERVER_BASE_URL", "http://localhost:8000")
    os.environ.setdefault("ADMIN_URL", "http://localhost:3000")
    os.environ.setdefault("BACKEND_CORS_ORIGINS", '["http://localhost:3000"]')
    os.environ.setdefault("ENV_FILE", str(BACKEND_DIR / "app" / ".env"))
    # A TestClient that lives past one interval would start real health cycles,
    # and they can alert a real channel.
    os.environ.setdefault("HEALTH_WATCHDOG_ENABLED", "false")


def _stop_pooling_connections() -> None:
    """Give the app a new database connection for every session.

    A connection belongs to the event loop that opened it. Tests and the shared
    TestClient run on different loops, so a pooled connection that one test left
    behind breaks the next test that picks it up.
    """
    from app.db import session

    session.engine = create_async_engine(session.engine.url, poolclass=NullPool)
    session.AsyncSessionLocal.configure(bind=session.engine)


_configure_test_environment()
_stop_pooling_connections()


def _probe_tcp(host: str, port: int, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _fail_fast_if_services_down() -> None:
    """Give a clear error instead of hanging when Postgres/Redis are unreachable.

    Parses host/port from the same DATABASE_URL/REDIS_URL env vars set in
    `_configure_test_environment` (not hardcoded), so the message always
    reflects the target actually in use.
    """
    db_parsed = urlparse(
        os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    redis_parsed = urlparse(os.environ["REDIS_URL"])

    db_host, db_port = db_parsed.hostname or "127.0.0.1", db_parsed.port or 5432
    redis_host, redis_port = redis_parsed.hostname or "127.0.0.1", redis_parsed.port or 6379

    unreachable = []
    if not _probe_tcp(db_host, db_port):
        unreachable.append(f"PostgreSQL at {db_host}:{db_port}")
    if not _probe_tcp(redis_host, redis_port):
        unreachable.append(f"Redis at {redis_host}:{redis_port}")

    if unreachable:
        pytest.fail(
            f"{' and '.join(unreachable)} not reachable — start services "
            "(docker compose up -d db redis or "
            "service postgresql/redis-server start)",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def app():
    """Lazily import the FastAPI app, failing fast if DB/Redis are down.

    The import of `app.main` itself does not connect to Postgres/Redis; the
    hang happened when `TestClient(app)` entered its context and ran the app's
    lifespan startup (DB init/Redis connect) with no connect timeout. Keeping
    the import here (instead of module level) means tests that never request
    `app`/`test_client` don't pay the import cost, and the reachability probe
    below turns the would-be lifespan hang into a fast, clearly-worded failure
    before `TestClient` ever enters startup.
    """
    _fail_fast_if_services_down()

    from app.main import app as fastapi_app

    return fastapi_app


@pytest.fixture(scope="session")
def test_client(app):
    """Create a test client for API tests.

    The client lives until the session ends, so a background loop started here
    would claim rows that later tests create.
    """
    with (
        patch.multiple(
            "app.main",
            start_cleanup_task=DEFAULT,
            start_broadcast_scheduler=DEFAULT,
            start_booking_reminder_scheduler=DEFAULT,
            start_rich_menu_display_scheduler=DEFAULT,
            start_webhook_recovery=DEFAULT,
        ),
        TestClient(app) as client,
    ):
        yield client


def _flush_redis_rate_limit_keys() -> None:
    """Best-effort delete of Redis `ratelimit:*` keys via a throwaway SYNC client.

    The HTTP limiter now backs its buckets with Redis (shared across workers),
    so the in-process reset alone no longer isolates tests that hit a
    rate-limited route through the session TestClient (e.g. test_liff_token
    posts 7×, limit 5/300s). We cannot reuse `redis_client._redis` here — it is
    an async client bound to the TestClient portal's event loop — so we open a
    short-lived synchronous connection instead. Silently ignored if Redis is
    down (the limiter falls back to in-process, which the reset above covers).
    """
    try:
        import redis as _redis_sync

        client = _redis_sync.from_url(os.environ["REDIS_URL"])
        try:
            keys = list(client.scan_iter("ratelimit:*"))
            if keys:
                client.delete(*keys)
        finally:
            client.close()
    except Exception:
        pass


@pytest.fixture
def server_switch_only(monkeypatch):
    """For fake databases: nobody has used the admin switch, so the server setting decides."""
    from app.core.config import settings

    async def server_setting(db) -> bool:
        return settings.LINE_CHAT_INTAKE_ENABLED

    monkeypatch.setattr("app.services.chat_intake.access.is_switched_on", server_setting)


@pytest.fixture(autouse=True)
def _reset_http_rate_limits():
    """Clear HTTP rate-limit buckets between tests (in-process + Redis).

    TestClient sends every request from the same client address, so without
    this, one test's requests exhaust the window for the next.
    """
    from app.core.http_rate_limit import reset_all_http_limiters

    reset_all_http_limiters()
    _flush_redis_rate_limit_keys()
    yield


@pytest.fixture(autouse=True)
def _reset_booking_config_cache():
    """Start every test with a cold booking-config cache and shared topic list.

    The 60s production cache would otherwise leak one test's settings into
    the next whenever a test stubs SettingsService per-test and calls the
    real loader (e.g. endpoint guard tests).
    """
    from app.services import booking_settings
    from app.services.taxonomy_service import taxonomy_service

    booking_settings._invalidate_booking_config_cache()
    taxonomy_service.invalidate()
    yield
    booking_settings._invalidate_booking_config_cache()
    taxonomy_service.invalidate()


@pytest.fixture(scope="module")
def staff(test_client):
    """One signed-in account per staff role (`tests.staff_accounts.Staff`)."""
    from tests.staff_accounts import staff_accounts

    yield from staff_accounts(test_client)


@pytest.fixture
def signed_in_socket():
    """Sign every chat socket in as admin 1, which keeps its access."""
    with (
        patch(
            "app.services.ws_session.auth.authenticate_ws_user",
            new=AsyncMock(return_value="1"),
        ),
        patch(
            "app.services.ws_session.auth._load_and_authorize_ws_user",
            new=AsyncMock(return_value=object()),
        ),
    ):
        yield


def drain_auth_responses(websocket):
    """Helper to drain auth_success and presence_update after auth"""
    websocket.receive_json()  # auth_success
    websocket.receive_json()  # presence_update


def auth_websocket(websocket, admin_id: str = "1"):
    """Authenticate a WebSocket connection and drain responses"""
    websocket.send_json({"type": "auth", "payload": {"admin_id": admin_id}})
    drain_auth_responses(websocket)
