"""Generic sliding-window rate limiting, used by WebSocket messages (existing)
and the P1.1a auth endpoints (migrate-session, ws-ticket -- see auth.py).

`SlidingWindowLimiter` is the generic primitive; `WebSocketRateLimiter`
preserves its pre-existing public surface (`max_messages`, `window`,
`buckets`, `is_allowed`/`get_remaining`/`reset`/`cleanup_stale`) as thin
aliases over the generic attributes, so existing call sites
(`ws_live_chat.py`, `websocket_manager.py`) and existing tests that poke
`limiter.max_messages`/`limiter.window` directly keep working unchanged.
"""
import logging
import time
from typing import Dict, List
from uuid import uuid4

from app.core.config import settings
from app.core.redis_client import redis_client

logger = logging.getLogger(__name__)


class SlidingWindowLimiter:
    """Rate limiter using a sliding window of per-client event timestamps.

    Generic: any caller supplies its own (max_events, window_seconds) and
    client-id key -- e.g. `SlidingWindowLimiter(5, 60)` for "5 per minute per
    user id" (P1.1a auth rate limiting), independent of the WS message limits.
    """

    def __init__(self, max_events: int, window_seconds: int):
        self.buckets: Dict[str, List[float]] = {}
        self.max_events = max_events
        self.window_seconds = window_seconds

    def is_allowed(self, client_id: str) -> bool:
        """Check if `client_id` is allowed one more event right now."""
        now = time.time()

        bucket = self.buckets.get(client_id, [])
        cutoff = now - self.window_seconds
        bucket = [t for t in bucket if t > cutoff]

        if len(bucket) >= self.max_events:
            logger.warning(
                "Rate limit exceeded for %s: %d/%d", client_id, len(bucket), self.max_events
            )
            self.buckets[client_id] = bucket
            return False

        bucket.append(now)
        self.buckets[client_id] = bucket
        return True

    def get_remaining(self, client_id: str) -> int:
        """Get remaining events allowed in the current window."""
        now = time.time()
        cutoff = now - self.window_seconds

        if client_id not in self.buckets:
            return self.max_events

        bucket = [t for t in self.buckets[client_id] if t > cutoff]
        return max(0, self.max_events - len(bucket))

    def reset(self, client_id: str) -> None:
        """Reset the rate limit bucket for a client."""
        self.buckets.pop(client_id, None)

    def cleanup_stale(self, max_age: int = 3600) -> None:
        """Remove buckets that haven't been updated in max_age seconds."""
        now = time.time()
        stale_clients = []

        for client_id, bucket in self.buckets.items():
            if not bucket or (now - max(bucket)) > max_age:
                stale_clients.append(client_id)

        for client_id in stale_clients:
            del self.buckets[client_id]

        if stale_clients:
            logger.info("Cleaned up %d stale rate limit buckets", len(stale_clients))


class WebSocketRateLimiter(SlidingWindowLimiter):
    """Rate limiter for WebSocket messages using sliding window algorithm.

    Tracks message timestamps per client and allows/denies based on
    configured limits (WS_RATE_LIMIT_MESSAGES per WS_RATE_LIMIT_WINDOW seconds).
    """

    def __init__(self):
        super().__init__(
            max_events=settings.WS_RATE_LIMIT_MESSAGES,
            window_seconds=settings.WS_RATE_LIMIT_WINDOW,
        )

    # --- backward-compatible attribute aliases -----------------------------
    # Existing call sites/tests read/write `max_messages`/`window`; keep both
    # names live against the same underlying state as the generic base class.
    @property
    def max_messages(self) -> int:
        return self.max_events

    @max_messages.setter
    def max_messages(self, value: int) -> None:
        self.max_events = value

    @property
    def window(self) -> int:
        return self.window_seconds

    @window.setter
    def window(self, value: int) -> None:
        self.window_seconds = value

    # --- cross-worker async surface (Redis fixed window, in-process fallback)
    _REDIS_KEY_PREFIX = "ratelimit:ws:"

    def _redis_key(self, client_id: str) -> str:
        return f"{self._REDIS_KEY_PREFIX}{client_id}"

    async def is_allowed_async(self, client_id: str) -> bool:
        """Cross-worker check: Redis fixed window, in-process fallback."""
        allowed = await redis_client.fixed_window_allow(
            self._redis_key(client_id),
            max_events=self.max_events,
            window_seconds=self.window_seconds,
        )
        if allowed is None:
            return self.is_allowed(client_id)
        return allowed

    async def get_remaining_async(self, client_id: str) -> int:
        raw = await redis_client.get(self._redis_key(client_id))
        if raw is None:
            # Fresh key (full budget) or Redis down (in-process
            # state) — the sync buckets answer both correctly.
            return self.get_remaining(client_id)
        try:
            used = int(raw)
        except (TypeError, ValueError):
            return self.get_remaining(client_id)
        return max(0, self.max_events - used)

    async def reset_async(self, client_id: str) -> None:
        await redis_client.delete(self._redis_key(client_id))
        self.reset(client_id)


# Singleton instance
ws_rate_limiter = WebSocketRateLimiter()


# Atomic sliding window: prune expired entries, insert member, check its rank,
# refresh TTL, and drop the member back out if the window is already full.
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_events = tonumber(ARGV[3])
local member = ARGV[4]
local cutoff = now - window

redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
if redis.call('ZCARD', key) >= max_events then
    return 0
end
redis.call('ZADD', key, now, member)
local rank = redis.call('ZRANK', key, member)
redis.call('EXPIRE', key, math.ceil(window))
if rank and rank >= max_events then
    redis.call('ZREM', key, member)
    return 0
end
return 1
"""


class AsyncRedisSlidingWindowLimiter:
    """Atomic cross-worker sliding-window limiter backed by a Redis sorted set."""

    def __init__(self, max_events: int, window_seconds: int, *, redis_override=None):
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        if window_seconds < 1:
            raise ValueError("window_seconds must be >= 1")
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._redis_override = redis_override

    async def is_allowed(self, key: str, *, now: float | None = None) -> bool | None:
        handle = self._redis_override if self._redis_override is not None else redis_client._redis
        if handle is None:
            return None
        now_ts = time.time() if now is None else now
        member = f"{now_ts:.6f}:{uuid4().hex}"
        try:
            result = await handle.eval(
                _SLIDING_WINDOW_LUA,
                1,
                key,
                now_ts,
                self.window_seconds,
                self.max_events,
                member,
            )
            return bool(int(result))
        except Exception as exc:
            logger.warning("Redis sliding-window error for %s: %s", key, exc)
            return None


async def sliding_window_allow(
    key: str,
    *,
    max_events: int,
    window_seconds: int,
    now: float | None = None,
    redis_override=None,
) -> bool | None:
    limiter = AsyncRedisSlidingWindowLimiter(
        max_events=max_events,
        window_seconds=window_seconds,
        redis_override=redis_override,
    )
    return await limiter.is_allowed(key, now=now)
