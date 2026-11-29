"""The be-cache connection: a bounded pool, short timeouts, no retries, and a circuit breaker.

Every function here either answers quickly or raises ``StoreUnavailableError``; the caller then computes
from Postgres. While the circuit is open (``circuit_open_seconds`` after a failure) nothing touches the
network, so a dead be-cache costs one timeout per process per interval, not one per request.

Client: redis-py (already a dependency for rate limiting, ``redis==8.1.0``), which speaks RESP2/3 to
Valkey. Commands used: GET, SET (EX/PX/NX), and EVALSHA/EVAL for the owner-safe unlock; all exist in
Valkey 7.2+ and this repo pins valkey/valkey:9.1.3.
"""

from __future__ import annotations

import threading
import time

from app.core.cache import metrics
from app.core.cache.settings import CacheSettings
from app.observability import get_logger

logger = get_logger(__name__)

# Delete the lock only if we still own it (a slow filler whose lock expired must not free a newer one).
_UNLOCK = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


class StoreUnavailableError(Exception):
    pass


class Store:
    def __init__(self, settings: CacheSettings):
        import redis
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        no_retry = Retry(NoBackoff(), 0)  # an interactive request never waits on retries
        self.settings = settings
        self._redis = redis
        self._pool = redis.BlockingConnectionPool.from_url(
            settings.url,
            max_connections=settings.pool_max_connections,
            timeout=settings.pool_wait_timeout,
            socket_connect_timeout=settings.connect_timeout,
            socket_timeout=settings.op_timeout,
            health_check_interval=30,
            retry=no_retry,
        )
        self._client = redis.Redis(connection_pool=self._pool, retry=no_retry)
        self._unlock = self._client.register_script(_UNLOCK)
        self._open_until = 0.0
        self._state_lock = threading.Lock()

    # -- circuit -----------------------------------------------------------------------------------
    def available(self) -> bool:
        return time.monotonic() >= self._open_until

    def _trip(self, exc: Exception) -> None:
        with self._state_lock:
            was_closed = time.monotonic() >= self._open_until
            self._open_until = time.monotonic() + self.settings.circuit_open_seconds
        metrics.record_store_error(type(exc).__name__)
        if was_closed:  # one line per outage, not one per request
            logger.warning(
                "cache.store_unavailable", error=type(exc).__name__, retry_in_s=self.settings.circuit_open_seconds
            )

    def _call(self, fn, *args, **kwargs):
        if not self.available():
            raise StoreUnavailableError("circuit open")
        try:
            return fn(*args, **kwargs)
        except (self._redis.RedisError, OSError) as exc:
            self._trip(exc)
            raise StoreUnavailableError(type(exc).__name__) from exc

    # -- operations --------------------------------------------------------------------------------
    def get(self, key: str) -> bytes | None:
        return self._call(self._client.get, key)

    def set(self, key: str, value: bytes, ttl_seconds: int) -> None:
        self._call(self._client.set, key, value, ex=ttl_seconds)

    def acquire(self, key: str, token: str, ttl_ms: int) -> bool:
        return bool(self._call(self._client.set, key, token, nx=True, px=ttl_ms))

    def release(self, key: str, token: str) -> None:
        self._call(self._unlock, keys=[key], args=[token])

    def ping(self) -> bool:
        return bool(self._call(self._client.ping))

    def close(self) -> None:
        self._pool.disconnect()


_store: Store | None = None
_store_settings: CacheSettings | None = None
_store_lock = threading.Lock()


def get_store(settings: CacheSettings) -> Store | None:
    """The process's store for these settings (rebuilt if the settings change, e.g. in tests)."""
    global _store, _store_settings
    if not settings.active:
        return None
    with _store_lock:
        if _store is None or _store_settings != settings:
            if _store is not None:
                _store.close()
            _store = Store(settings)
            _store_settings = settings
        return _store


def reset_store() -> None:
    """Drop the pool. gunicorn workers fork after import; call from post_fork and in tests."""
    global _store, _store_settings
    with _store_lock:
        if _store is not None:
            _store.close()
        _store, _store_settings = None, None
