"""Central SQL profiler: per-request and per-operation statement counts, SQL time and fingerprints.

PERF-SQLPROF-CORE (design: assessment section 3a, `.agents/reports/perf/sql-profiling-assessment.md`).

Modes, from ``[observability] sql_profile`` or ``$BIZE_SQL_PROFILE`` (the env var wins):

- ``off`` (prod and test default): **no listener is attached** to the engine. The only cost is one
  config read at boot plus a module-flag check in ``operation()`` and ``request_totals()``.
- ``counts``: two cursor callbacks per statement. Each scope gets a statement count and SQL time;
  no statement text is looked at.
- ``full``: ``counts`` plus a normalised fingerprint per statement (memoised per distinct statement
  string), per-fingerprint timings, and connection-pool acquisition wait.

Scopes live in a ``ContextVar``. A request scope opens on Flask's ``request_started`` signal and
closes on ``request_tearing_down``. Signals are used rather than ``before_request`` hooks so that a
test or script can switch the profiler on for an app that has already served requests, and so the
scope covers the tenant middleware's own queries. ``operation(name)`` opens the same kind of scope for
CLI, DAG and test code; ``@traced`` opens one for every traced function. Each statement is attributed
to the innermost open scope; closing a scope rolls its totals up into its parent. A statement with no
open scope (or run from a thread other than the one that opened the scope) is counted in the
``unscoped`` bucket, never dropped silently.

Safety rules:

- **Parameters are never read or stored.** Handlers receive them from SQLAlchemy and ignore them, and
  the engine keeps ``hide_parameters=True`` (GL-S04). Fingerprints strip every literal.
- Every handler is wrapped: a profiler fault is logged once at debug and never fails a request.
- The app never talks to the metrics database. ``snapshot()`` hands the in-process aggregate to tests
  and scripts, which write it to ``bize_dev`` through ``scripts/metrics_db.py``.

``collector()`` (PERF-SQLPROF-SWEEP) gives a test or script a private aggregate in the same shape, fed by
every scope that closes while it is open, plus optional per-request rows keyed by ``X-Request-ID``. It is
additive: the shared aggregate and ``snapshot()`` / ``reset()`` are unchanged by it.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import random
import re
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

LOGGER = logging.getLogger(__name__)

MODES = ("off", "counts", "full")
ENV_VAR = "BIZE_SQL_PROFILE"
UNSCOPED = "unscoped"
# Durations kept per (scope, fingerprint) and per scope for percentiles. A reservoir keeps the sample
# unbiased once a long sweep goes past it; memory stays bounded either way.
RESERVOIR = 1024
# Per (scope, fingerprint) the reservoir is smaller: a long `full` run holds one per distinct statement.
FP_RESERVOIR = 256
NORMALIZED_MAX_CHARS = 4000

_MODE = "off"
_ENGINES: dict[int, Any] = {}  # id(engine) -> engine, for every engine with listeners attached
_POOL_WRAPPED: dict[int, Any] = {}  # id(engine) -> the pool whose _do_get is wrapped
_SIGNALS_CONNECTED = False
_LOCK = threading.Lock()
_RANDOM = random.Random(0)
_FAULTS_LOGGED: set[str] = set()

_current: ContextVar[Scope | None] = ContextVar("bize_sql_profile_scope", default=None)


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


def resolve_mode(configured: str | None = None) -> str:
    """The mode from ``$BIZE_SQL_PROFILE`` or the ini value; anything unknown is ``off``."""
    raw = os.environ.get(ENV_VAR) or configured or "off"
    mode = raw.strip().lower()
    if mode not in MODES:
        LOGGER.warning("sql_profile: unknown mode %r, using off", raw)
        return "off"
    return mode


def mode() -> str:
    return _MODE


def is_active() -> bool:
    return _MODE != "off"


# --------------------------------------------------------------------------------------
# Fingerprints
# --------------------------------------------------------------------------------------

# Postgres dollar-quote tag: empty, or an identifier that does not start with a digit.
_DOLLAR_TAG_RE = re.compile(r"\$(?:[^\W\d]\w*)?\$")


def _strip_literals(statement: str) -> str:
    """One left-to-right scan: comments go, quoted identifiers stay, every string form becomes ``?``.

    A scanner rather than regexes so that a ``--`` inside a string, a quote inside a comment, nested
    block comments and dollar-quote tags with digits cannot unbalance what follows. Anything left open
    at the end (a truncated statement) is treated as a literal to the end.
    """
    out: list[str] = []
    i, n = 0, len(statement)
    while i < n:
        ch = statement[i]
        nxt = statement[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = statement.find("\n", i)
            i = n if end < 0 else end
            out.append(" ")
        elif ch == "/" and nxt == "*":
            depth, i = 1, i + 2
            while i < n and depth:
                if statement.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif statement.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
        elif ch == '"':
            end = i + 1
            while True:
                end = statement.find('"', end)
                if end < 0 or not statement.startswith('""', end):
                    break
                end += 2
            if end < 0:
                out.append("?")
                break
            out.append(statement[i : end + 1])
            i = end + 1
        elif ch == "$" and not (i and _is_word(statement[i - 1])) and (tag := _DOLLAR_TAG_RE.match(statement, i)):
            close = statement.find(tag.group(0), tag.end())
            out.append("?")
            if close < 0:
                break
            i = close + len(tag.group(0))
        elif ch == "'" or (start := _string_prefix(statement, i)):
            if ch == "'":
                start, escapes = i, False
            else:
                escapes = ch in "Ee"
            j = start + 1
            while j < n:
                if escapes and statement[j] == "\\":
                    j += 2
                    continue
                if statement[j] == "'":
                    if statement.startswith("''", j):
                        j += 2
                        continue
                    break
                j += 1
            out.append("?")
            if j >= n:
                break
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _string_prefix(statement: str, i: int) -> int:
    """If a prefixed string literal (E'', B'', X'', N'', U&'') starts at i, the index of its quote, else 0."""
    if i and _is_word(statement[i - 1]):
        return 0
    ch = statement[i]
    if ch in "EeBbXxNn" and statement.startswith("'", i + 1):
        return i + 1
    if ch in "Uu" and statement.startswith("&'", i + 1):
        return i + 2
    return 0


_PLACEHOLDER_RE = re.compile(
    r"%\([^)]*\)s|%s|\$\d+|(?<![:\w]):[A-Za-z_]\w*|\?|__\[POSTCOMPILE_[^\]]*\]",
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
# Any token that starts with a digit (or ".digit") and is not part of an identifier is a number: this
# covers PG16's 1_000_000, 0b1010, 0o17 and 0x_FF as well as exponents and junk glued to the end.
_NUMBER_RE = re.compile(r"(?<![\w.\"$])-?(?:\d|\.\d)(?:[eE][-+]|[\w.])*")
_LIST_RE = re.compile(r"\(\s*\?(?:\s*,\s*\?)*\s*\)")
_ARRAY_RE = re.compile(r"\bARRAY\s*\[\s*\?(?:\s*,\s*\?)*\s*\]", re.I)
_VALUES_RE = re.compile(r"\bVALUES\s*\(\?\.\.\.\)(?:\s*,\s*\(\?\.\.\.\))*", re.I)
_SPACE_RE = re.compile(r"\s+")


@lru_cache(maxsize=4096)
def normalize(statement: str) -> str:
    """Statement text with every literal and placeholder replaced by ``?`` and lists collapsed.

    Literals are stripped even though the app's statements are parameterised: a future raw
    ``text(f"...")`` could inline an email or an id, and none of that may reach the metrics store.
    """
    text = _strip_literals(statement)
    text = _UUID_RE.sub("?", text)
    text = _PLACEHOLDER_RE.sub("?", text)
    text = _NUMBER_RE.sub("?", text)
    text = _SPACE_RE.sub(" ", text).strip()
    text = _ARRAY_RE.sub("ARRAY[?...]", text)
    text = _LIST_RE.sub("(?...)", text)
    text = _VALUES_RE.sub("VALUES (?...)", text)
    return text[:NORMALIZED_MAX_CHARS]


@lru_cache(maxsize=4096)
def _fingerprint_of(statement: str) -> tuple[str, str]:
    normalized = normalize(statement)
    return hashlib.sha1(normalized.encode("utf-8"), usedforsecurity=False).hexdigest()[:16], normalized


def fingerprint(statement: str) -> str:
    """16 hex characters of sha1 over the normalised statement."""
    return _fingerprint_of(statement)[0]


# --------------------------------------------------------------------------------------
# Scopes and the aggregate
# --------------------------------------------------------------------------------------


@dataclass
class _FpStats:
    calls: int = 0
    total_ms: float = 0.0
    durations: list[float] = field(default_factory=list)


@dataclass
class Scope:
    """One open request or operation. Mutated only by the thread that opened it."""

    name: str
    kind: str
    parent: Scope | None = None
    thread_id: int = field(default_factory=threading.get_ident)
    started: float = field(default_factory=time.perf_counter)
    labels: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    method: str | None = None
    count: int = 0  # inclusive of closed children
    sql_ms: float = 0.0  # inclusive of closed children
    own_count: int = 0
    errors: int = 0
    pool_wait_ms: float = 0.0
    pool_checked_out_max: int = 0
    fps: dict[str, _FpStats] = field(default_factory=dict)  # own statements only, full mode
    closed: bool = False
    duration_ms: float | None = None


@dataclass
class _ScopeAgg:
    kind: str
    scopes_seen: int = 0
    calls: int = 0
    max_per_scope: int = 0
    sql_ms: float = 0.0
    errors: int = 0
    pool_wait_ms: float = 0.0
    durations: list[float] = field(default_factory=list)  # scope wall time (HTTP duration for requests)
    sql_durations: list[float] = field(default_factory=list)  # per-scope SQL time
    fps: dict[str, dict[str, Any]] = field(default_factory=dict)


_AGG: dict[str, _ScopeAgg] = {}
_NORMALIZED: dict[str, str] = {}


def _reservoir_add(bucket: list[float], seen: int, value: float, size: int | None = None) -> None:
    size = RESERVOIR if size is None else size
    if len(bucket) < size:
        bucket.append(value)
        return
    slot = _RANDOM.randrange(seen)
    if slot < size:
        bucket[slot] = value


def _fold(scope: Scope) -> None:
    """Add a closed scope to the process aggregate and every open collector (one lock per scope)."""
    with _LOCK:
        _fold_into(_AGG, scope)
        for held in _COLLECTORS:
            _fold_into(held.aggregate, scope)
            if held.keep_requests and scope.kind in ("api", "page"):
                held.requests.append(
                    {
                        "request_id": scope.request_id,
                        "scope": scope.name,
                        "kind": scope.kind,
                        "method": scope.method,
                        "queries": scope.count,
                        "sql_ms": round(scope.sql_ms, 3),
                        "duration_ms": round(scope.duration_ms or 0.0, 3),
                    }
                )


def _fold_into(aggregate: dict[str, _ScopeAgg], scope: Scope) -> None:
    """Fold one closed scope into ``aggregate``. Caller holds ``_LOCK``."""
    agg = aggregate.get(scope.name)
    if agg is None:
        agg = aggregate[scope.name] = _ScopeAgg(kind=scope.kind)
    agg.scopes_seen += 1
    agg.calls += scope.count
    agg.max_per_scope = max(agg.max_per_scope, scope.count)
    agg.sql_ms += scope.sql_ms
    agg.errors += scope.errors
    agg.pool_wait_ms += scope.pool_wait_ms
    if scope.duration_ms is not None:
        _reservoir_add(agg.durations, agg.scopes_seen, scope.duration_ms)
    _reservoir_add(agg.sql_durations, agg.scopes_seen, scope.sql_ms)
    for fp, stats in scope.fps.items():
        entry = agg.fps.get(fp)
        if entry is None:
            entry = agg.fps[fp] = {"calls": 0, "scopes": 0, "max_per_scope": 0, "total_ms": 0.0, "durations": []}
        entry["scopes"] += 1
        entry["max_per_scope"] = max(entry["max_per_scope"], stats.calls)
        seen = entry["calls"]
        for offset, duration in enumerate(stats.durations, start=1):
            _reservoir_add(entry["durations"], seen + offset, duration, FP_RESERVOIR)
        entry["calls"] += stats.calls
        entry["total_ms"] += stats.total_ms


def _record_unscoped(duration_ms: float, fp: str | None, error: bool = False) -> None:
    with _LOCK:
        _unscoped_into(_AGG, duration_ms, fp, error)
        for held in _COLLECTORS:
            _unscoped_into(held.aggregate, duration_ms, fp, error)


def _unscoped_into(aggregate: dict[str, _ScopeAgg], duration_ms: float, fp: str | None, error: bool) -> None:
    """Count one unscoped statement in ``aggregate``. Caller holds ``_LOCK``."""
    agg = aggregate.get(UNSCOPED)
    if agg is None:
        agg = aggregate[UNSCOPED] = _ScopeAgg(kind="op")
    agg.calls += 1
    agg.sql_ms += duration_ms
    agg.errors += int(error)
    if fp is not None:
        entry = agg.fps.get(fp)
        if entry is None:
            entry = agg.fps[fp] = {"calls": 0, "scopes": 0, "max_per_scope": 0, "total_ms": 0.0, "durations": []}
        entry["calls"] += 1
        entry["total_ms"] += duration_ms
        _reservoir_add(entry["durations"], entry["calls"], duration_ms, FP_RESERVOIR)


def current() -> Scope | None:
    """The innermost open scope on this thread, if any."""
    scope = _current.get()
    if scope is None or scope.closed or scope.thread_id != threading.get_ident():
        return None
    return scope


def _open(name: str, kind: str, labels: dict[str, Any] | None = None) -> tuple[Scope, Any]:
    scope = Scope(name=name, kind=kind, parent=current(), labels=dict(labels or {}))
    return scope, _current.set(scope)


def _close(scope: Scope, token: Any) -> None:
    if scope.closed:
        return
    scope.closed = True
    scope.duration_ms = (time.perf_counter() - scope.started) * 1000.0
    try:
        _current.reset(token)
    except ValueError:  # closed from another context: fall back to the parent
        _current.set(scope.parent)
    parent = scope.parent
    if parent is not None and not parent.closed:
        parent.count += scope.count
        parent.sql_ms += scope.sql_ms
        parent.errors += scope.errors
        parent.pool_wait_ms += scope.pool_wait_ms
        parent.pool_checked_out_max = max(parent.pool_checked_out_max, scope.pool_checked_out_max)
    _fold(scope)


class _NullOperation:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> bool:
        return False


_NULL_OPERATION = _NullOperation()


def operation(name: str, kind: str = "op", **labels: Any):
    """A profiling scope for non-request work: ``with sql_profile.operation("dag.traverse"):``.

    A no-op (a shared null context manager) when the profiler is off. ``kind`` is ``op`` or ``dag``.
    Labels are kept in memory for the caller; they are not written anywhere, so never pass tenant data.
    """
    if _MODE == "off":
        return _NULL_OPERATION
    return _operation(name, kind, labels)


@contextlib.contextmanager
def _operation(name: str, kind: str, labels: dict[str, Any]) -> Iterator[Scope | None]:
    opened = _guard("open", _open, name, kind, labels)
    if opened is None:  # a profiler fault: run the caller's block unprofiled
        yield None
        return
    scope, token = opened
    try:
        yield scope
    finally:
        _guard("close", _close, scope, token)


def request_totals() -> tuple[int, float] | None:
    """(statement count, SQL ms) for the current request so far, or None when off / no scope."""
    if _MODE == "off":
        return None
    scope = current()
    while scope is not None and scope.kind not in ("api", "page"):
        scope = scope.parent
    if scope is None:
        return None
    return scope.count, round(scope.sql_ms, 2)


def snapshot(reset: bool = False) -> dict[str, Any]:
    """The aggregate since the last reset, ready for ``metrics_db.record_sql_profile``.

    ``{"mode", "scopes": {name: {kind, scopes_seen, calls, max_per_scope, sql_ms, errors, pool_wait_ms,
    durations_ms, sql_durations_ms, fingerprints: {fp: {calls, scopes, max_per_scope, total_ms,
    durations_ms}}}}, "normalized": {fp: text}}``. Parameters are never part of it.
    """
    with _LOCK:
        result = _snapshot_of(_AGG, _NORMALIZED)
        if reset:
            _AGG.clear()
            _NORMALIZED.clear()  # repopulated the next time a statement shape is seen
    return result


def _snapshot_of(aggregate: dict[str, _ScopeAgg], texts: dict[str, str]) -> dict[str, Any]:
    """Copy ``aggregate`` into the snapshot shape. Caller holds ``_LOCK``."""
    scopes = {
        name: {
            "kind": agg.kind,
            "scopes_seen": agg.scopes_seen,
            "calls": agg.calls,
            "max_per_scope": agg.max_per_scope,
            "sql_ms": agg.sql_ms,
            "errors": agg.errors,
            "pool_wait_ms": agg.pool_wait_ms,
            "durations_ms": list(agg.durations),
            "sql_durations_ms": list(agg.sql_durations),
            "fingerprints": {
                fp: {
                    **{k: v for k, v in entry.items() if k != "durations"},
                    "durations_ms": list(entry["durations"]),
                }
                for fp, entry in agg.fps.items()
            },
        }
        for name, agg in aggregate.items()
    }
    used = {fp for scope in scopes.values() for fp in scope["fingerprints"]}
    normalized = {fp: texts[fp] for fp in used if fp in texts}
    return {"mode": _MODE, "scopes": scopes, "normalized": normalized}


class Collector:
    """A private aggregate that sees every scope closed while it is open (``collector()``).

    The process aggregate is shared: ``snapshot(reset=True)`` by one consumer (the perf suite's
    ``instrument_performance``) empties it for everyone, and it keeps no request ids. A collector keeps
    its own copy in the same shape, and optionally one row per request scope, so a sweep can join a
    browser request to its server scope by ``X-Request-ID``. Rows hold counts and timings only.

    For bounded runs only (a sweep, a test): unlike the reservoirs, ``requests`` keeps every row and never
    evicts, so a collector left open on a long-lived server grows without limit.
    """

    def __init__(self, keep_requests: bool = False) -> None:
        self.keep_requests = keep_requests
        self.aggregate: dict[str, _ScopeAgg] = {}
        self.normalized: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []

    def snapshot(self) -> dict[str, Any]:
        """This collector's aggregate in ``snapshot()``'s shape."""
        with _LOCK:
            return _snapshot_of(self.aggregate, self.normalized)

    def request_rows(self) -> list[dict[str, Any]]:
        with _LOCK:
            return list(self.requests)


_COLLECTORS: list[Collector] = []


@contextlib.contextmanager
def collector(keep_requests: bool = False) -> Iterator[Collector | None]:
    """Collect every scope closed inside the block into a private ``Collector``.

    Yields None (and attaches nothing) when the profiler is off. Additive: the process aggregate,
    ``snapshot()`` and ``reset()`` behave exactly as without it.
    """
    if _MODE == "off":
        yield None
        return
    held = Collector(keep_requests=keep_requests)
    with _LOCK:
        _COLLECTORS.append(held)
    try:
        yield held
    finally:
        with _LOCK:
            if held in _COLLECTORS:
                _COLLECTORS.remove(held)


def normalized_text(fp: str) -> str | None:
    """The normalised statement behind a fingerprint seen in ``full`` mode (literals already stripped)."""
    return _NORMALIZED.get(fp)


def reset() -> None:
    with _LOCK:
        _AGG.clear()
        _NORMALIZED.clear()


# --------------------------------------------------------------------------------------
# Event handlers (every one wrapped: a fault is logged once and swallowed)
# --------------------------------------------------------------------------------------


def _guard(where: str, fn, *args: Any) -> Any:
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 -- a profiler fault must never fail the request
        if where not in _FAULTS_LOGGED:
            _FAULTS_LOGGED.add(where)
            LOGGER.debug("sql_profile: %s handler failed; continuing without it", where, exc_info=True)
        return None


_T0 = "_bize_sqlprof_t0"


def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
    # `parameters` is deliberately never touched.
    if context is not None:
        _guard("before", setattr, context, _T0, time.perf_counter())


def _attribute(statement: str, context: Any, error: bool) -> None:
    t0 = getattr(context, _T0, None) if context is not None else None
    duration_ms = (time.perf_counter() - t0) * 1000.0 if t0 is not None else 0.0
    fp = None
    if _MODE == "full":
        fp, normalized = _fingerprint_of(statement)
        if fp not in _NORMALIZED:
            _NORMALIZED[fp] = normalized
        # Unlocked on purpose, like the _NORMALIZED write above: this runs once per statement. Iterate a
        # snapshot so a collector closing on another thread can't change the list under us (free-threaded builds).
        for held in tuple(_COLLECTORS):
            if fp not in held.normalized:
                held.normalized[fp] = normalized
    scope = current()
    if scope is None:
        _record_unscoped(duration_ms, fp, error)
        return
    scope.count += 1
    scope.own_count += 1
    scope.sql_ms += duration_ms
    scope.errors += int(error)
    if fp is not None:
        stats = scope.fps.get(fp)
        if stats is None:
            stats = scope.fps[fp] = _FpStats()
        stats.calls += 1
        stats.total_ms += duration_ms
        if len(stats.durations) < FP_RESERVOIR:
            stats.durations.append(duration_ms)


def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
    _guard("after", _attribute, statement, context, False)


def _handle_error(exception_context):
    statement = getattr(exception_context, "statement", None)
    if statement is not None:
        _guard("error", _attribute, statement, exception_context.execution_context, True)


def _checkout(dbapi_connection, connection_record, connection_proxy):  # noqa: ARG001
    scope = current()
    if scope is None:
        return
    pool_obj = getattr(connection_proxy, "_pool", None)
    checked_out = pool_obj.checkedout() if pool_obj is not None and hasattr(pool_obj, "checkedout") else 0
    scope.pool_checked_out_max = max(scope.pool_checked_out_max, checked_out)


def _guarded_checkout(dbapi_connection, connection_record, connection_proxy):
    _guard("checkout", _checkout, dbapi_connection, connection_record, connection_proxy)


def _record_pool_wait(ms: float) -> None:
    scope = current()
    if scope is not None:
        scope.pool_wait_ms += ms


def _wrap_pool(engine: Any) -> bool:
    """Time ``QueuePool._do_get`` (private API, pinned by tests). Returns False when it cannot.

    Keyed by engine: ``engine.dispose()`` swaps in a new pool, and the ``engine_disposed`` listener
    moves the wrapper onto it, so pool wait keeps working and the old pool is not kept alive.
    """
    pool = engine.pool
    held = _POOL_WRAPPED.get(id(engine))
    if held is not None and held is pool:
        return True
    _unwrap_pool(engine)
    original = getattr(pool, "_do_get", None)
    if original is None or not callable(original):
        LOGGER.info("sql_profile: pool has no _do_get; pool wait degrades to the checkout gauge")
        return False

    def _timed_do_get():
        t0 = time.perf_counter()
        try:
            return original()
        finally:
            _guard("pool", _record_pool_wait, (time.perf_counter() - t0) * 1000.0)

    pool._do_get = _timed_do_get
    _POOL_WRAPPED[id(engine)] = pool
    return True


def _unwrap_pool(engine: Any) -> None:
    pool = _POOL_WRAPPED.pop(id(engine), None)
    if pool is not None:
        with contextlib.suppress(AttributeError):
            del pool._do_get  # drops the instance attribute; the class method shows through again


def _engine_disposed(engine: Any) -> None:
    if _MODE == "full" and id(engine) in _ENGINES:
        _wrap_pool(engine)
    else:
        _unwrap_pool(engine)


def _guarded_engine_disposed(engine: Any) -> None:
    _guard("engine_disposed", _engine_disposed, engine)


def pool_wait_supported(engine: Any) -> bool:
    return _POOL_WRAPPED.get(id(engine)) is engine.pool


# --------------------------------------------------------------------------------------
# Request scopes via Flask signals
# --------------------------------------------------------------------------------------

_REQUEST_TOKEN = "_bize_sqlprof_request"


def _request_started(sender, **extra):  # noqa: ARG001
    if _MODE == "off":
        return
    from flask import g, request

    endpoint = request.endpoint or "<unmatched>"
    kind = "api" if request.path.startswith("/api/") else "page"
    scope, token = _open(endpoint, kind)
    try:
        scope.method = request.method
        g._bize_sqlprof_request = (scope, token)
    except Exception:
        # Never leave an unclosable scope in the thread's context: gthread reuses the thread, and
        # every later request on it would nest under the zombie.
        _current.reset(token)
        raise


def _request_tearing_down(sender, exc=None, **extra):  # noqa: ARG001
    from flask import g

    held = g.pop(_REQUEST_TOKEN, None)
    if held is None:
        return
    scope, token = held
    scope.request_id = getattr(g, "request_id", None)
    _close(scope, token)


def _connect_signals() -> None:
    global _SIGNALS_CONNECTED
    if _SIGNALS_CONNECTED:
        return
    from flask import request_started, request_tearing_down

    request_started.connect(_guarded_started, weak=False)
    request_tearing_down.connect(_guarded_tearing_down, weak=False)
    _SIGNALS_CONNECTED = True


def _disconnect_signals() -> None:
    global _SIGNALS_CONNECTED
    if not _SIGNALS_CONNECTED:
        return
    from flask import request_started, request_tearing_down

    request_started.disconnect(_guarded_started)
    request_tearing_down.disconnect(_guarded_tearing_down)
    _SIGNALS_CONNECTED = False


def _guarded_started(sender, **extra):
    _guard("request_started", lambda: _request_started(sender, **extra))


def _guarded_tearing_down(sender, **extra):
    _guard("request_tearing_down", lambda: _request_tearing_down(sender, **extra))


# --------------------------------------------------------------------------------------
# Install / uninstall
# --------------------------------------------------------------------------------------

_ENGINE_EVENTS = (
    ("before_cursor_execute", _before_cursor_execute),
    ("after_cursor_execute", _after_cursor_execute),
    ("handle_error", _handle_error),
)


def install(engine: Any, profile_mode: str) -> bool:
    """Attach the profiler to ``engine`` in ``profile_mode``. ``off`` attaches nothing.

    Idempotent. Returns True when listeners are attached after the call.
    """
    global _MODE
    from sqlalchemy import event

    if profile_mode not in MODES:
        raise ValueError(f"unknown sql_profile mode {profile_mode!r}")
    if profile_mode == "off":
        return False
    with _LOCK:
        _MODE = profile_mode
    if id(engine) not in _ENGINES:
        for name, handler in _ENGINE_EVENTS:
            event.listen(engine, name, handler)
        event.listen(engine, "checkout", _guarded_checkout)
        event.listen(engine, "engine_disposed", _guarded_engine_disposed)
        _ENGINES[id(engine)] = engine
    if profile_mode == "full":
        _guard("wrap_pool", _wrap_pool, engine)
    else:
        _unwrap_pool(engine)
    _connect_signals()
    return True


def uninstall(engine: Any | None = None) -> None:
    """Remove every listener (from one engine, or all) and switch the profiler off."""
    global _MODE
    from sqlalchemy import event

    targets = [engine] if engine is not None else list(_ENGINES.values())
    for target in targets:
        if _ENGINES.pop(id(target), None) is None:
            continue
        for name, handler in _ENGINE_EVENTS:
            if event.contains(target, name, handler):
                event.remove(target, name, handler)
        if event.contains(target, "checkout", _guarded_checkout):
            event.remove(target, "checkout", _guarded_checkout)
        if event.contains(target, "engine_disposed", _guarded_engine_disposed):
            event.remove(target, "engine_disposed", _guarded_engine_disposed)
        _unwrap_pool(target)
    if not _ENGINES:
        _disconnect_signals()
        with _LOCK:
            _MODE = "off"


def installed_on(engine: Any) -> bool:
    return id(engine) in _ENGINES


@contextlib.contextmanager
def enabled(engine: Any, profile_mode: str = "counts") -> Iterator[None]:
    """Switch the profiler on for a block (tests, scripts), restoring the previous state after.

    If it is already on, the block keeps the current mode unless ``full`` is asked for.
    """
    previous_mode = _MODE
    was_installed = installed_on(engine)
    wanted = profile_mode
    if was_installed and not (profile_mode == "full" and previous_mode != "full"):
        wanted = previous_mode
    install(engine, wanted)
    try:
        yield
    finally:
        if not was_installed:
            uninstall(engine)
            if _ENGINES:  # another engine is still profiled: give it back its mode
                _set_mode(previous_mode)
        elif wanted != previous_mode:
            install(engine, previous_mode)


def _set_mode(profile_mode: str) -> None:
    global _MODE
    with _LOCK:
        _MODE = profile_mode


def configure_sql_profile(app: Any, config: Any, engine: Any | None = None) -> str:  # noqa: ARG001
    """Boot hook from app_factory: read the mode once; attach nothing when it is off."""
    profile_mode = resolve_mode(getattr(config, "sql_profile_mode", None))
    if profile_mode == "off":
        return profile_mode
    if engine is None:
        from app.core.db import engine

    install(engine, profile_mode)
    LOGGER.info("sql_profile: %s mode on", profile_mode)
    return profile_mode
