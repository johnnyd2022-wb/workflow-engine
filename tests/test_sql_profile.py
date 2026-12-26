"""PERF-SQLPROF-CORE: the central SQL profiler (app/observability/sql_profile.py).

Spec: .agents/specs/sql-profiler.md. Each test names the acceptance criterion it pins.
The tests use their own engine on the test database, so the app's engine and its guards are untouched,
and restore the profiler to the state they found it in.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import threading
import time
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import QueuePool

from app.observability import sql_profile
from app.observability.tracing import traced

PROFILER_HANDLERS = {
    "before_cursor_execute": sql_profile._before_cursor_execute,
    "after_cursor_execute": sql_profile._after_cursor_execute,
    "handle_error": sql_profile._handle_error,
    "checkout": sql_profile._guarded_checkout,
}


@pytest.fixture
def clean_profiler():
    """Profiler off and empty for the test; whatever was installed before is put back after."""
    previous = [(engine, sql_profile.mode()) for engine in list(sql_profile._ENGINES.values())]
    sql_profile.uninstall()
    sql_profile.reset()
    yield
    sql_profile.uninstall()
    sql_profile.reset()
    for engine, mode in previous:
        sql_profile.install(engine, mode)


@pytest.fixture
def engine(clean_profiler):
    from app.core.db import DATABASE_URL

    eng = create_engine(DATABASE_URL, hide_parameters=True, pool_size=2, max_overflow=0)
    yield eng
    sql_profile.uninstall(eng)
    eng.dispose()


def _run(eng, n: int = 1, sql: str = "SELECT 1") -> None:
    with eng.connect() as conn:
        for _ in range(n):
            conn.execute(text(sql)).all()


def _dispatch(eng, name: str):
    """Where SQLAlchemy keeps each event's listeners: connection, dialect (handle_error) or pool (checkout)."""
    for dispatch in (eng.dispatch, eng.dialect.dispatch, eng.pool.dispatch):
        try:
            return list(getattr(dispatch, name))
        except AttributeError:
            continue
    raise AssertionError(f"no dispatch carries {name}")


def _profiler_listeners(eng) -> dict[str, bool]:
    # event.contains, not identity: SQLAlchemy wraps some listeners in signature adapters.
    return {name: event.contains(eng, name, handler) for name, handler in PROFILER_HANDLERS.items()}


# --------------------------------------------------------------------------------------
# AC1: off attaches nothing; config resolution
# --------------------------------------------------------------------------------------


def test_off_attaches_no_listener_to_the_engine(engine, monkeypatch):
    monkeypatch.delenv(sql_profile.ENV_VAR, raising=False)
    before = {name: _dispatch(engine, name) for name in PROFILER_HANDLERS}

    mode = sql_profile.configure_sql_profile(None, SimpleNamespace(sql_profile_mode="off"), engine=engine)

    assert mode == "off"
    assert {name: _dispatch(engine, name) for name in PROFILER_HANDLERS} == before
    assert not any(_profiler_listeners(engine).values())
    assert sql_profile._SIGNALS_CONNECTED is False
    assert sql_profile.operation("x") is sql_profile._NULL_OPERATION
    assert sql_profile.request_totals() is None


def test_counts_attaches_the_listeners_and_uninstall_removes_them(engine, monkeypatch):
    monkeypatch.delenv(sql_profile.ENV_VAR, raising=False)
    sql_profile.configure_sql_profile(None, SimpleNamespace(sql_profile_mode="counts"), engine=engine)
    assert all(_profiler_listeners(engine).values())
    counts = {name: len(_dispatch(engine, name)) for name in PROFILER_HANDLERS}

    sql_profile.install(engine, "counts")  # idempotent: no second copy
    assert {name: len(_dispatch(engine, name)) for name in PROFILER_HANDLERS} == counts

    sql_profile.uninstall(engine)
    assert not any(_profiler_listeners(engine).values())
    assert sql_profile.mode() == "off"


def test_create_app_with_profile_off_leaves_the_app_engine_bare(clean_profiler, monkeypatch):
    from app.api.app_factory import create_app
    from app.core.db import engine as app_engine

    monkeypatch.setenv(sql_profile.ENV_VAR, "off")
    create_app()
    assert not any(_profiler_listeners(app_engine).values())


@pytest.mark.parametrize(
    ("env", "ini", "expected"),
    [
        (None, "counts", "counts"),
        ("full", "off", "full"),
        ("OFF", "full", "off"),
        (None, None, "off"),
        ("loud", "counts", "off"),
    ],
)
def test_env_var_overrides_ini_and_unknown_is_off(monkeypatch, env, ini, expected):
    if env is None:
        monkeypatch.delenv(sql_profile.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(sql_profile.ENV_VAR, env)
    assert sql_profile.resolve_mode(ini) == expected


@pytest.mark.parametrize(("name", "expected"), [("prod", "off"), ("test", "counts"), ("local", "counts")])
def test_ini_files_set_the_agreed_modes(name, expected):
    import configparser
    from pathlib import Path

    for suffix in (".ini", ".ini.template"):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(Path(__file__).resolve().parents[1] / "app" / "config" / f"{name}{suffix}")
        assert parser.get("observability", "sql_profile") == expected, f"{name}{suffix}"


# --------------------------------------------------------------------------------------
# AC2: scopes -- requests, operations, nesting, unscoped, @traced
# --------------------------------------------------------------------------------------


def test_operation_counts_and_times_its_statements(engine):
    sql_profile.install(engine, "counts")
    with sql_profile.operation("dag.example", kind="dag") as scope:
        _run(engine, 3)
    assert scope.count == 3 and scope.own_count == 3
    assert scope.sql_ms > 0
    agg = sql_profile.snapshot()["scopes"]["dag.example"]
    assert (agg["kind"], agg["scopes_seen"], agg["calls"], agg["max_per_scope"]) == ("dag", 1, 3, 3)
    assert agg["fingerprints"] == {}, "counts mode must not look at statement text"


def test_nested_scopes_attribute_to_innermost_and_roll_up(engine):
    sql_profile.install(engine, "full")
    with sql_profile.operation("outer") as outer:
        _run(engine, 1, "SELECT 1")
        with sql_profile.operation("inner") as inner:
            _run(engine, 2, "SELECT 2")
        _run(engine, 1, "SELECT 1")
    assert (inner.count, inner.own_count) == (2, 2)
    assert (outer.count, outer.own_count) == (4, 2)
    snap = sql_profile.snapshot()["scopes"]
    assert snap["outer"]["calls"] == 4
    assert {fp: v["calls"] for fp, v in snap["outer"]["fingerprints"].items()} == {
        sql_profile.fingerprint("SELECT 1"): 2
    }
    assert {fp: v["calls"] for fp, v in snap["inner"]["fingerprints"].items()} == {
        sql_profile.fingerprint("SELECT 2"): 2
    }


def test_statements_outside_any_scope_are_counted_unscoped(engine):
    sql_profile.install(engine, "counts")
    _run(engine, 2)
    assert sql_profile.snapshot()["scopes"][sql_profile.UNSCOPED]["calls"] == 2


def test_traced_functions_get_a_profiling_scope(engine):
    sql_profile.install(engine, "counts")

    @traced("dag.example_traced")
    def work():
        _run(engine, 2)

    @traced("auth.example")
    def other():
        _run(engine, 1)

    work()
    other()
    scopes = sql_profile.snapshot()["scopes"]
    assert (scopes["dag.example_traced"]["kind"], scopes["dag.example_traced"]["calls"]) == ("dag", 2)
    assert (scopes["auth.example"]["kind"], scopes["auth.example"]["calls"]) == ("op", 1)


def test_scope_from_another_thread_is_never_borrowed(engine):
    """A thread that inherits the parent's context still lands in unscoped, not in the parent scope."""
    sql_profile.install(engine, "counts")
    with sql_profile.operation("parent") as parent:
        ctx = contextvars.copy_context()
        worker = threading.Thread(target=ctx.run, args=(_run, engine, 2))
        worker.start()
        worker.join()
    assert parent.count == 0
    assert sql_profile.snapshot()["scopes"][sql_profile.UNSCOPED]["calls"] == 2


def test_concurrent_threads_never_cross_attribute(engine):
    """gthread model: many request threads at once, statements interleaved, each counted to its own scope."""
    threads_n = 6
    engine.pool.dispose()
    eng = create_engine(engine.url, hide_parameters=True, pool_size=threads_n, max_overflow=0)
    sql_profile.install(eng, "full")
    barrier = threading.Barrier(threads_n)
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            with sql_profile.operation(f"op{i}"), eng.connect() as conn:
                for step in range(threads_n):
                    barrier.wait(timeout=10)  # every thread runs its next statement in the same window
                    if step <= i:
                        conn.execute(text(f"SELECT {i}")).all()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert not errors
        scopes = sql_profile.snapshot()["scopes"]
        for i in range(threads_n):
            assert scopes[f"op{i}"]["calls"] == i + 1, f"op{i}"
            assert set(scopes[f"op{i}"]["fingerprints"]) == {sql_profile.fingerprint(f"SELECT {i}")}
        assert scopes.get(sql_profile.UNSCOPED, {}).get("calls", 0) == 0
    finally:
        sql_profile.uninstall(eng)
        eng.dispose()


class _RecordingLogger:
    def __init__(self):
        self.entries: list[dict] = []

    def info(self, event, **fields):
        self.entries.append({"event": event, **fields})


@contextlib.contextmanager
def captured_access_log():
    """The access log's own entries. Swaps the module's logger rather than relying on structlog capture,
    which an earlier test's cache_logger_on_first_use configuration silently bypasses."""
    from app.observability import middleware

    recorder = _RecordingLogger()
    original = middleware._ACCESS_LOGGER
    middleware._ACCESS_LOGGER = recorder
    try:
        yield recorder.entries
    finally:
        middleware._ACCESS_LOGGER = original


def _tiny_app(eng) -> Flask:
    from app.observability.middleware import setup_observability

    app = Flask(__name__)
    setup_observability(app)

    @app.get("/api/thing")
    def thing():
        _run(eng, 3)
        return {"ok": True}

    @app.get("/page")
    def page():
        _run(eng, 1)
        return "ok"

    @traced("dag.inside_request")
    def inner():
        _run(eng, 2)

    @app.get("/api/nested")
    def nested():
        _run(eng, 1)
        inner()
        return {"ok": True}

    return app


def test_request_scope_names_the_endpoint_and_feeds_the_access_log(engine):
    sql_profile.install(engine, "counts")
    client = _tiny_app(engine).test_client()
    with captured_access_log() as logs:
        assert client.get("/api/thing", headers={"X-Request-ID": "req-abcdef12"}).status_code == 200
        client.get("/page")
    access = [entry for entry in logs if entry.get("event") == "http_request"]
    assert [(e["sql_count"], e["sql_ms"] > 0) for e in access] == [(3, True), (1, True)]
    scopes = sql_profile.snapshot()["scopes"]
    assert (scopes["thing"]["kind"], scopes["thing"]["calls"]) == ("api", 3)
    assert (scopes["page"]["kind"], scopes["page"]["calls"]) == ("page", 1)
    assert scopes["thing"]["durations_ms"] and scopes["thing"]["durations_ms"][0] > 0


def test_request_count_includes_traced_calls_inside_it(engine):
    """AC8: the request count is the whole request (as the old perf listener counted), nested scopes included.

    test_perf_budgets reads request_totals() at request_finished; so does this.
    """
    from flask import request_finished

    sql_profile.install(engine, "full")
    seen: list[int] = []

    def at_finished(sender, response, **extra):
        seen.append(sql_profile.request_totals()[0])

    request_finished.connect(at_finished)
    try:
        with captured_access_log() as logs:
            assert _tiny_app(engine).test_client().get("/api/nested").status_code == 200
    finally:
        request_finished.disconnect(at_finished)
    assert seen == [3]
    assert [e["sql_count"] for e in logs if e.get("event") == "http_request"] == [3]
    scopes = sql_profile.snapshot()["scopes"]
    assert scopes["nested"]["calls"] == 3, "inclusive of the traced call"
    assert scopes["dag.inside_request"]["calls"] == 2
    assert sum(fp["calls"] for fp in scopes["nested"]["fingerprints"].values()) == 1, "own statements only"


def test_access_log_has_no_sql_fields_when_off(engine):
    client = _tiny_app(engine).test_client()
    with captured_access_log() as logs:
        client.get("/api/thing")
    access = [entry for entry in logs if entry.get("event") == "http_request"]
    assert access and "sql_count" not in access[0] and "sql_ms" not in access[0]


def test_requests_on_a_reused_thread_start_clean(engine):
    """gthread reuses threads: the second request must not nest under the first."""
    sql_profile.install(engine, "counts")
    client = _tiny_app(engine).test_client()
    client.get("/api/thing")
    client.get("/api/thing")
    assert sql_profile.current() is None
    thing = sql_profile.snapshot()["scopes"]["thing"]
    assert (thing["scopes_seen"], thing["calls"], thing["max_per_scope"]) == (2, 6, 3)


# --------------------------------------------------------------------------------------
# AC3: faults never fail a request; parameters are never read; errors are counted
# --------------------------------------------------------------------------------------


class _Untouchable:
    """Parameters that blow up on any access: proves the handlers never read them."""

    def __getattribute__(self, name):
        raise AssertionError(f"profiler touched parameters ({name})")

    def __len__(self):
        raise AssertionError("profiler touched parameters (len)")

    def __iter__(self):
        raise AssertionError("profiler touched parameters (iter)")


def test_handlers_never_read_parameters(clean_profiler):
    sql_profile._set_mode("full")
    try:
        context = SimpleNamespace()
        params = _Untouchable()
        sql_profile._before_cursor_execute(None, None, "SELECT %(x)s", params, context, False)
        sql_profile._after_cursor_execute(None, None, "SELECT %(x)s", params, context, False)
    finally:
        sql_profile._set_mode("off")
    assert sql_profile.snapshot()["scopes"][sql_profile.UNSCOPED]["calls"] == 1


def test_a_profiler_fault_never_fails_the_statement(engine, monkeypatch):
    sql_profile.install(engine, "full")

    def boom(*args, **kwargs):
        raise RuntimeError("profiler bug")

    monkeypatch.setattr(sql_profile, "_attribute", boom)
    monkeypatch.setattr(sql_profile, "_record_pool_wait", boom)
    monkeypatch.setattr(sql_profile, "_checkout", boom)
    with sql_profile.operation("faulty"), engine.connect() as conn:
        assert conn.execute(text("SELECT 41 + 1")).scalar() == 42
    client = _tiny_app(engine).test_client()
    monkeypatch.setattr(sql_profile, "_open", boom)
    assert client.get("/api/thing").status_code == 200

    @traced("dag.still_runs")
    def traced_work():
        return 7

    assert traced_work() == 7, "a fault opening an operation scope must not stop the traced function"
    with sql_profile.operation("unprofiled") as scope:
        assert scope is None


def test_failed_statements_are_counted_as_errors(engine):
    sql_profile.install(engine, "counts")
    with sql_profile.operation("fails") as scope, engine.connect() as conn:
        with pytest.raises(Exception, match="division by zero"):
            conn.execute(text("SELECT 1 / 0"))
    assert (scope.count, scope.errors) == (1, 1)


def test_install_keeps_hide_parameters(clean_profiler):
    """A pin, not a proof: install() never touches the flag. AC3's proof is test_handlers_never_read_parameters."""
    from app.core.db import engine as app_engine

    sql_profile.install(app_engine, "full")
    assert app_engine.hide_parameters is True


def test_snapshot_never_holds_an_inlined_literal(engine):
    sql_profile.install(engine, "full")
    number = "4242424242424242424"  # longer than any timing in the snapshot, whose digits can't then contain it
    with sql_profile.operation("raw"):
        _run(
            engine, 1, f"SELECT 'jane.doe@example.com' AS email, 'b3c1a0e2-0f5d-4c8e-9a51-2f6a3d9e7c10' AS id, {number}"
        )
    dumped = json.dumps(sql_profile.snapshot())
    for literal in ("jane.doe@example.com", "b3c1a0e2", number):
        assert literal not in dumped


# --------------------------------------------------------------------------------------
# AC4: the fingerprint normaliser strips every literal
# --------------------------------------------------------------------------------------

LITERAL_STATEMENTS = [
    (
        "SELECT * FROM users WHERE email = 'jane.o''brien@example.com' AND org_id = "
        "'3f2b9c1e-5a7d-4e2f-8b6a-1c9d0e7f4a21'",
        ["jane", "example.com", "3f2b9c1e", "4a21"],
    ),
    ("SELECT * FROM t WHERE id = 3f2b9c1e-5a7d-4e2f-8b6a-1c9d0e7f4a21", ["3f2b9c1e"]),
    (
        "SELECT * FROM items WHERE qty > 12.50 AND n = -7 AND x < 1e6 AND h = 0xFF LIMIT 25 OFFSET 50",
        ["12.50", "-7", "1e6", "0xFF", "25", "50"],
    ),
    ("SELECT * FROM items WHERE id IN (101, 202, 303)", ["101", "202", "303"]),
    ("SELECT * FROM items WHERE id IN ('a@b.co', 'c@d.co')", ["a@b.co", "c@d.co"]),
    (
        "INSERT INTO t (a, b) VALUES (1, 'secret'), (2, 'hidden'), (3, 'gone')",
        ["secret", "hidden", "gone", "1", "2", "3"],
    ),
    ("SELECT $tag$ Jane's notes $tag$, E'esc\\'aped', $$body$$", ["Jane", "notes", "aped", "body"]),
    ("SELECT 1 -- jane@example.com\n/* org 42 */ FROM t", ["jane@example.com", "42"]),
    ("SELECT * FROM t WHERE a = ANY(ARRAY[5, 6, 7])", ["5", "6", "7"]),
    # A comment marker inside a string must not unbalance the quotes (it used to leak "jane").
    ("SELECT 'jane--x@example.com', 'bob/*b@c.d*/' FROM t", ["jane", "example.com", "bob", "b@c.d"]),
    # A quote inside a comment must not open a string that swallows the real one.
    ("SELECT 1 -- don't\nFROM t WHERE email = 'kim@example.com'", ["kim@example.com", "don"]),
    ("SELECT 'truncated statement with alice@example.com", ["truncated", "alice@example.com"]),
    ("SELECT U&'d\\0061ta', B'0101', N'nat', X'1F'", ["0061", "0101", "nat", "1F"]),
    # Found by the grader: dollar tags with digits, nested comments, PG16 numbers, open strings.
    ("SELECT $a1$ secretA $a1$, $_x9$secretC$_x9$, $T$secretT$T$", ["secretA", "secretC", "secretT"]),
    ("SELECT /* a /* b */ secretH */ 1", ["secretH", "*/"]),
    ("SELECT 1_000_000, 0b1010, 0o17, 0x_FF, 1.5e+3x", ["000", "1010", "o17", "_FF", "5e", "3x"]),
    ("SELECT E'unterminated \\' secretL", ["secretL"]),
    ("SELECT $$secretV", ["secretV"]),
    (
        "SELECT '{\"email\": \"pat@example.com\"}'::jsonb, 'c0ffee00-0000-4000-8000-000000000001'::uuid",
        ["pat@", "c0ffee00"],
    ),
]


@pytest.mark.parametrize(("statement", "literals"), LITERAL_STATEMENTS)
def test_normalize_strips_every_literal(statement, literals):
    normalized = sql_profile.normalize(statement)
    for literal in literals:
        assert literal not in normalized, f"{literal!r} survived: {normalized}"


def test_normalize_collapses_lists_and_placeholders_to_one_shape():
    same = [
        "SELECT * FROM items WHERE id IN (1, 2, 3)",
        "SELECT * FROM items WHERE id IN (%(id_1)s, %(id_2)s)",
        "SELECT * FROM items  WHERE id IN (__[POSTCOMPILE_id_1])",
        "SELECT * FROM items\nWHERE id IN ($1, $2, $3, $4)",
    ]
    assert len({sql_profile.normalize(s) for s in same}) == 1
    assert sql_profile.normalize(same[0]) == "SELECT * FROM items WHERE id IN (?...)"
    assert (
        sql_profile.normalize("INSERT INTO t (a, b) VALUES (%s, %s), (%s, %s)") == "INSERT INTO t (a, b) VALUES (?...)"
    )


def test_normalize_keeps_quoted_identifiers_whole():
    assert sql_profile.normalize('SELECT "odd--name", "x/*y*/" FROM t') == 'SELECT "odd--name", "x/*y*/" FROM t'


def test_normalize_keeps_identifiers_casts_and_structure():
    normalized = sql_profile.normalize(
        'SELECT t1.col_2, "Table9".x::int FROM t1 JOIN "Table9" ON t1.id = "Table9".t1_id'
    )
    assert normalized == 'SELECT t1.col_2, "Table9".x::int FROM t1 JOIN "Table9" ON t1.id = "Table9".t1_id'


def test_fingerprint_is_16_hex_and_literal_blind():
    a = sql_profile.fingerprint("SELECT * FROM t WHERE email = 'a@b.co'")
    b = sql_profile.fingerprint("SELECT * FROM t WHERE email = 'z@y.co'")
    c = sql_profile.fingerprint("SELECT * FROM u WHERE email = 'a@b.co'")
    assert a == b != c
    assert len(a) == 16 and int(a, 16) >= 0


# --------------------------------------------------------------------------------------
# AC5: pool wait in full mode, pinned to QueuePool._do_get, degrading gracefully
# --------------------------------------------------------------------------------------


def test_queuepool_still_has_the_private_do_get_we_wrap():
    """Pin: if a SQLAlchemy upgrade drops QueuePool._do_get, pool wait degrades -- update sql_profile._wrap_pool."""
    assert callable(getattr(QueuePool, "_do_get", None))


def test_full_mode_measures_pool_wait(clean_profiler):
    from app.core.db import DATABASE_URL

    eng = create_engine(DATABASE_URL, hide_parameters=True, pool_size=1, max_overflow=0, pool_timeout=10)
    try:
        sql_profile.install(eng, "full")
        assert sql_profile.pool_wait_supported(eng)
        held = threading.Event()

        def hog():
            with eng.connect():
                held.set()
                time.sleep(0.4)

        t = threading.Thread(target=hog)
        t.start()
        held.wait(5)
        with sql_profile.operation("waits") as scope, eng.connect() as conn:
            conn.execute(text("SELECT 1")).all()
        t.join()
        assert scope.pool_wait_ms >= 250, scope.pool_wait_ms
        assert scope.pool_checked_out_max == 1
        assert sql_profile.snapshot()["scopes"]["waits"]["pool_wait_ms"] >= 250
        pool = eng.pool
        assert "_do_get" in vars(pool)
        sql_profile.uninstall(eng)
        assert "_do_get" not in vars(pool), "uninstall must unwrap the very pool it wrapped"
    finally:
        sql_profile.uninstall(eng)
        eng.dispose()


def test_pool_wait_survives_engine_dispose(engine):
    """dispose() swaps in a new pool: the wrapper moves to it and the old pool is released."""
    sql_profile.install(engine, "full")
    old_pool = engine.pool
    engine.dispose()
    assert engine.pool is not old_pool
    assert sql_profile.pool_wait_supported(engine)
    assert "_do_get" in vars(engine.pool) and "_do_get" not in vars(old_pool)
    assert all(pool is not old_pool for pool in sql_profile._POOL_WRAPPED.values())
    new_pool = engine.pool
    sql_profile.uninstall(engine)
    assert "_do_get" not in vars(new_pool)


def test_counts_mode_does_not_wrap_the_pool(engine):
    sql_profile.install(engine, "counts")
    assert not sql_profile.pool_wait_supported(engine)
    assert "_do_get" not in vars(engine.pool)


def test_pool_without_do_get_degrades_to_the_gauge(engine, monkeypatch):
    monkeypatch.setattr(type(engine.pool), "_do_get", None)
    sql_profile.install(engine, "full")
    assert not sql_profile.pool_wait_supported(engine)
    monkeypatch.undo()
    with sql_profile.operation("degraded") as scope:
        _run(engine, 1)
    assert scope.count == 1 and scope.pool_wait_ms == 0


# --------------------------------------------------------------------------------------
# enabled(): tests and scripts switch the profiler on for a block
# --------------------------------------------------------------------------------------


def test_enabled_restores_the_previous_state(engine):
    with sql_profile.enabled(engine, "full"):
        assert sql_profile.mode() == "full" and sql_profile.pool_wait_supported(engine)
    assert sql_profile.mode() == "off" and not sql_profile.installed_on(engine)

    sql_profile.install(engine, "counts")
    with sql_profile.enabled(engine, "full"):
        assert sql_profile.mode() == "full"
    assert sql_profile.mode() == "counts" and sql_profile.installed_on(engine)
    assert not sql_profile.pool_wait_supported(engine)


def test_reservoir_bounds_memory(engine, monkeypatch):
    monkeypatch.setattr(sql_profile, "RESERVOIR", 4)
    monkeypatch.setattr(sql_profile, "FP_RESERVOIR", 4)
    sql_profile.install(engine, "full")
    for _ in range(10):
        with sql_profile.operation("many"):
            _run(engine, 1)
    many = sql_profile.snapshot()["scopes"]["many"]
    assert many["scopes_seen"] == 10 and len(many["durations_ms"]) == 4
    (fp,) = many["fingerprints"].values()
    assert fp["calls"] == 10 and len(fp["durations_ms"]) == 4


def test_listeners_are_engine_events_not_session_events(engine):
    """The tenant filter owns do_orm_execute; the profiler must not add a second session hook."""
    from sqlalchemy.orm import Session

    sql_profile.install(engine, "full")
    session = Session(bind=engine)
    try:
        assert not any(getattr(fn, "__module__", "") == sql_profile.__name__ for fn in session.dispatch.do_orm_execute)
    finally:
        session.close()
    assert event.contains(engine, "after_cursor_execute", sql_profile._after_cursor_execute)


def test_a_failed_request_scope_store_leaves_no_zombie_scope(engine):
    """If the scope cannot be stored on g, it is popped again: a reused thread must not nest under it."""
    from flask.ctx import _AppCtxGlobals

    class RefusingG(_AppCtxGlobals):
        def __setattr__(self, name, value):
            if name == "_bize_sqlprof_request":
                raise RuntimeError("g refused the store")
            super().__setattr__(name, value)

    sql_profile.install(engine, "counts")
    app = _tiny_app(engine)
    app.app_ctx_globals_class = RefusingG
    client = app.test_client()
    assert client.get("/api/thing").status_code == 200
    assert sql_profile.current() is None
    with sql_profile.operation("after") as after:
        assert after.parent is None


# --------------------------------------------------------------------------------------
# PERF-SQLPROF-SWEEP: collector() (spec .agents/specs/sql-sweep.md AC1, AC2)
# --------------------------------------------------------------------------------------


def test_collector_is_a_noop_when_the_profiler_is_off(engine):
    with sql_profile.collector(keep_requests=True) as held:
        _run(engine, 2)
    assert held is None
    assert sql_profile._COLLECTORS == []


def test_collector_sees_scopes_closed_inside_it_and_nothing_after(engine):
    sql_profile.install(engine, "full")
    with sql_profile.operation("before"):
        _run(engine, 1)
    with sql_profile.collector() as held:
        with sql_profile.operation("outer", kind="dag"):
            _run(engine, 1, "SELECT 1")
            with sql_profile.operation("inner"):
                _run(engine, 2, "SELECT 2")
        _run(engine, 1, "SELECT 3")  # unscoped
    with sql_profile.operation("after"):
        _run(engine, 1)
    snap = held.snapshot()
    assert set(snap["scopes"]) == {"outer", "inner", sql_profile.UNSCOPED}
    assert (snap["scopes"]["outer"]["kind"], snap["scopes"]["outer"]["calls"]) == ("dag", 3)
    assert snap["scopes"]["inner"]["calls"] == 2
    assert snap["scopes"][sql_profile.UNSCOPED]["calls"] == 1
    fp2 = sql_profile.fingerprint("SELECT 2")
    assert snap["scopes"]["inner"]["fingerprints"][fp2]["calls"] == 2
    assert snap["normalized"][fp2] == "SELECT ?"
    assert sql_profile._COLLECTORS == []


def test_a_global_reset_does_not_empty_a_collector(engine):
    sql_profile.install(engine, "full")
    with sql_profile.collector() as held:
        with sql_profile.operation("kept"):
            _run(engine, 2, "SELECT 2")
        sql_profile.snapshot(reset=True)  # what instrument_performance does at module teardown
        with sql_profile.operation("kept"):
            _run(engine, 1, "SELECT 2")
    snap = held.snapshot()
    assert (snap["scopes"]["kept"]["scopes_seen"], snap["scopes"]["kept"]["calls"]) == (2, 3)
    assert snap["normalized"], "the collector keeps its own statement texts across a global reset"
    # The shared aggregate is untouched by the collector: it only holds what came after its reset.
    assert sql_profile.snapshot()["scopes"]["kept"]["calls"] == 1


def test_collector_keeps_one_row_per_request_with_its_request_id(engine):
    sql_profile.install(engine, "counts")
    client = _tiny_app(engine).test_client()
    with sql_profile.collector(keep_requests=True) as held:
        client.get("/api/thing", headers={"X-Request-ID": "sweep-abcdef12"})
        client.get("/page", headers={"X-Request-ID": "sweep-12345678"})
        with sql_profile.operation("not.a.request"):
            _run(engine, 1)
    rows = {row["request_id"]: row for row in held.request_rows()}
    assert set(rows) == {"sweep-abcdef12", "sweep-12345678"}
    assert (rows["sweep-abcdef12"]["scope"], rows["sweep-abcdef12"]["kind"]) == ("thing", "api")
    assert (rows["sweep-abcdef12"]["method"], rows["sweep-abcdef12"]["queries"]) == ("GET", 3)
    assert rows["sweep-12345678"]["queries"] == 1 and rows["sweep-12345678"]["kind"] == "page"
    assert rows["sweep-abcdef12"]["sql_ms"] > 0 and rows["sweep-abcdef12"]["duration_ms"] > 0
