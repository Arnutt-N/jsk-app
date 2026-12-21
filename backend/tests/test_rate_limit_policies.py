"""Tests for rate-limit policy registry and atomic Redis sliding window (T2.4)."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.core.http_rate_limit import http_rate_limit
from app.core.rate_limit_policies import (
    RATE_LIMIT_POLICIES,
    RateLimitPolicy,
    get_rate_limit_policy,
    resolve_on_redis_error,
)
from app.core.rate_limiter import (
    _SLIDING_WINDOW_LUA,
    AsyncRedisSlidingWindowLimiter,
    WebSocketRateLimiter,
    sliding_window_allow,
)
from app.core.redis_client import redis_client


@pytest.fixture(autouse=True)
def _force_redis_down(monkeypatch):
    monkeypatch.setattr(redis_client, "_redis", None)


class _AtomicFakeRedis:
    """In-memory sorted-set simulator matching _SLIDING_WINDOW_LUA semantics."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.expiry: dict[str, int] = {}

    async def eval(self, script, numkeys, key, now, window, max_events, member):
        assert numkeys == 1
        assert "ZADD" in script and "ZRANK" in script and "EXPIRE" in script
        now_f = float(now)
        window_f = float(window)
        limit = int(max_events)
        cutoff = now_f - window_f

        zset = self.zsets.setdefault(key, {})
        expired = [m for m, score in zset.items() if score <= cutoff]
        for m in expired:
            del zset[m]

        if len(zset) >= limit:
            return 0

        zset[member] = now_f
        ordered = sorted(zset.items(), key=lambda item: (item[1], item[0]))
        rank = next(idx for idx, (m, _) in enumerate(ordered) if m == member)
        self.expiry[key] = int(window_f)

        if rank >= limit:
            del zset[member]
            return 0
        return 1


def _build_app(dependency) -> TestClient:
    app = FastAPI()

    @app.get("/limited", dependencies=[Depends(dependency)])
    async def limited():
        return {"ok": True}

    return TestClient(app)


@pytest.mark.parametrize(
    "scope",
    [
        "auth-login",
        "auth-request-access",
        "auth-forgot-password",
        "auth-reset-password",
        "auth-migrate-session",
        "auth-ws-ticket",
        "admin-media-upload",
        "admin-rich-menu-upload",
        "admin-write",
    ],
)
def test_auth_and_admin_scopes_fail_closed(scope: str):
    policy = get_rate_limit_policy(scope)
    assert policy is not None
    assert policy.on_redis_error == "fail_closed"
    assert resolve_on_redis_error(scope) == "fail_closed"


@pytest.mark.parametrize(
    "scope",
    [
        "liff-submit",
        "liff-booking-submit",
        "liff-booking-read",
        "media-upload",
        "public-file",
        "rich-menu-upload",
    ],
)
def test_public_and_liff_scopes_fail_open(scope: str):
    policy = get_rate_limit_policy(scope)
    assert policy is not None
    assert policy.on_redis_error == "fail_open"
    assert resolve_on_redis_error(scope) == "fail_open"


def test_resolve_on_redis_error_defaults_and_override():
    assert resolve_on_redis_error("auth-custom") == "fail_closed"
    assert resolve_on_redis_error("admin-custom") == "fail_closed"
    assert resolve_on_redis_error("public-custom") == "fail_open"
    assert resolve_on_redis_error("auth-login", override="fail_open") == "fail_open"
    assert resolve_on_redis_error("liff-submit", override="fail_closed") == "fail_closed"
    assert len(RATE_LIMIT_POLICIES) >= 15


def test_policy_validation_rejects_invalid_values():
    with pytest.raises(ValueError):
        RateLimitPolicy(scope="", max_events=1, window_seconds=60, on_redis_error="fail_open")
    with pytest.raises(ValueError):
        RateLimitPolicy(scope="x", max_events=0, window_seconds=60, on_redis_error="fail_open")
    with pytest.raises(ValueError):
        RateLimitPolicy(scope="x", max_events=1, window_seconds=0, on_redis_error="fail_open")
    with pytest.raises(ValueError):
        RateLimitPolicy(scope="x", max_events=1, window_seconds=60, on_redis_error="ignore")  # type: ignore[arg-type]


def test_http_fail_closed_scope_returns_503_when_redis_down():
    dep = http_rate_limit("auth-login")
    assert dep.__rate_limit_policy__ == "fail_closed"
    client = _build_app(dep)

    resp = client.get("/limited")
    assert resp.status_code == 503
    assert int(resp.headers["retry-after"]) >= 1


def test_http_fail_open_scope_allows_and_enforces_local_fallback_when_redis_down():
    dep = http_rate_limit("liff-booking-read", max_events=2, window_seconds=60)
    assert dep.__rate_limit_policy__ == "fail_open"
    client = _build_app(dep)

    assert client.get("/limited").status_code == 200
    assert client.get("/limited").status_code == 200
    assert client.get("/limited").status_code == 429


def test_http_explicit_fail_closed_override_returns_503():
    dep = http_rate_limit("custom-public", max_events=5, window_seconds=30, on_redis_error="fail_closed")
    client = _build_app(dep)

    resp = client.get("/limited")
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "30"


def test_http_unknown_scope_without_limits_raises():
    with pytest.raises(ValueError):
        http_rate_limit("completely-unknown-scope")


@pytest.mark.asyncio
async def test_sliding_window_lua_atomic_concurrency_and_window_rollover():
    assert "ZREMRANGEBYSCORE" in _SLIDING_WINDOW_LUA
    assert "ZADD" in _SLIDING_WINDOW_LUA
    assert "ZRANK" in _SLIDING_WINDOW_LUA
    assert "EXPIRE" in _SLIDING_WINDOW_LUA
    assert "ZREM" in _SLIDING_WINDOW_LUA

    fake = _AtomicFakeRedis()
    limiter = AsyncRedisSlidingWindowLimiter(max_events=3, window_seconds=60, redis_override=fake)

    results = await asyncio.gather(
        *[limiter.is_allowed("rl:concurrent", now=1000.0) for _ in range(10)]
    )
    assert results.count(True) == 3
    assert results.count(False) == 7
    assert len(fake.zsets["rl:concurrent"]) == 3
    assert fake.expiry["rl:concurrent"] == 60

    assert await sliding_window_allow(
        "rl:concurrent", max_events=3, window_seconds=60, now=1061.0, redis_override=fake
    ) is True


@pytest.mark.asyncio
async def test_sliding_window_returns_none_on_redis_unavailable_or_error():
    assert await sliding_window_allow("rl:down", max_events=3, window_seconds=60) is None

    class _BrokenRedis:
        async def eval(self, *args, **kwargs):
            raise RuntimeError("redis error")

    limiter = AsyncRedisSlidingWindowLimiter(max_events=3, window_seconds=60, redis_override=_BrokenRedis())
    assert await limiter.is_allowed("rl:err") is None


def test_websocket_rate_limiter_preserves_legacy_aliases():
    limiter = WebSocketRateLimiter()
    assert isinstance(limiter.buckets, dict)
    assert limiter.max_messages == limiter.max_events
    assert limiter.window == limiter.window_seconds

    limiter.max_messages = 42
    limiter.window = 12
    assert limiter.max_events == 42
    assert limiter.window_seconds == 12
