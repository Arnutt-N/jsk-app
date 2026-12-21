"""Central rate-limit policy registry controlling Redis outage behavior."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.core.config import settings

RedisErrorPolicy = Literal["fail_closed", "fail_open"]


@dataclass(frozen=True)
class RateLimitPolicy:
    scope: str
    max_events: int
    window_seconds: int
    on_redis_error: RedisErrorPolicy

    def __post_init__(self) -> None:
        if not self.scope or not self.scope.strip():
            raise ValueError("scope must be non-empty")
        if self.max_events < 1:
            raise ValueError("max_events must be >= 1")
        if self.window_seconds < 1:
            raise ValueError("window_seconds must be >= 1")
        if self.on_redis_error not in ("fail_closed", "fail_open"):
            raise ValueError("on_redis_error must be 'fail_closed' or 'fail_open'")


def _build_default_policies() -> dict[str, RateLimitPolicy]:
    items = (
        RateLimitPolicy("auth-login", settings.AUTH_LOGIN_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("auth-request-access", settings.AUTH_LOGIN_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("auth-forgot-password", settings.AUTH_LOGIN_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("auth-reset-password", settings.AUTH_LOGIN_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("auth-migrate-session", settings.AUTH_LOGIN_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("auth-ws-ticket", settings.AUTH_LOGIN_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("admin-media-upload", settings.MEDIA_UPLOAD_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("admin-rich-menu-upload", settings.MEDIA_UPLOAD_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("admin-write", settings.MEDIA_UPLOAD_RATE_LIMIT, 60, "fail_closed"),
        RateLimitPolicy("liff-submit", settings.LIFF_SUBMIT_RATE_LIMIT, 300, "fail_open"),
        RateLimitPolicy("liff-booking-submit", settings.LIFF_SUBMIT_RATE_LIMIT, 300, "fail_open"),
        RateLimitPolicy("liff-booking-read", settings.LIFF_BOOKING_READ_RATE_LIMIT, 60, "fail_open"),
        RateLimitPolicy("media-upload", settings.MEDIA_UPLOAD_RATE_LIMIT, 60, "fail_open"),
        RateLimitPolicy("public-file", settings.PUBLIC_FILE_RATE_LIMIT, 60, "fail_open"),
        RateLimitPolicy("rich-menu-upload", settings.MEDIA_UPLOAD_RATE_LIMIT, 60, "fail_open"),
    )
    return {policy.scope: policy for policy in items}


RATE_LIMIT_POLICIES: dict[str, RateLimitPolicy] = _build_default_policies()


def get_rate_limit_policy(scope: str) -> RateLimitPolicy | None:
    return RATE_LIMIT_POLICIES.get(scope)


def resolve_on_redis_error(
    scope: str,
    override: RedisErrorPolicy | None = None,
) -> RedisErrorPolicy:
    if override is not None:
        return override
    policy = get_rate_limit_policy(scope)
    if policy is not None:
        return policy.on_redis_error
    if scope.startswith(("auth-", "admin-")):
        return "fail_closed"
    return "fail_open"
