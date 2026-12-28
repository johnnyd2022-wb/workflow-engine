"""Run two requests at once, stopping the first straight after its first batch lock until the second waits for it."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, text

_WAITING = text("SELECT EXISTS (SELECT FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))")


def at_once(db, first, second) -> tuple:
    """What each returned. Fails if the second finishes without waiting for the first's batch, or does neither."""
    engine = db.get_bind().engine
    locked, go_on, paused = threading.Event(), threading.Event(), {}

    def pause(conn, _cursor, statement, _parameters, _context, _many):
        if threading.get_ident() != paused.get("thread") or locked.is_set():
            return
        # Not the look tests/lock_order.py takes first: it holds a Python lock then, which the second would wait for.
        if "FROM inventory_items" in statement and "FOR UPDATE" in statement and "SKIP LOCKED" not in statement:
            paused["pid"] = conn.connection.dbapi_connection.info.backend_pid
            locked.set()
            assert go_on.wait(20)

    def run_first():
        paused["thread"] = threading.get_ident()
        return first()

    event.listen(engine, "after_cursor_execute", pause)
    try:
        # Autocommit: inside one transaction PostgreSQL keeps showing the connections it had at the first look.
        watching = engine.execution_options(isolation_level="AUTOCOMMIT")
        with ThreadPoolExecutor(max_workers=2) as pool, watching.connect() as watch:
            try:
                one = pool.submit(run_first)
                while not locked.wait(0.05):
                    assert not one.done(), f"never locked a batch: {one.result()}"
                two = pool.submit(second)
                for _ in range(1000):
                    if watch.scalar(_WAITING, {"pid": paused["pid"]}):
                        break
                    assert not two.done(), f"it never waited for the first: {two.result()}"
                    threading.Event().wait(0.02)
                else:
                    pytest.fail("the second request neither waited nor finished")
            finally:
                go_on.set()
            return one.result(timeout=20), two.result(timeout=20)
    finally:
        event.remove(engine, "after_cursor_execute", pause)
