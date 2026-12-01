"""The standalone Xero sync worker (spec .agents/specs/xero_sync.md, AC2-AC11).

Xero is never called: every test replaces ``XeroAPIClient``'s fetch methods (the HTTP boundary the existing
sync tests stub) or the SDK call, and an autouse guard makes any attempt to build a real Xero client fail the
test. Tokens are fakes. The worker only ever drains the test's own orgs (``org_ids=``), so a row another test
left behind can never be run here.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from app.core.db.models.user import UserRole
from app.core.utils.time import utc_now
from app.features.crm.services import xero_api_client as client_module
from app.features.crm.services.crm_service import CRMService
from app.features.xero_sync.models.heartbeat import XeroSyncHeartbeat
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from app.features.xero_sync.services import queue, runner, topics
from app.features.xero_sync.services.settings import XeroSyncSettings
from app.features.xero_sync.services.worker import XeroSyncWorker, jitter_seconds
from tests import test_crm as crm_fixtures
from tests.costing_helpers import purge
from tests.factories import OrganisationFactory, UserFactory
from tests.test_crm_contact_sync import _connect

db = crm_fixtures.db
user = crm_fixtures.user
app_client = crm_fixtures.app_client


@pytest.fixture
def org(db):
    """An org purged with everything it owns (synced credit notes have no cascade from organisations)."""
    created = OrganisationFactory()
    db.commit()
    org_id = created.id
    yield created
    purge(db, SimpleNamespace(id=org_id))


ON = XeroSyncSettings(enabled=True)


@pytest.fixture(autouse=True)
def no_real_xero(monkeypatch):
    """Belt and braces: building a real SDK client (which reads a token and talks to Xero) fails the test."""

    def refuse(self):
        raise AssertionError("a test tried to reach the real Xero API")

    monkeypatch.setattr(client_module.XeroAPIClient, "_get_api_client", refuse)


@pytest.fixture
def xero(monkeypatch):
    """Scripted Xero: contacts/invoices/credit notes the test sets; records each fetch."""
    state = SimpleNamespace(contacts=[], invoices=[], credit_notes=[], calls=[])

    def fetch(name):
        def call(self, **kwargs):
            state.calls.append(name)
            return list(getattr(state, name))

        return call

    monkeypatch.setattr(client_module.XeroAPIClient, "get_all_contacts", fetch("contacts"))
    monkeypatch.setattr(client_module.XeroAPIClient, "get_all_invoices", fetch("invoices"))
    monkeypatch.setattr(client_module.XeroAPIClient, "fetch_all_credit_notes", fetch("credit_notes"))
    monkeypatch.setattr(client_module.XeroAPIClient, "fetch_credit_notes_by_ids", lambda self, ids: [])
    return state


def drain(*org_ids, settings=ON):
    return XeroSyncWorker(settings=settings).run_pending(org_ids=list(org_ids))


def requests_for(db, org_id):
    db.expire_all()
    return (
        db.query(XeroSyncRequest).filter(XeroSyncRequest.org_id == org_id).order_by(XeroSyncRequest.requested_at).all()
    )


def _contact(contact_id, name, **fields):
    return SimpleNamespace(
        contact_id=contact_id,
        name=name,
        first_name=fields.get("first_name"),
        last_name=None,
        email_address="orders@example.test",
        phones=[],
        addresses=[],
        payment_terms=None,
        tax_number=None,
        account_number=None,
        contact_status="ACTIVE",
        is_customer=True,
        is_supplier=False,
        updated_date_utc=datetime(2026, 11, 30, 21, 0, tzinfo=UTC),
    )


def _invoice(invoice_id, contact_id, *, total="115.00"):
    total = Decimal(total)
    return SimpleNamespace(
        invoice_id=invoice_id,
        contact=SimpleNamespace(contact_id=contact_id),
        invoice_number="INV-0042",
        reference="Order 42",
        type="ACCREC",
        status="AUTHORISED",
        sub_total=float(total / Decimal("1.15")),
        total_tax=float(total - total / Decimal("1.15")),
        total=float(total),
        amount_due=float(total),
        amount_paid=0.0,
        currency_code=SimpleNamespace(value="NZD"),
        date=date(2026, 11, 28),
        due_date=date(2026, 12, 20),
        fully_paid_on_date=None,
        updated_date_utc=datetime(2026, 11, 30, 21, 5, tzinfo=UTC),
        line_items=[
            SimpleNamespace(
                line_item_id=f"{invoice_id}-1",
                description="Dry gin 700ml",
                item_code="GIN-700",
                quantity=2.0,
                unit_amount=0.1,  # a float Decimal(str()) keeps exact; a naive compare would not
                line_amount=0.2,
                account_code="200",
                tax_type="OUTPUT2",
                tax_amount=0.03,
                discount_rate=None,
                tracking=[SimpleNamespace(name="Region", option="Wellington")],
            ),
            SimpleNamespace(
                line_item_id=f"{invoice_id}-2",
                description="Gift box",
                item_code=None,
                quantity=1.0,
                unit_amount=100.0,
                line_amount=100.0,
                account_code="200",
                tax_type="OUTPUT2",
                tax_amount=15.0,
                discount_rate=None,
                tracking=None,
            ),
        ],
    )


def _credit_note(note_id):
    return SimpleNamespace(
        credit_note_id=note_id,
        credit_note_number="CN-0007",
        type="ACCRECCREDIT",
        status="AUTHORISED",
        contact=SimpleNamespace(name="Kererū Botanicals"),
        date=date(2026, 11, 29),
        total=Decimal("23.00"),
        currency_code=SimpleNamespace(value="NZD"),
        updated_date_utc=datetime(2026, 11, 30, 21, 10, tzinfo=UTC),
        sub_total=Decimal("20.00"),
        total_tax=Decimal("3.00"),
        allocations=[],
        line_items=[
            SimpleNamespace(
                line_item_id="cn-line-1",
                item_code="GIN-700",
                description="Dry gin",
                quantity=Decimal("1"),
                unit_amount=Decimal("20"),
                line_amount=Decimal("20"),
                tax_amount=Decimal("3"),
            )
        ],
    )


def _generation(db, org_id) -> int:
    db.expire_all()
    db.rollback()
    value = db.execute(text("SELECT generation FROM cache_generations WHERE org_id = :o"), {"o": str(org_id)}).scalar()
    return int(value or 0)


def _event_count(db, org_id) -> int:
    return db.execute(text("SELECT count(*) FROM entity_events WHERE org_id = :o"), {"o": str(org_id)}).scalar()


# --- AC2: "Sync now" queues and returns ------------------------------------------------------


def test_ac2_sync_now_queues_one_row_returns_202_and_never_calls_xero(app_client, db, org, xero):
    _connect(db, org.id)

    started = time.perf_counter()
    first = app_client.post("/api/crm/xero/sync")
    elapsed = time.perf_counter() - started
    second = app_client.post("/api/crm/xero/sync")

    assert first.status_code == 202, first.get_json()
    assert second.status_code == 202
    assert xero.calls == []  # the request never waited on Xero
    assert elapsed < 0.5  # spec G17: < 100 ms target, asserted against a CI-safe ceiling
    body1, body2 = first.get_json(), second.get_json()
    assert (body1["created"], body2["created"]) == (True, False)
    assert body1["request_id"] == body2["request_id"]
    rows = requests_for(db, org.id)
    assert [(r.kind, r.status, r.triggered_by) for r in rows] == [("full", "queued", "manual_full")]


def test_ac2_a_queued_full_sync_answers_an_incremental_request(db, org):
    full, created_full = queue.enqueue_sync(db, org.id, "full", triggered_by="test")
    incremental, created_incremental = queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    db.commit()

    assert created_full and not created_incremental
    assert incremental.id == full.id
    assert len(requests_for(db, org.id)) == 1


def test_ac2_concurrent_presses_insert_one_row(db, org):
    """The partial unique index, not a read-then-insert, keeps it to one queued row."""
    from app.core.db import SessionLocal
    from app.core.security.tenant_scope import tenant_scope

    barrier = threading.Barrier(4)
    ids = []

    def press():
        session = SessionLocal()
        try:
            with tenant_scope(org.id):
                barrier.wait()
                row, _ = queue.enqueue_sync(session, org.id, "incremental", triggered_by="test")
                session.commit()
                ids.append(row.id)
        finally:
            session.close()

    threads = [threading.Thread(target=press) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(ids)) == 1
    assert len(requests_for(db, org.id)) == 1


def test_ac2_invoice_create_queues_an_incremental_sync_instead_of_syncing(db, org, xero, monkeypatch):
    from app.features.crm.models.xero_contact import XeroContact

    _connect(db, org.id)
    contact = XeroContact(org_id=org.id, xero_contact_id="xc-1", xero_tenant_id="fake-tenant-id", name="Harbour")
    db.add(contact)
    db.commit()
    created = SimpleNamespace(
        invoice_id="xi-new", invoice_number="INV-9", status="DRAFT", date=date(2026, 12, 1), due_date=None, total=10
    )
    monkeypatch.setattr(client_module.XeroAPIClient, "create_invoice", lambda self, **kw: created)

    result = CRMService(db).create_customer_invoice(
        contact.id,
        org.id,
        {"invoice_date": "2026-12-01", "line_items": [{"description": "Gin", "quantity": 1, "unit_amount": 10}]},
    )

    assert result["xero_invoice_id"] == "xi-new"
    assert xero.calls == []
    rows = requests_for(db, org.id)
    assert [(r.kind, r.status, r.triggered_by) for r in rows] == [("incremental", "queued", "crm_invoice_create")]


# --- AC3: hourly scheduler ---------------------------------------------------------------------


@pytest.fixture
def three_orgs(db):
    orgs = [OrganisationFactory() for _ in range(3)]
    db.commit()
    ids = [SimpleNamespace(id=o.id) for o in orgs]
    yield orgs
    purge(db, *ids)


def test_ac3_the_scheduler_queues_connected_orgs_once_and_skips_disconnected_ones(db, three_orgs):
    from app.features.crm.models.xero_tenant import XeroTenant

    a, b, gone = three_orgs
    for o in three_orgs:
        _connect(db, o.id)
    db.query(XeroTenant).filter(XeroTenant.org_id == gone.id).update({"is_connected": False})
    db.commit()
    worker = XeroSyncWorker(settings=ON)

    first = set(worker.schedule_due())
    again = set(worker.schedule_due())

    assert {a.id, b.id} <= first and gone.id not in first
    assert not ({a.id, b.id} & again)  # one queued sync each, no duplicates
    assert [r.triggered_by for r in requests_for(db, a.id)] == ["scheduled"]
    assert requests_for(db, gone.id) == []


def test_ac3_an_org_is_due_again_after_the_interval_plus_its_own_jitter(db, three_orgs):
    a = three_orgs[0]
    _connect(db, a.id)
    worker = XeroSyncWorker(settings=ON)
    worker.schedule_due()
    (row,) = requests_for(db, a.id)
    jitter = timedelta(seconds=jitter_seconds(a.id, ON.jitter_minutes))
    row.status, row.finished_at = "done", utc_now()
    row.requested_at = utc_now() - timedelta(minutes=60) - jitter + timedelta(minutes=1)
    db.commit()
    assert a.id not in worker.schedule_due()  # a minute short of its slot

    row.requested_at = utc_now() - timedelta(minutes=60) - jitter - timedelta(seconds=5)
    db.commit()
    assert a.id in worker.schedule_due()
    assert 0 <= jitter.total_seconds() < ON.jitter_minutes * 60
    assert jitter_seconds(a.id, 10) == jitter_seconds(a.id, 10)  # stable per org


def test_ac3_a_failing_org_never_stops_the_others(db, three_orgs, xero, monkeypatch):
    from app.features.crm.services.xero_sync_service import XeroSyncService

    a, b, _ = three_orgs
    _connect(db, a.id)
    _connect(db, b.id)
    real = XeroSyncService.incremental_sync

    def flaky(self, org_id, triggered_by="manual"):
        if org_id == a.id:
            raise RuntimeError("database fell over for this org")
        return real(self, org_id, triggered_by)

    monkeypatch.setattr(XeroSyncService, "incremental_sync", flaky)
    worker = XeroSyncWorker(settings=ON)
    worker.schedule_due()

    worker.run_pending(org_ids=[a.id, b.id])

    (ra,) = requests_for(db, a.id)
    (rb,) = requests_for(db, b.id)
    assert rb.status == "done"
    assert (ra.status, ra.error_code) == ("queued", "failed")  # retried later, after backoff
    assert ra.not_before > utc_now() + timedelta(seconds=30)


# --- AC4: never two syncs of one org ------------------------------------------------------------


def test_ac4_two_workers_never_sync_one_org_at_the_same_time(db, org, xero, monkeypatch):
    """Worker 2 tries the org while worker 1 is mid-run (after a commit, which would end a transaction-level
    lock): it must defer its row, not run alongside. Ordered with events, not sleeps, so it can't race.

    The two rows are a sync and a historical purchases run: a finished sync legitimately answers (absorbs) an
    earlier waiting incremental, which would hide the deferral this test is about."""
    from app.features.crm.services.xero_sync_service import XeroSyncService

    _connect(db, org.id)
    inflight = {"now": 0, "max": 0}
    lock = threading.Lock()
    first_inside = threading.Event()
    second_done = threading.Event()

    def busy(self):
        with lock:
            inflight["now"] += 1
            inflight["max"] = max(inflight["max"], inflight["now"])
        try:
            self.db.commit()  # the real sync commits mid-run; a transaction-level lock would end here
            first_inside.set()
            assert second_done.wait(30), "the second worker never finished trying"
            self.db.commit()
        finally:
            with lock:
                inflight["now"] -= 1

    def sync(self, org_id, triggered_by="manual"):
        busy(self)
        fields = ("contacts_synced", "invoices_synced", "credit_notes_synced", "sales_allocated", "sales_unmapped")
        return SimpleNamespace(
            success=True,
            partial=False,
            errors=[],
            sales_insufficient_stock=0,
            records_changed=0,
            **dict.fromkeys(fields, 0),
        )

    def history(self, org_id, date_from, date_to):
        busy(self)
        return {"documents": 0, "lines": 0}

    monkeypatch.setattr(XeroSyncService, "incremental_sync", sync)
    monkeypatch.setattr(XeroSyncService, "historical_purchases", history)
    queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    queue.enqueue_historical_purchases(db, org.id, date(2026, 1, 1), date(2026, 1, 31))
    db.commit()

    outcomes = {}

    def first():
        outcomes["first"] = [o.status for o in XeroSyncWorker(settings=ON).run_pending(limit=1, org_ids=[org.id])]

    def second():
        assert first_inside.wait(30), "the first worker never started its run"
        try:
            outcomes["second"] = [o.status for o in XeroSyncWorker(settings=ON).run_pending(limit=1, org_ids=[org.id])]
        finally:
            second_done.set()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert inflight["max"] == 1
    assert (outcomes["first"], outcomes["second"]) == (["done"], ["deferred"])
    deferred = [r for r in requests_for(db, org.id) if r.status == "queued"]
    assert len(deferred) == 1 and deferred[0].not_before > utc_now()
    assert deferred[0].attempts == 0  # a deferral spends no attempt


# --- AC5: an unchanged sync writes nothing -------------------------------------------------------


def _load_xero(xero):
    xero.contacts = [_contact("xc-harbour", "Harbour Spirits Co.")]
    xero.invoices = [_invoice("xi-42", "xc-harbour")]
    xero.credit_notes = [_credit_note("xcn-7")]


def _sync_once(db, org_id):
    queue.enqueue_sync(db, org_id, "incremental", triggered_by="test")
    db.commit()
    (outcome,) = drain(org_id)
    assert outcome.status == "done", outcome
    return outcome


def test_ac5_an_unchanged_sync_bumps_no_cache_generation_and_adds_no_event(db, org, xero):
    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.models.xero_invoice import XeroInvoice

    _connect(db, org.id)
    _load_xero(xero)
    _sync_once(db, org.id)  # first sight: writes everything
    gen_before, events_before = _generation(db, org.id), _event_count(db, org.id)
    invoice_updated = db.query(XeroInvoice.updated_at).filter(XeroInvoice.org_id == org.id).scalar()
    note_updated = db.query(XeroCreditNote.updated_at).filter(XeroCreditNote.org_id == org.id).scalar()
    assert gen_before > 0

    outcome = _sync_once(db, org.id)  # Xero answers exactly the same records (the resume overlap)

    assert _generation(db, org.id) == gen_before
    assert _event_count(db, org.id) == events_before
    assert db.query(XeroInvoice.updated_at).filter(XeroInvoice.org_id == org.id).scalar() == invoice_updated
    assert db.query(XeroCreditNote.updated_at).filter(XeroCreditNote.org_id == org.id).scalar() == note_updated
    (_, second) = [r for r in requests_for(db, org.id)]
    assert second.result["records_changed"] == 0 and second.result["invoices_synced"] == 1
    assert outcome.stats.get("api_calls", 0) == 0  # the stubs replace the HTTP layer entirely


def test_ac5_one_changed_invoice_bumps_once_and_writes_only_that_invoice(db, org, xero):
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.models.xero_invoice import XeroInvoice

    _connect(db, org.id)
    _load_xero(xero)
    _sync_once(db, org.id)
    gen_before = _generation(db, org.id)
    contact_updated = db.query(XeroContact.updated_at).filter(XeroContact.org_id == org.id).scalar()

    xero.invoices = [_invoice("xi-42", "xc-harbour", total="230.00")]
    _sync_once(db, org.id)

    assert _generation(db, org.id) > gen_before
    stored = db.query(XeroInvoice).filter(XeroInvoice.org_id == org.id).one()
    assert Decimal(str(stored.total)) == Decimal("230.0000")
    assert db.query(XeroContact.updated_at).filter(XeroContact.org_id == org.id).scalar() == contact_updated
    assert requests_for(db, org.id)[-1].result["records_changed"] == 1


def test_ac5_a_costing_org_with_no_new_purchases_writes_no_costing_settings(db, monkeypatch):
    from tests.test_costing_purchases import FakeXero, connect, new_org

    costing_org = new_org(db)
    costing_ref = SimpleNamespace(id=costing_org.id)
    try:
        connect(db, costing_org.id)
        FakeXero().install(monkeypatch)
        _sync_once(db, costing_org.id)  # bootstraps the purchases cursor (one write)
        gen_before = _generation(db, costing_org.id)

        _sync_once(db, costing_org.id)
        _sync_once(db, costing_org.id)

        assert _generation(db, costing_org.id) == gen_before
    finally:
        purge(db, costing_ref)


# --- AC6: rate limits -------------------------------------------------------------------------------


class _Http429Error(Exception):
    def __init__(self, retry_after):
        super().__init__("rate limited")
        self.status = 429
        self.http_resp = SimpleNamespace(status=429, headers={"Retry-After": str(retry_after)})


@pytest.fixture
def fake_clock(monkeypatch):
    state = {"now": 1000.0, "slept": []}

    def sleep(seconds):
        state["slept"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(client_module, "time", SimpleNamespace(monotonic=lambda: state["now"], sleep=sleep))
    monkeypatch.setattr(client_module, "_rate_limiter", client_module.XeroRateLimiter())
    return state


def _client(tenant="tenant-a"):
    c = client_module.XeroAPIClient(None, uuid4())
    c._api_client = object()
    c._xero_tenant_id = tenant
    return c


def test_ac6_a_429_waits_at_least_retry_after_before_trying_again(fake_clock):
    outcomes = [_Http429Error(7), "ok"]

    def call():
        out = outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    with client_module.worker_call_context({}) as stats:
        assert _client()._call_with_retry(call) == "ok"
    assert fake_clock["slept"] == [7]
    assert stats == {"api_calls": 2, "rate_limited": 1}


def test_ac6_a_long_retry_after_requeues_the_org_for_when_xero_allows_it(db, org, xero, monkeypatch):
    _connect(db, org.id)

    def limited(self, **kwargs):
        raise client_module.XeroRateLimitedError(3600)

    monkeypatch.setattr(client_module.XeroAPIClient, "get_all_contacts", limited)
    queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    db.commit()

    (outcome,) = drain(org.id)

    (row,) = requests_for(db, org.id)
    assert outcome.status == "requeued"
    assert (row.status, row.error_code, row.attempts) == ("queued", "rate_limited", 0)
    assert row.not_before > utc_now() + timedelta(minutes=59)


def test_ac6_in_the_worker_a_retry_after_over_a_minute_raises_and_a_web_request_never_waits_over_10s(fake_clock):
    def always():
        raise _Http429Error(30)

    with pytest.raises(client_module.XeroRateLimitedError):
        _client()._call_with_retry(always)  # a web request: 30 s is over its 10 s cap
    assert fake_clock["slept"] == []

    with client_module.worker_call_context({}), pytest.raises(client_module.XeroRateLimitedError):
        _client()._call_with_retry(always)  # the worker waits 30 s, twice, then gives the org back
    assert fake_clock["slept"] == [30, 30]


def test_ac6_a_burst_never_puts_more_than_60_calls_in_any_minute_for_one_tenant(fake_clock):
    limiter = client_module._rate_limiter
    stamps = []
    for _ in range(200):
        limiter.wait_if_needed("tenant-a")
        stamps.append(fake_clock["now"])

    for i, start in enumerate(stamps):
        in_window = [s for s in stamps[i:] if s - start < 60]
        assert len(in_window) <= 60


def test_ac6_the_daily_budget_stops_one_tenant_and_not_another(fake_clock, monkeypatch):
    monkeypatch.setattr(client_module, "_DAILY_LIMIT_CALLS", 120)
    limiter = client_module._rate_limiter
    for _ in range(120):
        limiter.wait_if_needed("tenant-a")

    with pytest.raises(client_module.XeroRateLimitedError) as exc:
        limiter.wait_if_needed("tenant-a")
    assert exc.value.retry_after > 60 * 60  # most of a day away
    limiter.wait_if_needed("tenant-b")  # a different Xero org has its own budget: no raise


def test_ac6_the_real_daily_budget_is_under_xeros_5000(monkeypatch):
    assert client_module._DAILY_LIMIT_CALLS <= 4900 and client_module._RATE_LIMIT_CALLS <= 60


# --- AC7: status, error state and the Pulse hint ----------------------------------------------------


def test_ac7_status_shows_syncing_then_last_synced(app_client, db, org, xero):
    _connect(db, org.id)
    app_client.post("/api/crm/xero/sync")
    queued = app_client.get("/api/crm/xero/status").get_json()["sync"]
    assert (queued["state"], queued["enabled"]) == ("queued", True)

    drain(org.id)

    done = app_client.get("/api/crm/xero/status").get_json()["sync"]
    assert done["state"] == "idle"
    assert done["last_success_at"] is not None
    assert (done["error_code"], done["error"], done["stale"]) == (None, None, False)
    assert done["last_result"] == {"sales_allocated": 0, "sales_unmapped": 0, "sales_insufficient_stock": 0}


def test_ac7_a_failed_sync_shows_a_plain_words_error_never_the_exception(app_client, db, org, xero, monkeypatch):
    _connect(db, org.id)

    def broken(self, **kwargs):
        raise RuntimeError('relation "xero_contacts" violates SECRET-INTERNAL detail')

    monkeypatch.setattr(client_module.XeroAPIClient, "get_all_contacts", broken)
    monkeypatch.setattr(client_module.XeroAPIClient, "get_all_invoices", broken)
    monkeypatch.setattr(client_module.XeroAPIClient, "fetch_all_credit_notes", broken)
    app_client.post("/api/crm/xero/sync")
    drain(org.id)

    body = app_client.get("/api/crm/xero/status").get_json()
    sync = body["sync"]
    assert sync["error_code"] == "failed"
    assert sync["error"] == queue.ERROR_MESSAGES["failed"]
    assert "SECRET-INTERNAL" not in str(body)


def test_ac7_a_dead_connection_says_reconnect(app_client, db, org, xero, monkeypatch):
    from app.features.crm.services.xero_oauth_service import XeroTokenExpiredError

    _connect(db, org.id)

    def expired(self, **kwargs):
        raise XeroTokenExpiredError("refresh token rejected")

    monkeypatch.setattr(client_module.XeroAPIClient, "get_all_contacts", expired)
    app_client.post("/api/crm/xero/sync")
    drain(org.id)

    body = app_client.get("/api/crm/xero/status").get_json()
    assert body["reconnect_required"] is True
    assert body["sync"]["error"] == queue.ERROR_MESSAGES["reconnect_required"]


def test_ac7_a_finished_sync_publishes_a_pulse_hint_when_pulse_is_on(db, org, xero, monkeypatch):
    import app.core.realtime as realtime
    from app.core.realtime import settings as realtime_settings_module

    _connect(db, org.id)
    sent = []
    monkeypatch.setattr(
        realtime,
        "publish",
        lambda topic, kind, ids=(), cursor=None, session=None: sent.append((topic, kind, [str(i) for i in ids])),
    )
    monkeypatch.setattr(realtime_settings_module, "realtime_settings", lambda: SimpleNamespace(enabled=True))
    row, _ = queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    db.commit()

    drain(org.id)

    assert sent == [(f"org:{org.id}:xero", "xero.synced", [str(row.id)])]


def test_ac7_with_pulse_off_no_hint_is_sent_and_the_poll_still_sees_it(db, org, xero, monkeypatch):
    import app.core.realtime as realtime
    from app.core.realtime import settings as realtime_settings_module

    _connect(db, org.id)
    sent = []
    monkeypatch.setattr(realtime, "publish", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(realtime_settings_module, "realtime_settings", lambda: SimpleNamespace(enabled=False))
    queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    db.commit()

    drain(org.id)

    assert sent == []
    assert queue.sync_status(db, org.id, connected=True)["last_success_at"] is not None


# --- AC8: kill switch ---------------------------------------------------------------------------------


def test_ac8_switched_off_nothing_is_queued_nothing_runs_and_the_page_is_told(app_client, db, org, xero, monkeypatch):
    _connect(db, org.id)
    queue.enqueue_sync(db, org.id, "incremental", triggered_by="before-off")
    db.commit()
    monkeypatch.setenv("BIZE_XERO_SYNC_ENABLED", "0")

    resp = app_client.post("/api/crm/xero/sync")
    ran = XeroSyncWorker().run_pending(org_ids=[org.id])  # settings read from config + env
    ticked = XeroSyncWorker().tick()
    status = app_client.get("/api/crm/xero/status").get_json()["sync"]

    assert resp.status_code == 409 and resp.get_json()["error"] == "xero_sync_disabled"
    assert ran == [] and ticked == []
    assert [r.status for r in requests_for(db, org.id)] == ["queued"]  # the earlier row is untouched
    assert xero.calls == []
    assert (status["enabled"], status["disabled_message"]) == (False, queue.DISABLED_MESSAGE)


def test_ac8_switched_off_invoice_paths_and_oauth_queue_nothing(db, org, monkeypatch):
    monkeypatch.setenv("BIZE_XERO_SYNC_ENABLED", "0")

    assert queue.enqueue_sync_quietly(db, org.id, "incremental", triggered_by="crm_invoice_create") is None
    with pytest.raises(queue.XeroSyncDisabledError):
        queue.enqueue_historical_purchases(db, org.id, date(2026, 1, 1), date(2026, 2, 1))
    db.commit()
    assert requests_for(db, org.id) == []


def test_ac8_the_environment_can_only_force_it_off(monkeypatch):
    from app.features.xero_sync.services.settings import xero_sync_settings

    monkeypatch.setenv("BIZE_XERO_SYNC_ENABLED", "1")
    assert xero_sync_settings().enabled is True  # local/test ini: on
    from app.utils.config_loader import config

    monkeypatch.setattr(config, "getboolean", lambda section, key, fallback=False: False)
    assert xero_sync_settings().enabled is False  # ini off (prod): "1" in the environment changes nothing


def test_ac8_prod_ships_switched_off():
    import configparser
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app" / "config"
    for name, expected in (("prod.ini", False), ("prod.ini.template", False), ("local.ini", True), ("test.ini", True)):
        parser = configparser.ConfigParser()
        parser.read(root / name)
        assert parser.getboolean("xero_sync", "enabled") is expected, name


# --- AC9: heartbeat and health -------------------------------------------------------------------


def test_ac9_health_passes_with_a_fresh_heartbeat_and_fails_with_a_stale_one(db):
    from app.cli.xero import xero as xero_cli

    worker = XeroSyncWorker(settings=ON, worker_id=f"test-{uuid4().hex[:8]}")
    worker.hostname = f"health-{uuid4().hex[:8]}"
    worker.beat()
    try:
        import app.features.xero_sync.services.worker as worker_module

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(worker_module.socket, "gethostname", lambda: worker.hostname)
            healthy = CliRunner().invoke(xero_cli, ["health"])
            db.query(XeroSyncHeartbeat).filter(XeroSyncHeartbeat.worker_id == worker.worker_id).update(
                {"beat_at": utc_now() - timedelta(minutes=3)}
            )
            db.commit()
            stale = CliRunner().invoke(xero_cli, ["health"])
        assert healthy.exit_code == 0, healthy.output
        assert stale.exit_code == 1
    finally:
        db.query(XeroSyncHeartbeat).filter(XeroSyncHeartbeat.worker_id == worker.worker_id).delete()
        db.commit()


def test_ac9_a_run_counts_in_the_metrics(db, org, xero, caplog):
    from app.features.xero_sync.services import metrics

    _connect(db, org.id)
    before = metrics.snapshot().get("runs.done", 0)
    queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    db.commit()
    drain(org.id)
    assert metrics.snapshot()["runs.done"] == before + 1

    status = queue.sync_status(db, org.id, connected=True)
    assert status["stale"] is False


def test_ac9_a_connected_org_with_no_recent_success_is_stale(db, org):
    status = queue.sync_status(db, org.id, connected=True)
    assert status["stale"] is True  # never synced
    assert queue.sync_status(db, org.id, connected=False)["stale"] is False


# --- AC10: a dead worker's row is picked up again --------------------------------------------------


def test_ac10_a_row_left_running_by_a_dead_worker_is_requeued(db, org, xero):
    _connect(db, org.id)
    row, _ = queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
    row.status, row.started_at, row.attempts, row.worker_id = "running", utc_now(), 1, "gone-worker"
    db.commit()
    db.add(
        XeroSyncHeartbeat(
            worker_id="gone-worker", hostname="old", pid=1, enabled=True, beat_at=utc_now() - timedelta(minutes=6)
        )
    )
    db.commit()
    try:
        assert queue.sync_status(db, org.id, connected=True)["state"] == "running"

        XeroSyncWorker(settings=ON).recover_stuck()

        db.expire_all()
        assert queue.sync_status(db, org.id, connected=True)["state"] == "queued"
        (outcome,) = drain(org.id)
        assert outcome.status == "done"
        db.expire_all()
        assert queue.sync_status(db, org.id, connected=True)["state"] == "idle"  # no longer "Syncing…"
    finally:
        db.query(XeroSyncHeartbeat).filter(XeroSyncHeartbeat.worker_id == "gone-worker").delete()
        db.commit()


def test_ac10_a_live_workers_row_is_left_alone_and_an_exhausted_one_fails(db, org):
    worker = XeroSyncWorker(settings=ON, worker_id=f"live-{uuid4().hex[:8]}")
    worker.beat()
    try:
        live, _ = queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
        live.status, live.started_at, live.worker_id = "running", utc_now(), worker.worker_id
        dead, _ = queue.enqueue_sync(db, org.id, "full", triggered_by="test")
        dead.status, dead.started_at, dead.worker_id, dead.attempts = (
            "running",
            utc_now(),
            "nobody",
            runner.MAX_ATTEMPTS,
        )
        db.commit()

        worker.recover_stuck()

        db.expire_all()
        by_kind = {r.kind: r.status for r in requests_for(db, org.id)}
        assert by_kind == {"incremental": "running", "full": "failed"}
    finally:
        db.query(XeroSyncHeartbeat).filter(XeroSyncHeartbeat.worker_id == worker.worker_id).delete()
        db.commit()


# --- AC11: who hears org:<id>:xero ------------------------------------------------------------------


def test_ac11_the_xero_topic_goes_to_same_org_sales_viewers_only(db, org):
    other = OrganisationFactory()
    db.commit()
    other_ref = SimpleNamespace(id=other.id)
    try:
        seller = UserFactory(org_id=org.id, role=UserRole.SALES)
        maker = UserFactory(org_id=org.id, role=UserRole.PRODUCTION)
        stranger = UserFactory(org_id=other.id, role=UserRole.SALES)
        db.commit()

        assert topics.xero_topics(seller, org.id) == [f"org:{org.id}:xero"]
        assert topics.xero_topics(maker, org.id) == []
        assert topics.xero_topics(stranger, org.id) == []  # never another org's topic
    finally:
        purge(db, other_ref)


def test_ac9_the_scheduler_logs_a_stale_org_once_an_hour_and_not_a_fresh_one(db, three_orgs, monkeypatch):
    import app.features.xero_sync.services.worker as worker_module
    from app.features.crm.models.xero_sync_job import XeroSyncJob

    warned = []
    monkeypatch.setattr(worker_module.logger, "warning", lambda event, **fields: warned.append((event, fields)))

    stale, fresh, _ = three_orgs
    for o, hours in ((stale, 4), (fresh, 1)):
        _connect(db, o.id)
        db.add(
            XeroSyncJob(
                org_id=o.id,
                xero_tenant_id="fake-tenant-id",
                sync_type="incremental",
                status="completed",
                completed_at=utc_now() - timedelta(hours=hours),
                triggered_by="scheduled",
            )
        )
    db.commit()
    worker = XeroSyncWorker(settings=ON)

    worker.schedule_due()
    worker.schedule_due()

    stale_orgs = [fields["org_id"] for event, fields in warned if event == "xero_sync.stale"]
    assert stale_orgs.count(str(stale.id)) == 1  # once, not every pass
    assert str(fresh.id) not in stale_orgs


def test_ac6_one_tenant_waiting_out_its_minute_never_holds_up_another(monkeypatch):
    """Security review F1: the limiter is shared by every request thread; it must not sleep holding its lock."""
    monkeypatch.setattr(client_module, "_RATE_LIMIT_CALLS", 2)
    monkeypatch.setattr(client_module, "_RATE_LIMIT_WINDOW", 1.5)
    limiter = client_module.XeroRateLimiter()
    limiter.wait_if_needed("tenant-a")
    limiter.wait_if_needed("tenant-a")
    busy = threading.Thread(target=limiter.wait_if_needed, args=("tenant-a",))  # sleeps ~2 s for its slot
    busy.start()
    time.sleep(0.2)  # tenant A is now asleep, waiting for its window

    started = time.monotonic()
    limiter.wait_if_needed("tenant-b")
    waited = time.monotonic() - started
    busy.join()

    assert waited < 0.5, f"tenant B waited {waited:.2f}s behind tenant A's rate limit"


def test_historical_runs_one_range_at_a_time_per_org(db, org):
    """Security review F3: an org can't stack range after range ahead of every org's hourly sync."""
    first, created = queue.enqueue_historical_purchases(db, org.id, date(2026, 1, 1), date(2026, 3, 31))
    same, again = queue.enqueue_historical_purchases(db, org.id, date(2026, 1, 1), date(2026, 3, 31))
    with pytest.raises(queue.HistoricalRunBusyError):
        queue.enqueue_historical_purchases(db, org.id, date(2025, 1, 1), date(2025, 3, 31))
    db.commit()

    assert created and not again and same.id == first.id
    assert [r.kind for r in requests_for(db, org.id)] == ["historical_purchases"]


def test_a_request_is_found_only_under_its_own_org(db, org):
    """The repository filters by org itself, not only through the request's tenant filter (which the worker,
    running outside a request, doesn't have)."""
    from app.features.xero_sync.repositories.sync_request_repo import XeroSyncRequestRepository

    other = OrganisationFactory()
    db.commit()
    other_ref = SimpleNamespace(id=other.id)
    try:
        row, _ = queue.enqueue_sync(db, org.id, "incremental", triggered_by="test")
        db.commit()
        repo = XeroSyncRequestRepository(db)

        assert repo.get_for_org(org.id, row.id) is not None  # [CONTROL]
        assert repo.get_for_org(other.id, row.id) is None
    finally:
        purge(db, other_ref)
