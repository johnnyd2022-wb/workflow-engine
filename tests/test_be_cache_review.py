"""Regression tests for the independent review of MR !779 (Codex, 2026-11-30, /tmp/review-mr779.md).

Each test reproduces one finding and must fail on the reviewed head (4f0b89c4):

- B1 the generation triggers deadlocked two writers of different rows in one org, with caching off;
- B2 a write that commits after a later-numbered write left the token unchanged (stale hit), and a
  transaction holding uncommitted writes could publish its private view under the public key;
- M3 after a downgrade and re-upgrade the token restarted at the same value, reviving old keys;
- M2 of MR !782: a partial downgrade of cache_generations_002 or _003 and re-upgrade kept the token, so a
  value cached before it was served although its table changed while the triggers were gone;
- M5 a malformed cached payload (bad tagged Decimal, wrong shape) escaped as an error or was served;
- the first table check ran outside the savepoint and poisoned the caller's transaction;
- the org was proven to be in the key only because the two orgs happened to have different tokens.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.cache import cached, generations, metrics
from app.core.cache import readthrough as cached_module
from app.core.db import db_session
from app.features.crm.services.home_sales import home_sales_figures
from tests.cache_support import be_cache, org_keys, valkey_uri  # noqa: F401  (fixtures)
from tests.factories import OrganisationFactory
from tests.test_be_cache import TODAY, _credit_note, _figures, _invoice, _reference

DEPS = home_sales_figures.cache_spec.depends_on


@pytest.fixture
def org(db):
    o = OrganisationFactory()
    db.commit()
    return o


@pytest.fixture
def lock_timeout(db):
    """A lock wait that could only end with the other thread fails in seconds instead of hanging the run."""
    db.execute(text("SET lock_timeout = '3s'"))
    db.commit()
    yield "3s"
    db.rollback()
    db.execute(text("RESET lock_timeout"))
    db.commit()


def test_b1_two_writers_of_different_rows_in_one_org_do_not_deadlock(db, org, monkeypatch, lock_timeout):
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    a = _invoice(db, org.id, sub_total="100.00").id
    b = _invoice(db, org.id, sub_total="50.00").id
    stmt = text("UPDATE xero_invoices SET sub_total = sub_total + 1 WHERE id = :i")
    db.execute(stmt, {"i": a})  # A holds invoice a
    outcome: queue.Queue = queue.Queue()

    def writer_b():
        with db_session.session_factory() as s:
            try:
                s.execute(text("SET LOCAL lock_timeout = '3s'"))
                s.execute(stmt, {"i": b})  # B takes invoice b; before the fix it then waited on A's org row
                time.sleep(0.3)
                s.commit()
                outcome.put("commit")
            except OperationalError as exc:
                outcome.put(exc.orig.pgcode)

    t = threading.Thread(target=writer_b)
    t.start()
    time.sleep(0.1)
    try:
        db.execute(stmt, {"i": b})  # A now needs b: waits for B's commit, never a cycle
        db.commit()
        a_outcome = "commit"
    except OperationalError as exc:
        a_outcome = exc.orig.pgcode
        db.rollback()
    t.join(10)
    assert (a_outcome, outcome.get(timeout=5)) == ("commit", "commit")


def test_b2_a_write_committing_after_a_later_numbered_one_still_invalidates(db, org, be_cache, lock_timeout):  # noqa: F811
    _invoice(db, org.id, sub_total="100.00")
    with db_session.session_factory() as writer_a:
        _invoice(writer_a, org.id, sub_total="50.00", commit=False)
        writer_a.flush()  # A has written and holds its transaction open
        _credit_note(db, org.id, sub_total="20.00")  # B commits first
        assert _figures(db, org.id)["current_month_revenue"] == Decimal("80.0000")  # fills from committed data
        writer_a.commit()  # A commits last
    assert _figures(db, org.id) == _reference(db, org.id)  # 130, not the cached 80


def test_b2_a_transaction_with_private_writes_never_publishes(db, org, be_cache, lock_timeout):  # noqa: F811
    _invoice(db, org.id, sub_total="100.00")
    with db_session.session_factory() as writer_a:
        with writer_a.begin_nested() as savepoint:
            _invoice(writer_a, org.id, sub_total="50.00", commit=False)
            writer_a.flush()
            _credit_note(db, org.id, sub_total="20.00")
            assert _figures(writer_a, org.id)["current_month_revenue"] == Decimal("130.0000")  # its own view
            savepoint.rollback()
        writer_a.rollback()
    assert _figures(db, org.id) == _reference(db, org.id)  # 80: A's private 130 was never stored
    assert metrics.snapshot()["home_sales_figures.private_writes"] == 1


def test_m3_a_new_schema_incarnation_never_reuses_old_keys(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="100.00")
    before = generations.current(db, org.id, DEPS)
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("100.0000")  # warm under `before`
    # What downgrade + upgrade does: the counters start again from nothing, under a new incarnation. The
    # invoice changes while the triggers are gone (no bump), so only the incarnation can tell the keys apart.
    db.execute(text("ALTER TABLE xero_invoices DISABLE TRIGGER cache_gen"))
    db.execute(text("UPDATE xero_invoices SET sub_total = 200 WHERE org_id = :o"), {"o": str(org.id)})
    db.execute(text("DELETE FROM cache_generations WHERE org_id = :o"), {"o": str(org.id)})
    db.execute(text("UPDATE cache_meta SET incarnation = gen_random_uuid()"))
    db.execute(text("ALTER TABLE xero_invoices ENABLE TRIGGER cache_gen"))
    db.commit()
    after = generations.current(db, org.id, DEPS)
    assert after.split(".")[0] != before.split(".")[0]  # a new incarnation, so a new key
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("200.0000")


# (migration, table, seed SQL, change SQL, read SQL): each table loses its trigger in that migration's downgrade.
_PARTIAL_DOWNGRADES = [
    (
        "cache_generations_003",
        "product_mappings",
        "INSERT INTO product_mappings (org_id, biz_e_product_name, xero_description_pattern) "
        "VALUES (:o, 'before', 'review-m2')",
        "UPDATE product_mappings SET biz_e_product_name = 'after' WHERE org_id = :o",
        "SELECT biz_e_product_name FROM product_mappings WHERE org_id = :o",
    ),
    (
        "cache_generations_002",
        "entity_events",
        "INSERT INTO entity_events (org_id, event_type, entity_type, entity_id, payload, seq) "
        "VALUES (:o, 'review.m2', 'review', gen_random_uuid(), '{\"v\": \"before\"}', 1)",
        'UPDATE entity_events SET payload = \'{"v": "after"}\' WHERE org_id = :o',
        "SELECT payload->>'v' FROM entity_events WHERE org_id = :o",
    ),
]


@pytest.mark.parametrize(
    "revision,table,seed,change,read", _PARTIAL_DOWNGRADES, ids=[r[0] for r in _PARTIAL_DOWNGRADES]
)
def test_mr782_m2_a_partial_downgrade_and_upgrade_serves_no_stale_value(
    db,
    org,
    be_cache,  # noqa: F811
    revision,
    table,
    seed,
    change,
    read,
):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module(f"app.core.db.migrations.versions.{revision}")

    def run(step):
        with db.get_bind().connect() as connection:
            with connection.begin(), Operations.context(MigrationContext.configure(connection)):
                step()

    name = f"review_m2_{table}"

    @cached(name, depends_on=(table,))
    def value(session, org_id):
        return session.execute(text(read), {"o": str(org_id)}).scalar()

    o = {"o": str(org.id)}
    try:
        db.execute(text(seed), o)
        db.commit()
        assert value(db, org.id) == "before"  # warm
        db.commit()
        run(migration.downgrade)  # the triggers on `table` are gone...
        try:
            db.execute(text(change), o)  # ...so this write bumps nothing
            db.commit()
        finally:
            run(migration.upgrade)
        assert value.uncached(db, org.id) == "after"
        assert value(db, org.id) == "after"  # not the value cached before the downgrade
    finally:
        cached_module.REGISTRY.pop(name, None)
        db.rollback()
        db.execute(text(f"DELETE FROM {table} WHERE org_id = :o"), o)
        db.commit()


@pytest.mark.parametrize(
    "raw",
    [b'{"f":1,"v":{"\\u0000d":"invalid"}}', b'{"f":1,"v":{}}', b"[1,2]", b"\xff\xfe"],
)
def test_m5_a_malformed_or_unsigned_payload_is_a_miss(db, org, be_cache, raw):  # noqa: F811
    _invoice(db, org.id)
    _figures(db, org.id)
    (key,) = org_keys(be_cache, org.id)
    be_cache.set(key, raw)
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot().get("home_sales_figures.decode_error") == 1


def test_a_failing_first_token_query_cannot_poison_the_session(db, org, monkeypatch):
    # The reviewer's probe: make the very first lookup raise inside Postgres.
    monkeypatch.setattr(generations, "_QUERY", text("SELECT to_regclass('a.b.c.d') AS xid"))
    with pytest.raises(generations.GenerationUnavailableError):
        generations.current(db, org.id, DEPS)
    assert db.execute(text("SELECT 1")).scalar() == 1  # the savepoint kept the transaction usable


def test_equal_tokens_still_keep_orgs_apart(db, be_cache, monkeypatch):  # noqa: F811
    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    monkeypatch.setattr(generations, "current", lambda *args, **kw: "same-token")

    @cached("review_same_token", depends_on=("xero_invoices",))
    def org_marker(session, org_id):
        return str(org_id)

    try:
        assert org_marker(db, a.id) == str(a.id)
        assert org_marker(db, b.id) == str(b.id)  # the org, not the token, keeps them apart
        assert org_marker(db, a.id) == str(a.id)
    finally:
        cached_module.REGISTRY.pop("review_same_token")


def test_copy_and_a_real_truncate_invalidate(db, org, be_cache):  # noqa: F811
    import io

    _invoice(db, org.id, sub_total="100.00")
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("100.0000")
    with db.connection().connection.cursor() as cursor:
        cursor.copy_expert(
            "COPY xero_invoices (id,org_id,xero_invoice_id,xero_tenant_id,invoice_type,status,date,sub_total,"
            "created_at,updated_at) FROM STDIN CSV",
            io.StringIO(f"{uuid.uuid4()},{org.id},{uuid.uuid4().hex},review,ACCREC,AUTHORISED,{TODAY},25,now,now\n"),
        )
    db.commit()
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("125.0000")


def test_m5_a_tampered_or_transplanted_signed_value_is_a_miss(db, be_cache):  # noqa: F811
    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    _invoice(db, a.id, sub_total="10.00")
    _invoice(db, b.id, sub_total="99.00")
    _figures(db, a.id)
    _figures(db, b.id)
    (key_a,) = org_keys(be_cache, a.id)
    (key_b,) = org_keys(be_cache, b.id)
    raw_a = be_cache.get(key_a)
    be_cache.set(key_a, raw_a.replace(b'"10.00', b'"77.00'))  # altered content, framing intact
    assert _figures(db, a.id) == _reference(db, a.id)
    be_cache.set(key_a, be_cache.get(key_b))  # org B's genuine value under org A's key
    assert _figures(db, a.id)["current_month_revenue"] == Decimal("10.0000")
    assert metrics.snapshot()["home_sales_figures.decode_error"] == 2


def test_purging_an_org_leaves_no_counter_behind(db):
    from tests.org_purge import purge_orgs

    doomed = OrganisationFactory()
    db.commit()
    doomed_id = doomed.id
    _invoice(db, doomed_id, sub_total="5.00")  # a covered row, so the purge's delete fires the trigger
    assert (
        db.execute(text("SELECT count(*) FROM cache_generations WHERE org_id = :o"), {"o": str(doomed_id)}).scalar()
        == 1
    )
    assert purge_orgs(db, [doomed_id]) == 1
    db.commit()
    assert (
        db.execute(text("SELECT count(*) FROM cache_generations WHERE org_id = :o"), {"o": str(doomed_id)}).scalar()
        == 0
    )  # the deferred trigger ran at commit and did not re-create it
