"""be-cache tenant security enforced in core, and the sequence-token cache (cache audit 2026-11).

Every rule here is enforced by app/core/cache for every cached function, so a feature cannot forget it:
the org stamp on stored values, refusing values that carry another org's rows, ``requires=`` permissions,
``scope="permissions"``, and the entity_events sequence token (including the rollback-reuse trap).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from flask import Flask, g
from sqlalchemy import text

from app.core.backend.event_writer import EventWriter
from app.core.cache import CachePermissionError, cached, generations, metrics
from app.core.cache import readthrough as rt
from app.core.db import db_session
from app.core.db.models.user import UserRole
from app.features.dashboard.services.home_activity import home_activity
from tests.cache_support import (  # noqa: F401  (be_cache, valkey_uri are fixtures)
    assert_reads_within_declaration,
    be_cache,
    org_keys,
    valkey_uri,
)
from tests.factories import OrganisationFactory, UserFactory


@pytest.fixture
def org(db):
    o = OrganisationFactory()
    db.commit()
    return o


def _app_today() -> date:
    """The app's local day (Pacific/Auckland), whatever TZ the test process runs in."""
    return datetime.now(ZoneInfo("Pacific/Auckland")).date()


# An Admin's reading of Home; who sees less is tests/test_activity_log_visibility.py.
SEES_ALL = {"sales": True, "people": True, "production": True, "inventory": True}


def _event(db, org_id, *, event_type="inventory_item.updated", commit=True, actor_type="user", label="thing"):
    ev = EventWriter(db, org_id).emit(
        event_type=event_type,
        entity_type=event_type.split(".")[0],
        entity_id=uuid.uuid4(),
        payload={"id": str(uuid.uuid4()), "name": label},
        actor_type=actor_type,
    )
    if commit:
        db.commit()
    return ev


def _register(name, fn, **kw):
    return cached(name, **kw)(fn)


@pytest.fixture
def scratch_caches():
    names = []
    yield names
    for n in names:
        rt.REGISTRY.pop(n, None)


def _request(app, org_id, user=None, site_mode=None):
    ctx = app.test_request_context()
    ctx.push()
    g.current_org_id = org_id
    if user is not None:
        g.current_user = user
    if site_mode is not None:
        from app.core.security.staff_site_scope import StaffSiteScope

        g.staff_site_scope = StaffSiteScope(org_id=org_id, user_id=uuid.uuid4(), mode=site_mode)
    return ctx


# ------------------------------------------------------------------------------------------------
# foreign rows (the HMAC binds each value to its key and org: tests/test_be_cache_review.py)
# ------------------------------------------------------------------------------------------------
def test_a_value_holding_another_orgs_rows_is_returned_but_never_stored(db, org, be_cache, scratch_caches):  # noqa: F811
    other = uuid.uuid4()

    def leaky(session, org_id):
        return {"rows": [{"org_id": str(org_id)}, {"nested": {"org_id": other}}]}

    def clean(session, org_id):
        return {"rows": [{"org_id": str(org_id)}, {"org_id": None}]}

    def leaky_tuple(session, org_id):
        return {"rows": ({"org_id": str(org_id)}, {"org_id": other})}  # only a tuple carries the foreign row

    scratch_caches += ["test_leaky", "test_clean", "test_leaky_tuple"]
    tuple_c = _register("test_leaky_tuple", leaky_tuple, depends_on=("xero_invoices",))
    assert tuple_c(db, org.id)["rows"][1]["org_id"] == other
    assert metrics.snapshot()["test_leaky_tuple.foreign_org"] == 1
    leaky_c = _register("test_leaky", leaky, depends_on=("xero_invoices",))
    clean_c = _register("test_clean", clean, depends_on=("xero_invoices",))
    assert leaky_c(db, org.id)["rows"][1]["nested"]["org_id"] == other
    assert clean_c(db, org.id)["rows"][0]["org_id"] == str(org.id)
    snap = metrics.snapshot()
    assert snap["test_leaky.foreign_org"] == 1 and "test_leaky.miss" not in snap
    assert snap["test_clean.miss"] == 1
    assert not list(be_cache.scan_iter(match=f"bc:1:test_leaky:*:{org.id}:*"))
    assert list(be_cache.scan_iter(match=f"bc:1:test_clean:*:{org.id}:*"))


# ------------------------------------------------------------------------------------------------
# requires= and scope=
# ------------------------------------------------------------------------------------------------
def test_requires_is_checked_by_core_before_any_read_and_on_memo_hits(db, org, be_cache, scratch_caches):  # noqa: F811
    calls = []

    def figures(session, org_id):
        calls.append(1)
        return {"n": 1}

    scratch_caches.append("test_requires")
    fn = _register("test_requires", figures, depends_on=("xero_invoices",), requires=("sales.view",))
    seller = UserFactory(org_id=org.id, role=UserRole.SALES)
    maker = UserFactory(org_id=org.id, role=UserRole.PRODUCTION)  # no sales.view
    db.commit()
    app = Flask(__name__)
    ctx = _request(app, org.id, seller)
    try:
        assert fn(db, org.id) == {"n": 1} and fn.for_request(db, org.id) == {"n": 1}
    finally:
        ctx.pop()
    ctx = _request(app, org.id, maker)
    try:
        with pytest.raises(CachePermissionError):
            fn(db, org.id)
        with pytest.raises(CachePermissionError):
            fn.for_request(db, org.id)
        g._be_cache_request_memo = {("test_requires", str(org.id), "o", rt._args_hash({})): {"n": 1}}
        with pytest.raises(CachePermissionError):  # a planted memo hit is still refused
            fn.for_request(db, org.id)
    finally:
        ctx.pop()
    ctx = _request(app, org.id)  # a request with no user at all holds no permission
    try:
        with pytest.raises(CachePermissionError):
            fn(db, org.id)
    finally:
        ctx.pop()
    assert len(calls) == 1  # the refused calls never computed
    assert metrics.snapshot()["test_requires.denied"] == 4
    assert fn(db, org.id) == {"n": 1}  # outside a request (a job): no user to check


def test_permission_scope_keys_by_permission_set(db, org, be_cache, scratch_caches):  # noqa: F811
    from app.core.security.access_policy import permissions_for

    def view(session, org_id):
        return sorted(permissions_for(g.current_user)) if g else []

    scratch_caches.append("test_scope")
    fn = _register("test_scope", view, depends_on=("xero_invoices",), scope="permissions")
    a1 = UserFactory(org_id=org.id, role=UserRole.SALES)
    a2 = UserFactory(org_id=org.id, role=UserRole.SALES)
    b = UserFactory(org_id=org.id, role=UserRole.PRODUCTION)
    db.commit()
    app = Flask(__name__)
    seen = {}
    for name, user in (("a1", a1), ("a2", a2), ("b", b)):
        ctx = _request(app, org.id, user)
        try:
            seen[name] = fn(db, org.id)
        finally:
            ctx.pop()
    assert seen["a1"] == seen["a2"] != seen["b"]
    assert seen["b"] == sorted(permissions_for(b))  # b never got a SALES-computed value
    snap = metrics.snapshot()
    assert snap["test_scope.miss"] == 2 and snap["test_scope.hit"] == 1
    assert len(list(be_cache.scan_iter(match=f"bc:1:test_scope:*:{org.id}:*"))) == 2


def test_scope_and_requires_are_validated_at_decoration():
    with pytest.raises(ValueError):
        cached("bad_scope", depends_on=("xero_invoices",), scope="user")
    with pytest.raises(TypeError):
        cached("bad_requires", depends_on=("xero_invoices",), requires="sales.view")


# ------------------------------------------------------------------------------------------------
# the entity_events sequence token and home_activity
# ------------------------------------------------------------------------------------------------
def test_home_activity_cold_warm_off_equal_the_reference_and_each_event_refreshes(db, org, be_cache, monkeypatch):  # noqa: F811
    today = _app_today()
    _event(db, org.id, label="first")
    ref = home_activity.uncached(db, org.id, today=today, **SEES_ALL)
    assert (
        home_activity(db, org.id, today=today, **SEES_ALL) == ref == home_activity(db, org.id, today=today, **SEES_ALL)
    )
    assert metrics.snapshot()["home_activity.hit"] == 1
    _event(db, org.id, label="second")  # an insert: no trigger, the seq moves
    fresh = home_activity(db, org.id, today=today, **SEES_ALL)
    assert fresh == home_activity.uncached(db, org.id, today=today, **SEES_ALL) != ref
    assert fresh["operator_actions_week"] == ref["operator_actions_week"] + 1
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    assert home_activity(db, org.id, today=today, **SEES_ALL) == fresh


def test_home_activity_counts_only_operators_and_keeps_its_day_and_week(db, org, be_cache):  # noqa: F811
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Pacific/Auckland")).date()  # the app's local day, whatever TZ the run uses
    mine = _event(db, org.id)  # a user's action today
    system = _event(db, org.id, actor_type="system")  # in the log, not an operator action
    login = _event(db, org.id, event_type="user.login")  # in neither
    old = _event(db, org.id)
    db.execute(
        text("UPDATE entity_events SET created_at = now() - interval '8 days' WHERE id = :i"), {"i": str(old.id)}
    )
    db.commit()
    for got in (
        home_activity(db, org.id, today=today, **SEES_ALL),
        home_activity(db, org.id, today=today, **SEES_ALL),
    ):  # cold, warm
        assert got["operator_actions_week"] == 1
        assert got["operator_counts_by_day"] == [(today, 1)]
        day_ids = {item["id"] for item in got["audit_log"]["day"]["items"]}
        assert day_ids == {str(mine.id), str(system.id)}
        assert str(login.id) not in str(got) and str(old.id) not in str(got["audit_log"]["day"])
    tomorrow = home_activity(db, org.id, today=today + timedelta(days=1), **SEES_ALL)
    assert tomorrow["audit_log"]["day"]["items"] == []  # the day is in the key and in the window


def test_a_rolled_back_event_cannot_alias_the_next_committed_one(db, org, be_cache):  # noqa: F811
    today = _app_today()
    _event(db, org.id, label="base")
    committed = home_activity(db, org.id, today=today, **SEES_ALL)
    ghost = _event(db, org.id, label="ghost", commit=False)  # takes seq N, never commits
    mine = home_activity(db, org.id, today=today, **SEES_ALL)  # this request sees its own event, keyed privately
    assert mine["operator_actions_week"] == committed["operator_actions_week"] + 1
    ghost_seq = ghost.seq
    db.rollback()
    other = db_session.session_factory()
    try:
        real = _event(other, org.id, label="real")  # gets the same seq N
        assert real.seq == ghost_seq
        got = home_activity(other, org.id, today=today, **SEES_ALL)
        assert got == home_activity.uncached(other, org.id, today=today, **SEES_ALL)
        ids = str(got["audit_log"])
        assert str(real.id) in ids and str(ghost.id) not in ids
    finally:
        other.close()


def test_rewriting_an_events_timestamp_like_the_replay_scripts_refreshes(db, org, be_cache):  # noqa: F811
    today = _app_today()
    ev = _event(db, org.id, label="moved")
    before = home_activity(db, org.id, today=today, **SEES_ALL)
    db.execute(
        text("UPDATE entity_events SET created_at = :t WHERE id = :i"),
        {"t": datetime.now(UTC) - timedelta(days=60), "i": str(ev.id)},
    )  # a script's UPDATE: the seq does not move, the update trigger bumps the generation
    db.commit()
    after = home_activity(db, org.id, today=today, **SEES_ALL)
    assert after == home_activity.uncached(db, org.id, today=today, **SEES_ALL)
    assert after["operator_actions_week"] == before["operator_actions_week"] - 1


def test_the_sequence_token_pairs_seq_with_the_row_id(db, org):
    assert generations.current(db, org.id, ("entity_events",)).endswith("s0")
    ev = _event(db, org.id)
    token = generations.current(db, org.id, ("entity_events",))
    assert token.endswith(f"s{ev.seq}-{ev.id.hex[:16]}")


def test_home_activity_reads_only_entity_events(db, org):
    _event(db, org.id)
    _event(db, org.id, event_type="crm_xero.sync_completed")
    seen = assert_reads_within_declaration(home_activity, db, org.id, today=_app_today())
    assert seen == {"entity_events"}


def test_two_orgs_activity_never_mixes(db, be_cache):  # noqa: F811
    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    ea = _event(db, a.id)
    eb = _event(db, b.id)
    today = _app_today()
    ra, rb = home_activity(db, a.id, today=today, **SEES_ALL), home_activity(db, b.id, today=today, **SEES_ALL)
    assert str(ea.id) in str(ra) and str(eb.id) not in str(ra)
    assert str(eb.id) in str(rb) and str(ea.id) not in str(rb)
    assert home_activity(db, a.id, today=today, **SEES_ALL) == ra  # warm, still its own


# ------------------------------------------------------------------------------------------------
# sales_monthly_trend (audit item 2)
# ------------------------------------------------------------------------------------------------
def _sale(db, org_id, day, sub="100.00", status="PAID"):
    from decimal import Decimal

    from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository

    XeroInvoiceRepository(db).upsert_invoice(
        org_id=org_id,
        xero_invoice_id=uuid.uuid4().hex,
        xero_tenant_id="trend-test",
        contact_id=None,
        invoice_type="ACCREC",
        status=status,
        sub_total=Decimal(sub),
        total_tax=Decimal("0"),
        total=Decimal(sub),
        amount_due=Decimal("0"),
        currency_code="NZD",
        date=day,
    )
    db.commit()


def test_sales_trend_matches_the_reference_and_refreshes_on_a_sale(db, org, be_cache, monkeypatch):  # noqa: F811
    from app.features.crm.services.crm_service import CRMService
    from app.features.crm.services.sales_trend import sales_monthly_trend

    for months_ago, sub in ((0, "10.00"), (1, "20.00"), (14, "30.00")):
        _sale(db, org.id, _app_today().replace(day=1) - timedelta(days=31 * months_ago), sub)
    kw = {"months": 12, "current_month": _app_today().strftime("%Y-%m")}
    ref = sales_monthly_trend.uncached(db, org.id, **kw)
    assert CRMService(db).monthly_sales(org.id, months=12) == ref  # the service reads through it
    assert sales_monthly_trend(db, org.id, **kw) == ref
    assert metrics.snapshot()["sales_monthly_trend.hit"] == 1
    assert ref[0]["period_complete"] is False and all(r["period_complete"] for r in ref[1:])
    _sale(db, org.id, _app_today(), "5.00")
    fresh = sales_monthly_trend(db, org.id, **kw)
    assert fresh == sales_monthly_trend.uncached(db, org.id, **kw) != ref
    # months and current_month are part of the key
    assert len(sales_monthly_trend(db, org.id, months=1, current_month=kw["current_month"])) == 1
    nxt = sales_monthly_trend(db, org.id, months=12, current_month="9999-12")
    assert all(r["period_complete"] for r in nxt)
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    assert sales_monthly_trend(db, org.id, **kw) == fresh


def test_sales_trend_is_refused_without_sales_view_and_never_shared_across_orgs(db, be_cache):  # noqa: F811
    from app.features.crm.services.sales_trend import sales_monthly_trend

    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    _sale(db, a.id, _app_today(), "11.00")
    _sale(db, b.id, _app_today(), "22.00")
    kw = {"months": 12, "current_month": _app_today().strftime("%Y-%m")}
    maker = UserFactory(org_id=a.id, role=UserRole.PRODUCTION)
    db.commit()
    app = Flask(__name__)
    ctx = _request(app, a.id, maker)
    try:
        with pytest.raises(CachePermissionError):
            sales_monthly_trend(db, a.id, **kw)
    finally:
        ctx.pop()
    assert sales_monthly_trend(db, a.id, **kw)[0]["total"] == "11.00"
    assert sales_monthly_trend(db, b.id, **kw)[0]["total"] == "22.00"
    assert sales_monthly_trend(db, a.id, **kw)[0]["total"] == "11.00"  # warm, still its own


def test_sales_trend_reads_only_its_declared_tables(db, org):
    from app.features.crm.services.sales_trend import sales_monthly_trend

    _sale(db, org.id, _app_today())
    db.execute(
        text("INSERT INTO costing_settings (id, org_id, base_currency) VALUES (gen_random_uuid(), :o, 'NZD')"),
        {"o": str(org.id)},
    )
    db.commit()
    seen = assert_reads_within_declaration(
        sales_monthly_trend, db, org.id, months=12, current_month=_app_today().strftime("%Y-%m")
    )
    assert {"xero_invoices", "costing_settings"} <= seen


# ------------------------------------------------------------------------------------------------
# sales_overview_analytics (audit item 3)
# ------------------------------------------------------------------------------------------------
def _sales_client(db, org):
    from app.api.app_factory import create_app
    from tests.factories import DEFAULT_TEST_PASSWORD

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    user = UserFactory(org_id=org.id, email=f"ov-{uuid.uuid4().hex[:8]}@example.test", role=UserRole.SALES)
    db.commit()
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    assert client.post("/auth/login", json={"email": user.email, "password": DEFAULT_TEST_PASSWORD}).status_code == 200
    return client


def _overview(client):
    resp = client.get("/api/crm/overview")
    assert resp.status_code == 200, resp.data
    return resp.get_json()


def test_sales_overview_is_identical_cached_and_uncached_and_tracks_each_new_table(db, org, be_cache, monkeypatch):  # noqa: F811
    from decimal import Decimal

    from app.core.db.models.step import Step
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
    from tests.product_outputs import declare_output

    output_id = declare_output(db, org.id, "House Gin")
    contact = XeroContact(org_id=org.id, source="bize", name="Cust A")
    db.add(contact)
    db.flush()
    inv = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=uuid.uuid4().hex,
        xero_tenant_id="ov",
        contact_id=contact.id,
        status="PAID",
        invoice_type="ACCREC",
        date=_app_today(),
        sub_total=Decimal("120.00"),
        total_tax=Decimal("0"),
        total=Decimal("120.00"),
        amount_due=Decimal("0"),
    )
    db.add(inv)
    month_start = _app_today().replace(day=1)
    for day, amount in ((month_start - timedelta(days=1), "100.00"), (month_start - timedelta(days=40), "50.00")):
        db.add(
            XeroInvoice(
                org_id=org.id,
                xero_invoice_id=uuid.uuid4().hex,
                xero_tenant_id="ov",
                contact_id=contact.id,
                status="PAID",
                invoice_type="ACCREC",
                date=day,
                sub_total=Decimal(amount),
                total_tax=Decimal("0"),
                total=Decimal(amount),
                amount_due=Decimal("0"),
            )
        )
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org.id,
            invoice_id=inv.id,
            item_code="GIN-700",
            description="Gin 700ml",
            quantity=Decimal("2"),
            line_amount=Decimal("120.00"),
        )
    )
    db.commit()
    client = _sales_client(db, org)
    cold, warm = _overview(client), _overview(client)
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
    off = _overview(client)
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "1")
    assert cold == warm == off
    snap = metrics.snapshot()
    assert snap["sales_overview_analytics.miss"] == 1 and snap["sales_overview_analytics.hit"] == 1
    # Pinned to the seeded numbers, not just on == off (both run the same code).
    assert warm["current_month_revenue"] == 120.0 and warm["current_month_invoice_count"] == 1
    assert warm["revenue_vs_last_month_pct"] == 20.0  # 120 vs last month's 100
    trend = [(row["month"], row["total"]) for row in warm["monthly_trend"]]
    assert trend == sorted(trend) and [t for _m, t in trend][-3:] == ["50.00", "100.00", "120.00"]

    from app.features.crm.services.sales_overview import sales_overview_analytics

    maker = UserFactory(org_id=org.id, role=UserRole.PRODUCTION)
    db.commit()
    ctx = _request(Flask(__name__), org.id, maker)
    try:
        with pytest.raises(CachePermissionError):  # core enforces sales.view on the cached analytics itself
            sales_overview_analytics(db, org.id, today=_app_today())
    finally:
        ctx.pop()

    def changed(mutate):
        before = _overview(client)
        mutate()
        db.commit()
        after = _overview(client)
        monkeypatch.setenv("BIZE_CACHE_ENABLED", "0")
        reference = _overview(client)
        monkeypatch.setenv("BIZE_CACHE_ENABLED", "1")
        assert after == reference and after != before

    # each table this cache added triggers for must, on its own, change the next read
    changed(
        lambda: db.query(XeroInvoiceLineItem)
        .filter(XeroInvoiceLineItem.org_id == org.id)
        .update({"quantity": Decimal("5")})
    )
    changed(
        lambda: db.add(
            ProductMapping(
                org_id=org.id,
                xero_description_pattern="Gin 700ml",
                biz_e_product_name="House Gin",
                biz_e_source_output_id=output_id,
            )
        )
    )
    changed(
        lambda: db.query(XeroContact).filter(XeroContact.id == contact.id).update({"email_address": "a@example.test"})
    )
    before = _overview(client)
    snapshot = metrics.snapshot()
    step = db.query(Step).filter(Step.org_id == org.id).one()
    step.outputs = [{**output, "name": "Renamed Gin"} for output in step.outputs]
    db.commit()
    after = _overview(client)
    assert before["top_products"][0]["description"] == "House Gin"
    assert after["top_products"][0]["description"] == "Renamed Gin"
    assert after["top_customers_by_product"][0]["description"] == "Renamed Gin"
    assert metrics.snapshot()["sales_overview_analytics.hit"] == snapshot["sales_overview_analytics.hit"] + 1
    assert metrics.snapshot()["sales_overview_analytics.miss"] == snapshot["sales_overview_analytics.miss"]

    # The traceability settings may not change the numbers, but a write to them must still invalidate.
    misses = metrics.snapshot()["sales_overview_analytics.miss"]
    db.execute(
        text(
            "INSERT INTO crm_sales_traceability_config (id, org_id, matching_strategy, matching_key, "
            "manual_review_days, strict_mapping, created_at, updated_at, obfuscate_sales_figures) "
            "VALUES (gen_random_uuid(), :o, 'fifo', 'batch_id', 7, false, now(), now(), false)"
        ),
        {"o": str(org.id)},
    )
    db.commit()
    _overview(client)
    assert metrics.snapshot()["sales_overview_analytics.miss"] == misses + 1


def test_the_cached_sales_routes_are_never_stored_by_a_shared_cache(db, org):
    """MR !782 review L6: the audit's leak-surface table relies on every cached endpoint sending this."""
    client = _sales_client(db, org)
    for url in ("/api/crm/overview", "/api/crm/analytics/monthly-sales"):
        resp = client.get(url)
        assert resp.status_code == 200, (url, resp.data)
        assert resp.headers.get("Cache-Control") == "private, no-store", url


def test_sales_overview_is_never_shared_across_orgs(db, be_cache):  # noqa: F811
    """MR !782 review L5: the overview's own two-org test (the generic org-key tests cover the core)."""
    from app.features.crm.services.sales_overview import sales_overview_analytics

    a, b = OrganisationFactory(), OrganisationFactory()
    db.commit()
    _sale(db, a.id, _app_today(), "11.00")
    _sale(db, b.id, _app_today(), "22.00")
    today = _app_today()
    first_a = sales_overview_analytics(db, a.id, today=today)
    first_b = sales_overview_analytics(db, b.id, today=today)
    assert first_a["current_month_revenue"] == 11.0 and first_b["current_month_revenue"] == 22.0
    assert sales_overview_analytics(db, a.id, today=today) == first_a  # warm, still its own
    assert sales_overview_analytics(db, b.id, today=today) == first_b
    snap = metrics.snapshot()
    assert snap["sales_overview_analytics.miss"] == 2 and snap["sales_overview_analytics.hit"] == 2


def test_home_sales_figures_is_refused_without_sales_view(db, org, be_cache):  # noqa: F811
    """MR !782 review L5: dropping requires=("sales.view",) from home_sales_figures left every test green."""
    from app.features.crm.services.home_sales import home_sales_figures

    assert home_sales_figures.cache_spec.requires == ("sales.view",)
    _sale(db, org.id, _app_today(), "11.00")
    maker = UserFactory(org_id=org.id, role=UserRole.PRODUCTION)  # no sales.view
    seller = UserFactory(org_id=org.id, role=UserRole.SALES)
    db.commit()
    app = Flask(__name__)
    ctx = _request(app, org.id, maker)
    try:
        with pytest.raises(CachePermissionError):
            home_sales_figures(db, org.id, today=_app_today())
        with pytest.raises(CachePermissionError):  # memo hits are guarded too
            home_sales_figures.for_request(db, org.id, today=_app_today())
    finally:
        ctx.pop()
    ctx = _request(app, org.id, seller)
    try:
        assert home_sales_figures(db, org.id, today=_app_today()) == home_sales_figures.uncached(
            db, org.id, today=_app_today()
        )
    finally:
        ctx.pop()


def test_the_summary_route_shows_todays_activity_through_the_cache(db, org, be_cache, monkeypatch):  # noqa: F811
    from zoneinfo import ZoneInfo

    from app.features.dashboard.routes import dashboard_routes

    nz_today = datetime.now(ZoneInfo("Pacific/Auckland")).date()

    class Clock(date):  # the route's "today" is the app's local day, whatever TZ the run uses
        @classmethod
        def today(cls):
            return nz_today

    monkeypatch.setattr(dashboard_routes, "date", Clock)
    ev = _event(db, org.id)
    client = _sales_client(db, org)
    for _ in range(2):  # cold, then warm
        resp = client.get("/api/core/dashboard/summary")
        assert resp.status_code == 200, resp.data
        body = resp.get_json()
        assert str(ev.id) in {item["id"] for item in body["audit_log"]["day"]["items"]}
        assert body["operator_actions"]["week_to_date"] >= 1
    assert metrics.snapshot()["home_activity.hit"] >= 1
