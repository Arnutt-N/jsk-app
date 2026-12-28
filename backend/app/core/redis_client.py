"""Redis client for caching and deduplication."""
import asyncio
import logging
from typing import Optional

import redis.asyncio as redis

from app.core.config import settings
from app.core.connection_targets import describe_redis_url

logger = logging.getLogger(__name__)

# Compare-and-delete: delete `key` only when its value still equals the
# caller's token. Atomic — a slow holder whose TTL expired and whose lock was
# re-acquired by another worker can never delete the new holder's lock.
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


async def _close_redis_resource(resource) -> None:
    """Close a Redis async resource across redis-py versions/test doubles."""
    close = getattr(resource, "aclose", None) or getattr(resource, "close", None)
    if close is None:
        return
    await close()

class RedisClient:
    """Async Redis client wrapper."""
    
    def __init__(self):
        self._redis: Optional[redis.Redis] = None
        self._url: str = getattr(settings, 'REDIS_URL', 'redis://localhost:6379/0')
    
    async def connect(self):
        """Connect to Redis.

        Production-like environments raise on failure (F-032): every consumer
        degrades to a per-process fallback, so a boot that cannot reach Redis
        would look healthy while rate limits, WebSocket presence, and webhook
        dedup silently stop being shared across workers. Development keeps the
        warn-and-degrade path — a local stack without Redis is still usable.
        """
        try:
            # from_url is a sync factory (A1): use its return value directly
            # instead of awaiting it. Awaiting works on redis>=5 only because
            # the client defines __await__ — the direct call is correct on
            # every version.
            self._redis = redis.from_url(
                self._url,
                encoding='utf-8',
                decode_responses=True
            )
            await self._redis.ping()
            logger.info("Redis connected successfully")
        except Exception as e:
            logger.warning("Redis unavailable at %s: %s", describe_redis_url(self._url), e)
            self._redis = None
            if settings.is_production_like:
                raise RuntimeError(
                    "Redis is unreachable in a production-like environment; "
                    "refusing to start with per-process rate limits, presence, "
                    "and webhook dedup."
                ) from e

    async def disconnect(self):
        """Disconnect from Redis."""
        if not self._redis:
            return

        client = self._redis
        self._redis = None
        try:
            await _close_redis_resource(client)
            logger.info("Redis disconnected")
        except RuntimeError as e:
            if "Event loop is closed" in str(e):
                logger.warning("Redis disconnect skipped after loop shutdown")
                return
            raise
    
    async def exists(self, key: str) -> bool:
        """Check if key exists."""
        if not self._redis:
            return False
        try:
            result = await self._redis.exists(key)
            return bool(result)
        except Exception as e:
            logger.error(f"Redis exists error: {e}")
            return False
    
    async def setex(self, key: str, seconds: int, value: str):
        """Set key with expiration."""
        if not self._redis:
            return
        try:
            await self._redis.setex(key, seconds, value)
        except Exception as e:
            logger.error(f"Redis setex error: {e}")

    async def set(self, key: str, value: str, seconds: Optional[int] = None, nx: bool = False) -> Optional[bool]:
        """Set key with optional expiration and NX semantics.

        Tri-state: True = set (lock acquired), False = NX lost (real
        contention), None = Redis unavailable/error — callers decide fail-open
        vs fail-closed (the webhook dedup lock fails open so a Redis outage
        cannot drop LINE messages).
        """
        if not self._redis:
            return None
        try:
            result = await self._redis.set(key, value, ex=seconds, nx=nx)
            return bool(result)
        except Exception as e:
            logger.error(f"Redis set error: {e}")
            return None
    
    async def get(self, key: str) -> Optional[str]:
        """Get value by key."""
        if not self._redis:
            return None
        try:
            return await self._redis.get(key)
        except Exception as e:
            logger.error(f"Redis get error: {e}")
            return None

    async def mget(self, keys: list[str]) -> list[Optional[str]]:
        """Get multiple values by key."""
        if not keys:
            return []
        if not self._redis:
            return [None] * len(keys)
        try:
            result = await self._redis.mget(keys)
            return list(result)
        except Exception as e:
            logger.error(f"Redis mget error: {e}")
            return [None] * len(keys)
    
    async def delete(self, key: str):
        """Delete key."""
        if not self._redis:
            return
        try:
            await self._redis.delete(key)
        except Exception as e:
            logger.error(f"Redis delete error: {e}")

    async def incr(self, key: str) -> Optional[int]:
        """Atomically increment `key` and return the new value (None if down)."""
        if not self._redis:
            return None
        try:
            return int(await self._redis.incr(key))
        except Exception as e:
            logger.error(f"Redis incr error: {e}")
            return None

    async def fixed_window_allow(
        self, key: str, max_events: int, window_seconds: int
    ) -> Optional[bool]:
        """Shared-across-workers fixed-window rate check.

        Anchors the window with `SET key 0 EX window NX` (creates the counter
        with its TTL exactly once, at the first request of the window — a plain
        EXPIRE on every call would keep extending the window under sustained
        traffic), then `INCR`s atomically so every worker counts into the same
        bucket. Returns:
          * True  — under the limit (this event allowed)
          * False — limit reached (reject)
          * None  — Redis unavailable/errored; caller should fall back to the
                    in-process limiter rather than fail open or closed.
        """
        if not self._redis:
            return None
        try:
            await self._redis.set(key, 0, ex=window_seconds, nx=True)
            count = int(await self._redis.incr(key))
            return count <= max_events
        except Exception as e:
            logger.error(f"Redis rate-limit error: {e}")
            return None

    async def claim_once(self, key: str, ttl_seconds: int) -> Optional[bool]:
        """Cross-worker single-winner claim over a shared key (SET NX EX).

        For side effects that are safe to run but should fire only once across
        workers (e.g. a health-alert Telegram message). Returns:
          * True  — this caller claimed the key; it should perform the action
          * False — the key is already held by another worker; skip
          * None  — Redis unavailable; caller decides (usually still act,
                    accepting a possible duplicate — never silently drop an
                    alert just because Redis is down).
        """
        if not self._redis:
            return None
        try:
            result = await self._redis.set(key, "1", ex=ttl_seconds, nx=True)
            return bool(result)
        except Exception as e:
            logger.error(f"Redis claim_once error: {e}")
            return None

    async def release_lock(self, key: str, token: str) -> Optional[bool]:
        """Atomically release a token lock (Lua compare-and-delete).

        Returns:
          * True  — this caller's lock was deleted
          * False — the key exists but is owned by another token (our lock
                    expired and someone else took over); leave it alone
          * None  — Redis unavailable/errored; the TTL cleans up eventually
        """
        if not self._redis:
            return None
        try:
            result = await self._redis.eval(_RELEASE_LOCK_LUA, 1, key, token)
            return int(result) == 1
        except Exception as e:
            logger.error(f"Redis release_lock error: {e}")
            return None

    @property
    def is_connected(self) -> bool:
        """Check if Redis is connected."""
        return self._redis is not None

    async def ping(self, timeout: float = 2.0) -> bool:
        """Answer within `timeout` for callers that need liveness, not a client object."""
        if not self._redis:
            return False
        try:
            return bool(await asyncio.wait_for(self._redis.ping(), timeout=timeout))
        except Exception as e:
            logger.warning("Redis ping failed: %s", e)
            return False

# Global Redis client instance
redis_client = RedisClient()
