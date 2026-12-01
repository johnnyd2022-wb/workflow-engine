"""be-cache: the shared cache layer and its one use case, Home's sales figures (wb PERF-CACHE).

Spec .agents/specs/be-cache.md, ACs 1-5, 7 and 8 (AC6 is tests/test_cache_graph.py). These run against
the real test Postgres and a real Valkey (tests/valkey_support.py: CI's service, else a throwaway
container, else a skip with the reason). Nothing here flushes Valkey: every key carries an org this test
created.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.core.cache import NestedCacheError, UntrustedTenantError, cached, codec, generations, metrics
from app.core.cache import readthrough as cached_module
from app.core.cache import store as store_module
from app.core.db import db_session
from app.core.db.models.user import User, UserRole
from app.features.crm.repositories.xero_credit_note_repo import XeroCreditNoteRepository
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.services.home_sales import home_sales_figures
from tests.cache_support import (  # noqa: F401  (be_cache, valkey_uri are fixtures)
    assert_reads_within_declaration,
    be_cache,
    org_keys,
    reset_cache_state,
    valkey_uri,
)
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory

TODAY = date(2026, 11, 18)


# ----------------------------------------------------------------------------------------------
# fixtures and helpers
# ----------------------------------------------------------------------------------------------
_reset = reset_cache_state


@pytest.fixture
def org(db):
    o = OrganisationFactory()
    db.commit()
    return o


def _invoice(
    db, org_id, *, day=TODAY, sub_total="100.00", status="AUTHORISED", amount_due="115.00", commit=True, kind="ACCREC"
):
    inv = XeroInvoiceRepository(db).upsert_invoice(
        org_id=org_id,
        xero_invoice_id=uuid.uuid4().hex,
        xero_tenant_id="tenant-test",
        contact_id=None,
        invoice_type=kind,
        status=status,
        sub_total=Decimal(sub_total),
        total_tax=(Decimal(sub_total) * Decimal("0.15")).quantize(Decimal("0.01")),
        total=(Decimal(sub_total) * Decimal("1.15")).quantize(Decimal("0.01")),
        amount_due=Decimal(amount_due),
        amount_paid=Decimal("0"),
        currency_code="NZD",
        date=day,
        due_date=day,
    )
    if commit:
        db.commit()
    return inv


def _credit_note(db, org_id, *, day=TODAY, sub_total="10.00", status="AUTHORISED", currency="NZD", commit=True):
    note = XeroCreditNoteRepository(db).upsert(
        org_id=org_id,
        xero_tenant_id="tenant-test",
        xero_credit_note_id=uuid.uuid4().hex,
        status=status,
        total=(Decimal(sub_total) * Decimal("1.15")).quantize(Decimal("0.01")),
        raw_fields={
            "sub_total": sub_total,
            "total_tax": str((Decimal(sub_total) * Decimal("0.15")).quantize(Decimal("0.01"))),
        },
        currency=currency,
        date=day,
    )
    if commit:
        db.commit()
    return note


def _figures(db, org_id, today=TODAY):
    return home_sales_figures(db, org_id, today=today)


def _reference(db, org_id, today=TODAY):
    return home_sales_figures.uncached(db, org_id, today=today)


_org_keys = org_keys


def _gen_row(db, org_id, table=None):
    """The org's counter. One row per org (bumped at commit), so ``table`` only documents intent."""
    return db.execute(text("SELECT generation FROM cache_generations WHERE org_id = :o"), {"o": str(org_id)}).scalar()


# ----------------------------------------------------------------------------------------------
# codec: exact types, never pickle
# ----------------------------------------------------------------------------------------------
def test_codec_round_trips_money_and_time_exactly():
    value = {
        "a": Decimal("1.10"),
        "b": Decimal("-0.000"),
        "c": date(2026, 1, 31),
        "d": datetime(2026, 11, 30, 9, 0, tzinfo=UTC),
        "e": uuid.UUID(int=7),
        "f": [1, 2.5, None, True, "x", (Decimal("3"), "y")],
    }
    back = codec.loads(codec.dumps(value))
    assert back == value
    assert str(back["a"]) == "1.10" and str(back["b"]) == "-0.000"  # digits and exponent, not just value
    assert type(back["a"]) is Decimal and type(back["c"]) is date and back["d"].tzinfo is not None
    assert back["f"][5] == (Decimal("3"), "y") and isinstance(back["f"][5], tuple)


@pytest.mark.parametrize("bad", [object(), {1: "x"}, float("nan"), {"\u0000d": "1"}, {1, 2}])
def test_codec_refuses_what_it_cannot_store_exactly(bad):
    with pytest.raises(codec.UncacheableError):
        codec.dumps({"v": bad})


def test_codec_never_unpickles():
    import pickle

    with pytest.raises(ValueError):
        codec.loads(pickle.dumps({"a": 1}))
    with pytest.raises(ValueError):
        codec.loads(b'{"f": 99, "v": 1}')


# ----------------------------------------------------------------------------------------------
# decorator rules
# ----------------------------------------------------------------------------------------------
def test_signature_must_be_session_org_and_keyword_only():
    with pytest.raises(TypeError):

        @cached("bad_sig_1", depends_on=("xero_invoices",))
        def bad(session, org_id, today):  # positional key arg: not canonicalisable by name
            return 1

    with pytest.raises(ValueError):
        cached("bad_sig_2", depends_on=())


def test_nested_cached_calls_are_refused(db, org):
    @cached("test_nested_inner", depends_on=("xero_invoices",))
    def inner(session, org_id):
        return 1

    @cached("test_nested_outer", depends_on=("xero_invoices",))
    def outer(session, org_id):
        return inner(session, org_id)

    try:
        with pytest.raises(NestedCacheError):
            outer(db, org.id)
    finally:
        cached_module.REGISTRY.pop("test_nested_inner")
        cached_module.REGISTRY.pop("test_nested_outer")


def test_a_request_cannot_read_another_orgs_cache(db, org):
    from flask import Flask, g

    app = Flask(__name__)
    with app.test_request_context():  # a request with no tenant at all
        with pytest.raises(UntrustedTenantError):
            _figures(db, org.id)
    with app.test_request_context():
        g.current_org_id = uuid.uuid4()
        with pytest.raises(UntrustedTenantError):
            _figures(db, org.id)
        g.current_org_id = org.id
        g.current_user = UserFactory(org_id=org.id, role=UserRole.SALES)  # core requires sales.view
        assert _figures(db, org.id) == _reference(db, org.id)


def test_for_request_keeps_the_tenant_and_nesting_guards_on_every_call(db, monkeypatch):
    from flask import Flask, g

    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    app = Flask(__name__)
    with app.test_request_context():  # no tenant
        with pytest.raises(UntrustedTenantError):
            home_sales_figures.for_request(db, a.id, today=TODAY)
    with app.test_request_context():
        g.current_org_id = a.id
        g.current_user = UserFactory(org_id=a.id, role=UserRole.SALES)  # core requires sales.view
        home_sales_figures.for_request(db, a.id, today=TODAY)  # memoised for org A
        with pytest.raises(UntrustedTenantError):  # a memo hit must not answer for org B
            home_sales_figures.for_request(db, b.id, today=TODAY)

        @cached("test_for_request_nested", depends_on=("xero_invoices",))
        def outer(session, org_id):
            return home_sales_figures.for_request(session, org_id, today=TODAY)

        try:
            with pytest.raises(NestedCacheError):
                outer(db, a.id)
        finally:
            cached_module.REGISTRY.pop("test_for_request_nested")


@pytest.mark.parametrize("mode", ["selected", "deny"])
def test_a_partial_site_scope_never_reads_or_fills_the_org_cache(db, org, be_cache, mode):  # noqa: F811
    from flask import Flask, g

    from app.core.security.staff_site_scope import StaffSiteScope

    _invoice(db, org.id, sub_total="12.00")
    seller = UserFactory(org_id=org.id, role=UserRole.SALES)  # core requires sales.view
    app = Flask(__name__)
    with app.test_request_context():
        g.current_org_id = org.id
        g.current_user = seller
        g.staff_site_scope = StaffSiteScope(org_id=org.id, user_id=uuid.uuid4(), mode="all")
        assert _figures(db, org.id) == _reference(db, org.id)  # all-sites: fills the org's value
    assert metrics.snapshot()["home_sales_figures.miss"] == 1
    with app.test_request_context():
        g.current_org_id = org.id
        g.current_user = seller
        g.staff_site_scope = StaffSiteScope(org_id=org.id, user_id=uuid.uuid4(), mode=mode)
        assert _figures(db, org.id) == _reference(db, org.id)
    snap = metrics.snapshot()
    assert snap.get("home_sales_figures.hit") is None  # the all-sites value was not served
    assert snap["home_sales_figures.bypass"] == 1 and snap["home_sales_figures.miss"] == 1  # and nothing stored


def test_disabled_cache_computes_every_time(db, org, monkeypatch):
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    _reset()
    _invoice(db, org.id)
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot().get("home_sales_figures.bypass") == 1


def test_for_request_reads_once_per_request_and_is_plain_outside_one(db, org, monkeypatch):
    from flask import Flask, g

    calls = []

    @cached("test_for_request", depends_on=("xero_invoices",))
    def counted(session, org_id, *, day):
        calls.append(day)
        return day

    try:
        assert counted.for_request(db, org.id, day=1) == 1 and counted.for_request(db, org.id, day=1) == 1
        assert len(calls) == 2  # no request: nothing to scope a memo to
        app = Flask(__name__)
        with app.test_request_context():
            g.current_org_id = org.id
            assert [counted.for_request(db, org.id, day=d) for d in (1, 1, 2, 2)] == [1, 1, 2, 2]
        assert calls == [1, 1, 1, 2]  # once per distinct argument set in the request
        with app.test_request_context():  # a new request starts empty
            g.current_org_id = org.id
            counted.for_request(db, org.id, day=1)
        assert calls == [1, 1, 1, 2, 1]
    finally:
        cached_module.REGISTRY.pop("test_for_request")


@pytest.mark.parametrize("base", ["NZD", "AUD"])
@pytest.mark.parametrize("today", [date(2026, 1, 1), date(2026, 1, 31), date(2026, 3, 15), date(2026, 12, 31)])
def test_one_pass_home_revenue_equals_the_two_original_reads(db, today, base):
    from app.features.crm.services.home_sales import _month_bounds

    org, neighbour = OrganisationFactory(), OrganisationFactory()
    db.commit()
    previous_start, month_start, next_start = _month_bounds(today)
    in_window = (today, today + timedelta(days=1), month_start, previous_start, month_start - timedelta(days=1))
    outside = (next_start, previous_start - timedelta(days=1))
    for org_id in (org.id, neighbour.id):  # the neighbour's rows must never count
        for n, day in enumerate(in_window + outside):
            for cur in ("NZD", "AUD", "USD"):
                for k, status in enumerate(("AUTHORISED", "PAID")):  # both count as revenue
                    sub = f"{n + 1}.{len(cur)}{k + 1}"
                    _invoice(db, org_id, day=day, sub_total=sub, status=status, commit=False).currency_code = cur
                    _credit_note(
                        db, org_id, day=day, sub_total=f"0.{n + 1}{k + 1}", status=status, currency=cur, commit=False
                    )
            _invoice(db, org_id, day=day, sub_total="60.00", status="DRAFT", commit=False)  # not revenue
            _invoice(db, org_id, day=day, sub_total="70.00", kind="ACCPAY", commit=False)  # a bill, not a sale
            _credit_note(db, org_id, day=day, sub_total="8.00", status="DRAFT", commit=False)
        _invoice(db, org_id, day=today, sub_total="5.00", commit=False).sub_total = None  # ex GST from total - tax
    db.execute(
        text("INSERT INTO costing_settings (id, org_id, base_currency) VALUES (gen_random_uuid(), :o, :c)"),
        {"o": str(org.id), "c": base},
    )
    db.commit()
    repo = XeroInvoiceRepository(db)
    monthly, daily = repo.home_revenue(org.id, previous_start, month_start, next_start, today)
    assert monthly == repo.monthly_revenue_between(org.id, previous_start, next_start)
    assert daily == repo.daily_sales_totals_for_period(org.id, month_start, today + timedelta(days=1))
    assert monthly and daily and all(t.currency == base for t in monthly.values())
    assert any(t.not_converted for t in monthly.values())  # foreign documents reached the rule


# ----------------------------------------------------------------------------------------------
# AC1: cold, warm, expired, bypassed all equal the reference, Decimal stays Decimal
# ----------------------------------------------------------------------------------------------
def test_cold_warm_expired_and_bypassed_reads_match_the_reference(db, org, be_cache, monkeypatch):  # noqa: F811
    _invoice(db, org.id, sub_total="1234.57")
    _invoice(db, org.id, day=TODAY - timedelta(days=30), sub_total="99.99", status="PAID", amount_due="0")
    _credit_note(db, org.id, sub_total="0.10")
    ref = _reference(db, org.id)
    assert ref["current_month_revenue"] == Decimal("1234.47")
    assert isinstance(ref["previous_month_revenue"], Decimal)

    cold = _figures(db, org.id)
    warm = _figures(db, org.id)
    assert cold == ref and warm == ref
    # Same digits and exponent as the reference (Numeric(18,4) gives 1234.4700), not merely equal.
    assert type(warm["current_month_revenue"]) is Decimal
    assert str(warm["current_month_revenue"]) == str(ref["current_month_revenue"]) == "1234.4700"
    snap = metrics.snapshot()
    assert snap["home_sales_figures.miss"] == 1 and snap["home_sales_figures.hit"] == 1

    for key in _org_keys(be_cache, org.id):  # expire every value for this org
        be_cache.pexpire(key, 1)
    time.sleep(0.02)
    assert _figures(db, org.id) == ref
    assert metrics.snapshot()["home_sales_figures.miss"] == 2

    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    assert _figures(db, org.id) == ref
    assert metrics.snapshot()["home_sales_figures.bypass"] == 1


# ----------------------------------------------------------------------------------------------
# AC2: tenants, arguments and permissions
# ----------------------------------------------------------------------------------------------
def test_two_orgs_never_share_a_value(db, be_cache):  # noqa: F811
    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    _invoice(db, a.id, sub_total="10.00")
    _invoice(db, b.id, sub_total="20.00")
    assert _figures(db, a.id)["current_month_revenue"] == Decimal("10.00")
    assert _figures(db, b.id)["current_month_revenue"] == Decimal("20.00")
    assert _figures(db, a.id)["current_month_revenue"] == Decimal("10.00")  # warm, still its own
    assert all(str(a.id) in k.decode() for k in _org_keys(be_cache, a.id))
    assert not set(_org_keys(be_cache, a.id)) & set(_org_keys(be_cache, b.id))


def test_each_date_gets_its_own_value(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, day=TODAY, sub_total="10.00")
    _invoice(db, org.id, day=TODAY + timedelta(days=20), sub_total="5.00")  # next month
    this_month = _figures(db, org.id, today=TODAY)
    next_month = _figures(db, org.id, today=TODAY + timedelta(days=20))
    assert this_month == _reference(db, org.id, TODAY)
    assert next_month == _reference(db, org.id, TODAY + timedelta(days=20))
    assert this_month != next_month
    assert len(_org_keys(be_cache, org.id)) == 2


@pytest.fixture
def summary_client(db, org):
    from app.api.app_factory import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    user = UserFactory(org_id=org.id, email=f"bc-{uuid.uuid4().hex[:8]}@example.test", role=UserRole.MEMBER)
    db.commit()
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    resp = client.post("/auth/login", json={"email": user.email, "password": DEFAULT_TEST_PASSWORD})
    assert resp.status_code == 200, resp.data
    return client, user


def _summary(client):
    resp = client.get("/api/core/dashboard/summary?window_days=30")
    assert resp.status_code == 200, resp.data
    assert resp.headers["Cache-Control"] == "private, no-store"  # never a shared/edge cache entry
    body = resp.get_json()
    body.pop("generated_at")
    return body


def test_permission_is_checked_before_the_cache_on_every_request(db, org, be_cache, summary_client):  # noqa: F811
    client, user = summary_client
    _invoice(db, org.id, day=date.today(), sub_total="321.00")
    first = _summary(client)
    assert first["sales"]["enabled"] is True and first["sales"]["current_month_revenue"] == 321.0
    # One read per summary: the daily MTD rows reuse the overview's figures within the request.
    before = metrics.snapshot()
    assert before.get("home_sales_figures.miss") == 1 and "home_sales_figures.hit" not in before

    db.query(User).filter(User.id == user.id).update({User.role: UserRole.PRODUCTION})  # no sales.view
    db.commit()
    hidden = _summary(client)
    assert hidden["sales"]["enabled"] is False and hidden["sales"]["current_month_revenue"] == 0.0
    after = metrics.snapshot()  # the warm value was never read for the user without sales.view
    assert "home_sales_figures.hit" not in after and after.get("home_sales_figures.miss") == 1


# ----------------------------------------------------------------------------------------------
# AC3: every committed write changes the result; a rollback changes nothing
# ----------------------------------------------------------------------------------------------
def test_insert_update_delete_and_bulk_update_refresh_after_commit(db, org, be_cache):  # noqa: F811
    inv = _invoice(db, org.id, sub_total="100.00")
    assert _figures(db, org.id) == _reference(db, org.id)

    _invoice(db, org.id, sub_total="1.00")  # insert
    assert (
        _figures(db, org.id)["current_month_revenue"]
        == Decimal("101.00")
        == _reference(db, org.id)["current_month_revenue"]
    )

    inv.sub_total = Decimal("50.00")  # ORM update
    db.commit()
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("51.00")

    db.execute(text("UPDATE xero_invoices SET status = 'DRAFT' WHERE id = :i"), {"i": str(inv.id)})  # raw SQL
    db.commit()
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("1.00")

    # Delete rows that still count, so the value must change and only the DELETE trigger can say so.
    before = _gen_row(db, org.id, "xero_invoices")
    db.execute(
        text("DELETE FROM xero_invoices WHERE org_id = :o AND status = 'AUTHORISED'"), {"o": str(org.id)}
    )  # raw SQL delete
    db.commit()
    assert _gen_row(db, org.id, "xero_invoices") > before
    got = _figures(db, org.id)
    assert got == _reference(db, org.id) and got["current_month_revenue"] is None

    _invoice(db, org.id, sub_total="9.00")
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("9.00")
    XeroInvoiceRepository(db).mark_missing_as_deleted(org.id, "tenant-test", set())  # bulk query.update()
    db.commit()
    got = _figures(db, org.id)
    assert got == _reference(db, org.id) and got["current_month_revenue"] is None


def test_a_row_moving_between_orgs_refreshes_both(db, be_cache):  # noqa: F811
    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    inv = _invoice(db, a.id, sub_total="7.00")
    assert _figures(db, a.id)["current_month_revenue"] == Decimal("7.00")
    assert _figures(db, b.id)["current_month_revenue"] is None
    db.execute(text("UPDATE xero_invoices SET org_id = :b WHERE id = :i"), {"b": str(b.id), "i": str(inv.id)})
    db.commit()
    assert _figures(db, a.id)["current_month_revenue"] is None
    assert _figures(db, b.id)["current_month_revenue"] == Decimal("7.00")


def test_credit_notes_and_base_currency_invalidate_too(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="100.00")
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("100.00")
    _credit_note(db, org.id, sub_total="30.00")
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("70.00")
    db.execute(
        text("INSERT INTO costing_settings (id, org_id, base_currency) VALUES (gen_random_uuid(), :o, 'AUD')"),
        {"o": str(org.id)},
    )
    db.commit()
    got = _figures(db, org.id)
    # NZD documents are not converted into an AUD base: revenue drops to zero.
    assert got == _reference(db, org.id) and got["current_month_revenue"] == Decimal("0")


def test_a_rolled_back_write_publishes_nothing(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="100.00")
    committed = _figures(db, org.id)
    before = _gen_row(db, org.id, "xero_invoices")

    _invoice(db, org.id, sub_total="900.00", commit=False)
    # The writing request sees its own write (and keys it privately by its uncommitted generation)...
    assert _figures(db, org.id)["current_month_revenue"] == Decimal("1000.00")
    other = db_session.session_factory()
    try:
        # ...while anyone else keeps reading the committed value.
        assert _figures(other, org.id) == committed
    finally:
        other.close()
    db.rollback()
    assert _gen_row(db, org.id, "xero_invoices") == before
    assert _figures(db, org.id) == committed == _reference(db, org.id)


def test_with_autoflush_off_a_pending_write_is_still_kept_private(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="100.00")
    committed = _figures(db, org.id)
    with db.no_autoflush:
        _invoice(db, org.id, sub_total="900.00", commit=False)  # pending, not flushed
        mine = _figures(db, org.id)  # the token read flushes, so this request keys its own write privately
        assert mine["current_month_revenue"] == Decimal("1000.00") == _reference(db, org.id)["current_month_revenue"]
        other = db_session.session_factory()
        try:
            assert _figures(other, org.id) == committed
        finally:
            other.close()
    db.rollback()
    assert _figures(db, org.id) == committed == _reference(db, org.id)


def test_every_dependency_table_carries_working_generation_triggers(db):
    # tgtype bits: ROW 1, INSERT 4, DELETE 8, UPDATE 16, TRUNCATE 32. Checks the wiring, not just a name:
    # enabled, deferred to commit, the right function and the right events (review of MR !779).
    rows = db.execute(
        text(
            "SELECT c.relname AS tbl, t.tgname AS name, t.tgenabled AS enabled, t.tgdeferrable AS deferrable, "
            "t.tginitdeferred AS initdeferred, t.tgtype AS type, p.proname AS fn "
            "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid "
            "WHERE t.tgname LIKE 'cache_gen%' AND NOT t.tgisinternal"
        )
    ).fetchall()
    have = {(r.tbl, r.name): r for r in rows}
    for spec in cached_module.REGISTRY.values():
        if spec.module.startswith("tests."):
            continue
        for table in spec.depends_on:
            sequenced = table in generations.SEQUENCE_TOKEN_TABLES
            row = have.get((table, "cache_gen"))
            assert row is not None, f"{table} lacks cache_gen: add it in a migration (docs/be-cache.md)"
            assert row.enabled == "O" and row.deferrable and row.initdeferred, table
            assert row.fn == "cache_generation_bump_row" and row.type & 1, table  # row-level
            assert row.type & 8 and row.type & 16, f"{table}: delete and update"
            # A sequence-token table's inserts move its seq instead: no insert trigger on a hot table.
            assert bool(row.type & 4) is not sequenced, f"{table}: insert trigger iff not sequence-token"
            trunc = have.get((table, "cache_gen_trunc"))
            assert trunc is not None and trunc.enabled == "O" and trunc.fn == "cache_generation_bump_all", table
            assert trunc.type & 32 and not trunc.type & 1, table  # statement-level TRUNCATE


def test_truncate_bumps_the_global_generation(db):
    name = f"cache_trunc_probe_{uuid.uuid4().hex[:8]}"
    db.execute(text(f"CREATE TABLE {name} (org_id uuid)"))
    db.execute(
        text(
            f"CREATE TRIGGER cache_gen_trunc AFTER TRUNCATE ON {name} FOR EACH STATEMENT "
            "EXECUTE FUNCTION cache_generation_bump_all()"
        )
    )
    try:
        db.execute(text(f"TRUNCATE {name}"))
        first = _gen_row(db, generations.NIL_ORG, name)
        db.execute(text(f"TRUNCATE {name}"))
        assert first is not None and _gen_row(db, generations.NIL_ORG, name) > first
    finally:
        db.rollback()  # the probe table, its trigger and its generation row all go


def test_a_nil_org_bump_like_truncate_makes_a_warm_read_miss(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="20.00")
    assert _figures(db, org.id) == _reference(db, org.id)
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot()["home_sales_figures.hit"] == 1
    # What a TRUNCATE's trigger does (the shared test table can't be truncated): bump the nil-org row.
    # Committed, so it is the public view (it only makes every org's next read miss once).
    db.execute(
        text(
            "INSERT INTO cache_generations (org_id, generation) VALUES (:nil, nextval('cache_generation_seq')) "
            "ON CONFLICT (org_id) DO UPDATE SET generation = nextval('cache_generation_seq')"
        ),
        {"nil": str(generations.NIL_ORG)},
    )
    db.commit()
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot()["home_sales_figures.miss"] == 2  # a new key: every org's values moved on


# ----------------------------------------------------------------------------------------------
# AC4: an old reader cannot restore a stale value into the current generation
# ----------------------------------------------------------------------------------------------
def test_a_slow_reader_from_before_a_write_cannot_serve_its_value_after_it(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="10.00")
    read_done, write_done = threading.Event(), threading.Event()

    @cached("test_race_sum", depends_on=("xero_invoices",))
    def slow_sum(session, org_id):
        total = session.execute(
            text("SELECT COALESCE(SUM(sub_total), 0) FROM xero_invoices WHERE org_id = :o"), {"o": str(org_id)}
        ).scalar()
        read_done.set()
        write_done.wait(5)  # the write commits while this (now stale) value is still in hand
        return total

    result = {}

    def old_reader():
        s = db_session.session_factory()
        try:
            result["old"] = slow_sum(s, org.id)
        finally:
            s.close()

    try:
        t = threading.Thread(target=old_reader)
        t.start()
        assert read_done.wait(5)
        _invoice(db, org.id, sub_total="5.00")  # commits generation g+1
        write_done.set()
        t.join(5)
        assert result["old"] == Decimal("10.00")  # it stored a stale value under the old generation...
        write_done.set()
        read_done.clear()
        fresh = slow_sum(db, org.id)
        assert fresh == Decimal("15.00")  # ...which no reader after the commit is ever given
        assert len(list(be_cache.scan_iter(match=f"bc:1:test_race_sum:*:{org.id}:*"))) == 2
    finally:
        cached_module.REGISTRY.pop("test_race_sum")


def test_a_cold_burst_computes_once(db, org, be_cache):  # noqa: F811
    calls = []

    @cached("test_burst", depends_on=("xero_invoices",))
    def slow(session, org_id):
        calls.append(1)
        time.sleep(0.08)
        return Decimal("1.5")

    out = []

    def reader():
        s = db_session.session_factory()
        try:
            out.append(slow(s, org.id))
        finally:
            s.close()

    try:
        threads = [threading.Thread(target=reader) for _ in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(5)
        assert out == [Decimal("1.5")] * 6
        assert len(calls) == 1
        snap = metrics.snapshot()
        assert snap.get("test_burst.lock_wait", 0) + snap.get("test_burst.hit", 0) == 5
        assert snap.get("test_burst.lock_wait", 0) >= 1
    finally:
        cached_module.REGISTRY.pop("test_burst")


def test_unlock_only_frees_a_lock_the_caller_still_owns(be_cache):  # noqa: F811
    store = store_module.get_store(cached_module._settings())
    key = f"bc:test:lock:{uuid.uuid4().hex}"
    assert store.acquire(key, "owner-a", 5000)
    assert not store.acquire(key, "owner-b", 5000)
    store.release(key, "owner-b")  # a filler whose lock expired and was re-taken must not free it
    assert be_cache.get(key) == b"owner-a"
    store.release(key, "owner-a")
    assert be_cache.get(key) is None


# ----------------------------------------------------------------------------------------------
# AC5: outage, restart (empty), eviction, corruption
# ----------------------------------------------------------------------------------------------
def test_a_dead_cache_falls_back_quickly_and_opens_the_circuit(db, org, monkeypatch):
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "1")
    from app.utils.config_loader import config

    unavailable = (
        "unix:///run/nonexistent-be-cache/valkey.sock?password=x"
        if config.backend_transport.mode == "unix"
        else "redis://:x@127.0.0.1:1/0"
    )
    monkeypatch.setenv("BIZE_CACHE_URL", unavailable)
    _reset()
    _invoice(db, org.id, sub_total="12.34")
    ref = _reference(db, org.id)
    started = time.perf_counter()
    for _ in range(20):
        assert _figures(db, org.id) == ref
    elapsed = time.perf_counter() - started
    snap = metrics.snapshot()
    assert snap.get("home_sales_figures.fallback") == 1  # one failed attempt...
    assert snap.get("home_sales_figures.bypass") == 19  # ...then the circuit skips the network
    assert elapsed < 2.0
    store = store_module.get_store(cached_module._settings())
    assert not store.available()
    store._open_until = 0  # the interval passes: the next read tries again
    assert _figures(db, org.id) == ref and metrics.snapshot()["home_sales_figures.fallback"] == 2
    _reset()


def test_empty_evicted_or_corrupt_cache_recomputes_the_right_value(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="40.00")
    ref = _reference(db, org.id)
    assert _figures(db, org.id) == ref
    keys = _org_keys(be_cache, org.id)
    assert len(keys) == 1
    be_cache.delete(*keys)  # a restart (no persistence) or an LRU eviction looks exactly like this
    assert _figures(db, org.id) == ref
    be_cache.set(_org_keys(be_cache, org.id)[0], b"not-json")
    assert _figures(db, org.id) == ref
    snap = metrics.snapshot()
    assert snap["home_sales_figures.miss"] == 3 and snap.get("home_sales_figures.decode_error") == 1


def test_a_failing_token_query_leaves_the_session_usable(db, org, be_cache, monkeypatch):  # noqa: F811
    monkeypatch.setattr(generations, "_QUERY", text("SELECT generation FROM no_such_table_be_cache"))
    _invoice(db, org.id, sub_total="3.00")
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot().get("home_sales_figures.generation_error") == 1
    assert _org_keys(be_cache, org.id) == []
    # The savepoint rolled back only the failed statement: the request's transaction still works.
    assert db.execute(text("SELECT 1")).scalar() == 1
    _invoice(db, org.id, sub_total="4.00")  # writes and commits
    assert _reference(db, org.id)["current_month_revenue"] == Decimal("7.00")


def test_missing_generation_schema_means_uncached_not_an_error(db, org, be_cache, monkeypatch):  # noqa: F811
    # What a database without the migration looks like to the token query.
    monkeypatch.setattr(generations, "_QUERY", text("SELECT 1 AS xid FROM cache_meta_not_migrated"))
    _invoice(db, org.id, sub_total="3.00")
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot().get("home_sales_figures.generation_error") == 1
    assert _org_keys(be_cache, org.id) == []
    assert db.execute(text("SELECT 1")).scalar() == 1  # and the session is still usable


# ----------------------------------------------------------------------------------------------
# key composition, storage bounds
# ----------------------------------------------------------------------------------------------
def test_version_and_fingerprint_are_in_the_key(db, org, be_cache, monkeypatch):  # noqa: F811
    spec = home_sales_figures.cache_spec
    base = cached_module.build_key(spec, org.id, 5, {"today": TODAY})
    bumped = cached_module.build_key(
        cached_module.CacheSpec(spec.name, spec.depends_on, spec.version + 1, None, spec.module, spec.qualname),
        org.id,
        5,
        {"today": TODAY},
    )
    assert base != bumped
    _invoice(db, org.id, sub_total="5.00")
    _figures(db, org.id)
    _figures(db, org.id)
    assert metrics.snapshot()["home_sales_figures.hit"] == 1
    # A deploy with changed code carries a new fingerprint (graph_lock.json): the old values are never read.
    monkeypatch.setattr(cached_module, "_fingerprints", {spec.name: {"fingerprint": "f" * 64}})
    assert cached_module.build_key(spec, org.id, 5, {"today": TODAY}) != base
    assert _figures(db, org.id) == _reference(db, org.id)
    assert metrics.snapshot()["home_sales_figures.miss"] == 2


def test_an_app_cache_with_no_lock_entry_is_never_stored(db, org, be_cache, monkeypatch):  # noqa: F811
    """MR !782 review L3: ``cached(...)`` applied without decorator syntax registers at runtime, but the
    analyser never sees it, so it has no fingerprint. Its key would carry a constant ``nofp`` that code
    changes never bust, so core computes it instead of reading or filling the store."""
    spec = home_sales_figures.cache_spec
    monkeypatch.setattr(cached_module, "_fingerprints", {})  # the lock has no entry for it
    _invoice(db, org.id, sub_total="5.00")
    assert _figures(db, org.id) == _reference(db, org.id)
    assert _figures(db, org.id) == _reference(db, org.id)
    assert _org_keys(be_cache, org.id) == []
    snap = metrics.snapshot()
    assert snap[f"{spec.name}.unaudited"] == 2
    assert f"{spec.name}.hit" not in snap and f"{spec.name}.miss" not in snap


def test_uncacheable_and_oversized_values_are_returned_but_not_stored(db, org, be_cache, monkeypatch):  # noqa: F811
    marker = object()

    @cached("test_uncacheable", depends_on=("xero_invoices",))
    def odd(session, org_id):
        return {"x": marker}

    @cached("test_oversized", depends_on=("xero_invoices",))
    def big(session, org_id):
        return "x" * (300 * 1024)

    try:
        assert odd(db, org.id)["x"] is marker
        assert big(db, org.id) == "x" * (300 * 1024)
        snap = metrics.snapshot()
        assert snap["test_uncacheable.uncacheable"] == 1 and snap["test_oversized.uncacheable"] == 1
        assert not list(be_cache.scan_iter(match=f"bc:1:test_uncacheable:*:{org.id}:*"))
        assert not list(be_cache.scan_iter(match=f"bc:1:test_oversized:*:{org.id}:*"))
    finally:
        cached_module.REGISTRY.pop("test_uncacheable")
        cached_module.REGISTRY.pop("test_oversized")


def test_stored_values_carry_the_ttl_backstop(db, org, be_cache):  # noqa: F811
    _invoice(db, org.id, sub_total="1.00")
    _figures(db, org.id)
    (key,) = _org_keys(be_cache, org.id)
    ttl = be_cache.ttl(key)
    assert 0 < ttl <= cached_module._settings().ttl_seconds


# ----------------------------------------------------------------------------------------------
# AC7: what the computation actually reads stays inside its declaration
# ----------------------------------------------------------------------------------------------
def test_observed_tables_are_within_the_declared_dependencies(db, org):
    _invoice(db, org.id, sub_total="10.00")
    _invoice(db, org.id, day=TODAY - timedelta(days=31), sub_total="10.00")
    _credit_note(db, org.id)
    db.execute(
        text("INSERT INTO costing_settings (id, org_id, base_currency) VALUES (gen_random_uuid(), :o, 'NZD')"),
        {"o": str(org.id)},
    )
    db.commit()
    seen = assert_reads_within_declaration(home_sales_figures, db, org.id, today=TODAY)
    declared = set(home_sales_figures.cache_spec.depends_on)
    assert seen == declared  # with data in all three, every declared table is actually read


# ----------------------------------------------------------------------------------------------
# AC8: the endpoint answers the same with the cache on and off
# ----------------------------------------------------------------------------------------------
def test_dashboard_summary_is_identical_cached_and_uncached(db, org, be_cache, summary_client, monkeypatch):  # noqa: F811
    client, _user = summary_client
    _invoice(db, org.id, day=date.today(), sub_total="250.00")
    _invoice(
        db,
        org.id,
        day=date.today().replace(day=1) - timedelta(days=1),
        sub_total="200.00",
        status="PAID",
        amount_due="0",
    )
    _credit_note(db, org.id, day=date.today(), sub_total="0.01")
    cold = _summary(client)
    warm = _summary(client)
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    off = _summary(client)
    assert cold == warm == off
    assert off["sales"]["current_month_revenue"] == 249.99
    snap = metrics.snapshot()
    assert snap["home_sales_figures.miss"] == 1 and snap["home_sales_figures.hit"] == 1  # one read per summary
    assert snap["home_sales_figures.bypass"] == 1  # off: computed once per summary, not once per caller
