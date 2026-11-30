"""``@cached``: the one way application code reads through be-cache. Spec: .agents/specs/be-cache.md.

    @cached("home_sales_figures", depends_on=("xero_invoices", "xero_credit_notes", "costing_settings"))
    def home_sales_figures(session, org_id, *, today): ...

Rules the decorator enforces (scripts/cache_graph.py checks the rest statically):

- The signature is ``(session, org_id, *, <keyword-only args>)``. Every keyword argument goes into the
  key, canonicalised (sorted, codec-encoded), so equivalent calls share a key and different ones never
  do. Pass the *result-changing* inputs only, already normalised (an ISO date, not "now").
- ``org_id`` must be the request's ``g.current_org_id`` when called in a request: the tenant comes from
  the authenticated context, never from a client value. Permission checks belong in the caller and must
  run before the call; this layer caches per org.
- ``depends_on`` names every table the computation reads. Each must carry the generation triggers
  (``cache_generations_001``); the analyser fails CI when code reads a table not listed here.
- No nesting: a cached function may not call another one (its generation would not propagate).
- ``fn.uncached(...)`` is the reference implementation, always callable.
- ``fn.for_request(...)`` reads once per request when several callers in one read-only request need the
  same value (no feature-side memo needed).

The key is ``bc:1:<name>:<version>:<fingerprint>:<org>:g<generation>:<args>``. ``fingerprint`` is the
analyser's hash of the function's transitive code (graph_lock.json), so changed code gets new keys on
the next deploy; ``version`` is for a deliberate bust when only data semantics changed.
"""

from __future__ import annotations

import contextvars
import functools
import hashlib
import hmac
import inspect
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.core.cache import codec, generations, metrics
from app.core.cache import settings as cache_settings
from app.core.cache.store import StoreUnavailableError, get_store
from app.observability import get_logger

logger = get_logger(__name__)

KEY_PREFIX = "bc:1"
FINGERPRINTS_FILE = Path(__file__).with_name("graph_lock.json")  # scripts/cache_graph.py --write
_POLL_SECONDS = 0.025

_filling: contextvars.ContextVar[str | None] = contextvars.ContextVar("be_cache_filling", default=None)


class NestedCacheError(RuntimeError):
    pass


class UntrustedTenantError(PermissionError):
    pass


class CachePermissionError(PermissionError):
    """The request's user lacks a permission the cached function ``requires``."""


SCOPES = ("org", "permissions")


@dataclass(frozen=True)
class CacheSpec:
    name: str
    depends_on: tuple[str, ...]
    version: int
    ttl_seconds: int | None
    module: str
    qualname: str
    requires: tuple[str, ...] = ()
    scope: str = "org"


REGISTRY: dict[str, CacheSpec] = {}

_fingerprints: dict | None = None
_fp_lock = threading.Lock()


def fingerprint(name: str) -> str:
    global _fingerprints
    if _fingerprints is None:
        with _fp_lock:
            if _fingerprints is None:
                try:
                    _fingerprints = json.loads(FINGERPRINTS_FILE.read_text(encoding="utf-8")).get("caches", {})
                except (OSError, ValueError):
                    _fingerprints = {}
    return (_fingerprints.get(name) or {}).get("fingerprint", "nofp")[:12]


_settings_cache: tuple | None = None


def _settings() -> cache_settings.CacheSettings:
    """Settings, reloaded only when the env overrides change (the KeePassXC lookup is once per process)."""
    global _settings_cache
    import os

    marker = (os.getenv("BIZE_CACHE_ENABLED"), os.getenv("BIZE_CACHE_URL"), os.getenv("BE_CACHE_PASSWORD"))
    if _settings_cache is None or _settings_cache[0] != marker:
        _settings_cache = (marker, cache_settings.load())
    return _settings_cache[1]


def reset_settings() -> None:
    global _settings_cache, _fingerprints
    _settings_cache = None
    _fingerprints = None


def _trusted_org(org_id) -> None:
    try:
        from flask import g, has_request_context
    except ImportError:  # pragma: no cover
        return
    if not has_request_context():
        return  # jobs and CLIs pass the org they were given
    current = getattr(g, "current_org_id", None)
    if current is None or UUID(str(current)) != UUID(str(org_id)):
        raise UntrustedTenantError("cached read for an org other than the request's")


def _site_scope_is_partial() -> bool:
    """True when the request's staff site scope is anything but "all sites".

    Cached values are per organisation. A user limited to some sites must never receive a value computed
    for an all-sites user (or vice versa), so such requests always compute and never store. Today the site
    policy refuses selected-site users before any handler runs (``SELECTED_SITE_ROLES_ACTIVE`` is off);
    this keeps the cache safe the day it is turned on.
    """
    try:
        from flask import g, has_request_context
    except ImportError:  # pragma: no cover
        return False
    if not has_request_context():
        return False
    scope = getattr(g, "staff_site_scope", None)
    return scope is not None and getattr(scope, "mode", "all") != "all"


def _request_user():
    try:
        from flask import g, has_request_context
    except ImportError:  # pragma: no cover
        return False, None
    if not has_request_context():
        return False, None
    return True, getattr(g, "current_user", None)


def _check_permissions(spec: CacheSpec) -> None:
    """In a request, the user must hold every permission in ``spec.requires`` before any cache read. A
    request with no user holds nothing. Outside a request (a job, a CLI) there is no user to check."""
    if not spec.requires:
        return
    in_request, user = _request_user()
    if not in_request:
        return
    from app.core.security.access_policy import permissions_for

    held = permissions_for(user)
    missing = [p for p in spec.requires if p not in held]
    if missing:
        metrics.record(spec.name, "denied")
        raise CachePermissionError(f"{spec.name} requires {', '.join(missing)}")


def _scope_part(spec: CacheSpec) -> str:
    """The key component that separates callers whose results may differ: none for org scope."""
    if spec.scope == "org":
        return "o"
    in_request, user = _request_user()
    if not in_request:
        return "p-system"
    from app.core.security.access_policy import permissions_for

    perms = ",".join(sorted(permissions_for(user)))
    return "p" + hashlib.sha256(perms.encode()).hexdigest()[:16]


def _guard(spec: CacheSpec, org_id) -> None:
    """Every rule that must hold on every call, before any cache read or memo hit."""
    outer = _filling.get()
    if outer is not None:
        raise NestedCacheError(f"{spec.name} called while filling {outer}: nested caches are not supported")
    _trusted_org(org_id)
    _check_permissions(spec)


def _args_hash(kwargs: dict) -> str:
    canonical = json.dumps(codec._encode(kwargs), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:24]


def build_key(spec: CacheSpec, org_id, generation: int, kwargs: dict) -> str:
    return (
        f"{KEY_PREFIX}:{spec.name}:{spec.version}:{fingerprint(spec.name)}:{UUID(str(org_id))}"
        f":g{generation}:{_scope_part(spec)}:{_args_hash(kwargs)}"
    )


def cached(
    name: str,
    *,
    depends_on: tuple[str, ...],
    version: int = 1,
    ttl_seconds: int | None = None,
    requires: tuple[str, ...] = (),
    scope: str = "org",
):
    """``requires``: permissions the request's user must hold, checked by core before any read (memo hits
    included). ``scope``: ``"org"`` (one value for everyone allowed to see it) or ``"permissions"`` (the
    user's effective permission set is part of the key)."""
    if not depends_on:
        raise ValueError("a cached result must declare the tables it reads")
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")
    if isinstance(requires, str):
        raise TypeError("requires is a tuple of permission names")

    def decorate(fn):
        params = list(inspect.signature(fn).parameters.values())
        if (
            len(params) < 2
            or params[0].name != "session"
            or params[1].name != "org_id"
            or any(p.kind is not inspect.Parameter.KEYWORD_ONLY for p in params[2:])
        ):
            raise TypeError(f"{fn.__qualname__}: signature must be (session, org_id, *, <key args>)")
        if name in REGISTRY:
            raise ValueError(f"cache name {name!r} is already registered")
        spec = CacheSpec(
            name,
            tuple(sorted(depends_on)),
            version,
            ttl_seconds,
            fn.__module__,
            fn.__qualname__,
            tuple(requires),
            scope,
        )
        REGISTRY[name] = spec

        def compute(session, org_id, kwargs):
            token = _filling.set(name)
            try:
                return fn(session, org_id, **kwargs)
            finally:
                _filling.reset(token)

        @functools.wraps(fn)
        def wrapper(session, org_id, **kwargs):
            _guard(spec, org_id)
            return _read_through(spec, session, org_id, kwargs, compute)

        def uncached(session, org_id, **kwargs):
            return fn(session, org_id, **kwargs)

        def for_request(session, org_id, **kwargs):
            """``wrapper(...)``, but read at most once per Flask request for the same org and arguments.

            For a value two callers in one *read-only* request both need (Home's overview and its daily
            rows): the second gets the first's result, cached or not, with no second token read. Outside a
            request it is a plain call. Do not use it on a path that writes the declared tables before
            reading again: the memo does not see the write.
            """
            from flask import g, has_request_context

            if not has_request_context():
                return wrapper(session, org_id, **kwargs)
            # The guards run on every call, memo hit or not: a hit must never hand one org's value to
            # a request for another, nor bypass the nesting rule.
            _guard(spec, org_id)
            memo = g.setdefault("_be_cache_request_memo", {})
            key = (name, str(org_id), _scope_part(spec), _args_hash(kwargs))
            if key not in memo:
                memo[key] = wrapper(session, org_id, **kwargs)
            return memo[key]

        wrapper.uncached = uncached
        wrapper.for_request = for_request
        wrapper.cache_spec = spec
        return wrapper

    return decorate


def _read_through(spec: CacheSpec, session, org_id, kwargs: dict, compute):
    settings = _settings()
    store = get_store(settings)
    if store is None or not store.available() or _site_scope_is_partial():
        metrics.record(spec.name, "bypass")
        return compute(session, org_id, kwargs)
    if fingerprint(spec.name) == "nofp" and not spec.module.startswith("tests."):
        # No lock entry: scripts/cache_graph.py never audited this root (e.g. ``cached(...)`` applied without
        # decorator syntax), and a constant fingerprint would let changed code serve old values. Compute it.
        metrics.record(spec.name, "unaudited")
        logger.warning("cache.unaudited", cache=spec.name)
        return compute(session, org_id, kwargs)
    try:
        generation = generations.current(session, org_id, spec.depends_on)
    except generations.PrivateWritesError:
        # This transaction has written: its view is its own. Compute it; never read or fill shared values.
        metrics.record(spec.name, "private_writes")
        return compute(session, org_id, kwargs)
    except generations.GenerationUnavailableError as exc:
        metrics.record(spec.name, "generation_error")
        logger.warning("cache.generation_unavailable", cache=spec.name, error=str(exc))
        return compute(session, org_id, kwargs)
    key = build_key(spec, org_id, generation, kwargs)
    ttl = spec.ttl_seconds or settings.ttl_seconds

    try:
        value = _get(store, key, spec, settings)
    except StoreUnavailableError:
        metrics.record(spec.name, "fallback")
        return compute(session, org_id, kwargs)
    if value is not _MISSING:
        metrics.record(spec.name, "hit")
        return value

    lock_key, owner = key + ":lock", secrets.token_hex(12)
    try:
        owns = store.acquire(lock_key, owner, settings.lock_ttl_ms)
    except StoreUnavailableError:
        metrics.record(spec.name, "fallback")
        return compute(session, org_id, kwargs)
    if not owns:
        deadline = time.monotonic() + settings.lock_wait_ms / 1000
        while time.monotonic() < deadline:
            time.sleep(_POLL_SECONDS)
            try:
                value = _get(store, key, spec, settings)
            except StoreUnavailableError:
                break
            if value is not _MISSING:
                metrics.record(spec.name, "lock_wait")
                return value
        metrics.record(spec.name, "lock_wait_timeout")
        # Bounded duplicate work: compute ourselves. The value for this generation is the same one the
        # lock holder will store, so storing it too is harmless.
    try:
        started = time.perf_counter()
        value = compute(session, org_id, kwargs)
        metrics.record_fill(spec.name, (time.perf_counter() - started) * 1000)
        _put(spec, store, key, value, ttl, settings, org_id)
        return value
    finally:
        if owns:
            try:
                store.release(lock_key, owner)
            except StoreUnavailableError:
                pass  # the lock expires on its own (lock_ttl_ms)


_MISSING = object()
_SIGNED = b"bc1."  # stored value: b"bc1." + hex(HMAC-SHA256(key + payload))[:32] + b"." + payload


def _signature(settings, key: str, payload: bytes) -> bytes:
    return hmac.new(settings.signing_key, key.encode() + b"\0" + payload, hashlib.sha256).hexdigest()[:32].encode()


def _get(store, key, spec: CacheSpec, settings):
    """The value stored under ``key``, or ``_MISSING``. Anything this deployment did not sign for this exact
    key, anything oversized and anything that fails to decode is a miss (review M5 of MR !779)."""
    raw = store.get(key)
    if raw is None:
        return _MISSING
    try:
        if len(raw) > settings.max_value_bytes + 64 or not raw.startswith(_SIGNED):
            raise ValueError("unsigned or oversized")
        mac, payload = raw[len(_SIGNED) :].split(b".", 1)
        if not hmac.compare_digest(mac, _signature(settings, key, payload)):
            raise ValueError("bad signature")
        return codec.loads(payload)
    except Exception:  # never let a stored value break a read
        metrics.record(spec.name, "decode_error")
        return _MISSING


def _put(spec: CacheSpec, store, key: str, value, ttl: int, settings, org_id) -> None:
    if codec.foreign_org_ids(value, str(UUID(str(org_id)))):
        metrics.record(spec.name, "foreign_org")
        logger.error("cache.foreign_org", cache=spec.name)  # the computation returned another org's rows
        return
    try:
        payload = codec.dumps(value)
    except (codec.UncacheableError, ValueError) as exc:
        metrics.record(spec.name, "uncacheable")
        logger.warning("cache.uncacheable", cache=spec.name, reason=str(exc))
        return
    if len(payload) > settings.max_value_bytes:
        metrics.record(spec.name, "uncacheable")
        logger.warning("cache.value_too_large", cache=spec.name, size=len(payload), limit=settings.max_value_bytes)
        return
    try:
        store.set(key, _SIGNED + _signature(settings, key, payload) + b"." + payload, ttl)
        metrics.record(spec.name, "miss")
    except StoreUnavailableError:
        metrics.record(spec.name, "fallback")
