"""BILLING-INVOICES: each customer's invoice is made from its plan, once per period, and only it can see it."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.user import UserRole
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.features.billing import issue, service
from app.features.billing.models import OrgBilling, OrgBillingInvoice
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.services.bize_invoices import BizeInvoiceService
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory
from tests.org_purge import purge_orgs

DAY = date(2027, 1, 31)


@pytest.fixture
def world(db, monkeypatch):
    from app.api.app_factory import create_app

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, REQUIRE_ADMIN_2FA=False)
    issuer, a, b = OrganisationFactory(), OrganisationFactory(), OrganisationFactory()
    db.commit()
    w = SimpleNamespace(app=app, issuer=issuer.id, a=a.id, b=b.id, a_name=a.name, b_name=b.name)
    db.add(
        SalesInvoiceSettings(
            org_id=w.issuer,
            legal_name="biz-e Limited",
            gst_registered=True,
            gst_number="123-456-789",
            payment_instructions="Pay 12-3456-7890123-00",
            number_prefix="BZE-",
        )
    )
    w.users = {}
    for org, key in ((w.a, "a"), (w.b, "b")):
        for role in (UserRole.ADMIN, UserRole.MEMBER):
            user = UserFactory(org_id=org, email=f"bill-{uuid4().hex[:10]}@example.test", role=role)
            w.users[key, role] = user.email
    db.commit()
    monkeypatch.setattr(service, "issuer_org_id", lambda: w.issuer)
    monkeypatch.setattr(issue, "issuer_org_id", lambda: w.issuer)
    with app.app_context():
        yield w
    db.rollback()
    purge_orgs(db, [w.a, w.b, w.issuer])


def _plan(db, org_id, day=DAY, *, price="250.00", period="month"):
    service.set_plan(
        db, org_id, plan_name="Compliance", price=Decimal(price), period=period, next_invoice_on=day, today=DAY
    )


def _invoices(db, w, org_id):
    db.expire_all()
    row = service.get_billing(db, org_id)
    with tenant_scope(w.issuer):
        return (
            db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == w.issuer, XeroInvoice.contact_id == row.issuer_contact_id)
            .order_by(XeroInvoice.invoice_number)
            .all()
        )


def _client(w, key, role=UserRole.ADMIN):
    client = w.app.test_client()
    client.environ_base.update(HTTP_X_FORWARDED_PROTO="https", **{"wsgi.url_scheme": "https"})
    signed_in = client.post("/auth/login", json={"email": w.users[key, role], "password": DEFAULT_TEST_PASSWORD})
    assert signed_in.status_code == 200, signed_in.data
    return client


@pytest.mark.parametrize(
    ("start", "period", "day", "expected"),
    [
        (date(2027, 1, 31), "month", 31, date(2027, 2, 28)),
        (date(2027, 2, 28), "month", 31, date(2027, 3, 31)),  # the 31st comes back
        (date(2027, 12, 5), "month", 5, date(2028, 1, 5)),
        (date(2028, 2, 29), "year", 29, date(2029, 2, 28)),
    ],
)
def test_the_next_period_keeps_the_billing_day(start, period, day, expected):
    assert issue.next_period(start, period, day) == expected


def test_a_due_customer_gets_a_numbered_gst_invoice_for_the_period_ahead(world, db):
    _plan(db, world.a)
    result = issue.issue_due(db, DAY)
    assert (len(result.issued), result.failed) == (1, [])

    [invoice] = _invoices(db, world, world.a)
    assert (invoice.status, invoice.source, invoice.invoice_number) == ("AUTHORISED", "bize", "BZE-0001")
    assert (invoice.sub_total, invoice.total_tax, invoice.total) == (Decimal("250"), Decimal("37.5"), Decimal("287.5"))
    assert (invoice.date, invoice.due_date) == (DAY, date(2027, 2, 20))
    with tenant_scope(world.issuer):
        [line] = BizeInvoiceService(db).lines(world.issuer, invoice.id)
        contact = db.get(XeroContact, invoice.contact_id)
    assert line.description == "Compliance, 31 January 2027 to 27 February 2027"
    assert contact.name == world.a_name and contact.email_address == world.users["a", UserRole.ADMIN]
    assert contact.sync_to_xero is False
    assert service.get_billing(db, world.a).next_invoice_on == date(2027, 2, 28)


def test_running_again_or_moving_the_date_back_never_bills_a_period_twice(world, db):
    _plan(db, world.a)
    issue.issue_due(db, DAY)
    assert issue.issue_due(db, DAY).issued == []
    with pytest.raises(service.BillingError, match="already invoiced up to 27 February 2027"):
        _plan(db, world.a, date(2027, 2, 10))
    db.rollback()
    # Even if the date were put back behind the form's check, the period's key refuses it.
    service.locked_billing(db, world.a).next_invoice_on = DAY
    db.commit()
    result = issue.issue_due(db, DAY)
    assert (result.issued, result.failed) == ([], [world.a])
    assert len(_invoices(db, world, world.a)) == 1


def test_missed_periods_are_caught_up_but_a_wrong_date_is_not(world, db):
    _plan(db, world.a)
    assert len(issue.issue_due(db, date(2027, 3, 1)).issued) == 2
    _plan(db, world.b)
    late = issue.issue_due(db, date(2027, 8, 1))
    assert late.issued == [] and set(late.failed) == {world.a, world.b}


def test_a_failure_leaves_nothing_behind_and_the_others_are_billed(world, db, monkeypatch):
    _plan(db, world.a)
    _plan(db, world.b)
    real = BizeInvoiceService.approve
    failing = {"on": True}

    def approve(self, org_id, invoice_id, actor, **kw):
        result = real(self, org_id, invoice_id, actor, **kw)
        with tenant_scope(org_id):
            name = self.db.get(XeroContact, result[0].contact_id).name
        if failing["on"] and name == world.a_name:
            raise RuntimeError("stopped after numbering")
        return result

    monkeypatch.setattr(BizeInvoiceService, "approve", approve)
    result = issue.issue_due(db, DAY)
    assert (len(result.issued), result.failed) == (1, [world.a])
    row = service.get_billing(db, world.a)
    assert row.next_invoice_on == DAY and row.issuer_contact_id is None
    with unscoped():
        assert db.query(OrgBillingInvoice).filter(OrgBillingInvoice.org_id == world.a).count() == 0
        assert db.query(XeroInvoice).filter(XeroInvoice.org_id == world.issuer).count() == 1
    db.rollback()

    failing["on"] = False
    assert len(issue.issue_due(db, DAY).issued) == 1
    numbers = {i.invoice_number for org in (world.a, world.b) for i in _invoices(db, world, org)}
    assert numbers == {"BZE-0001", "BZE-0002"}  # no number was used up


def test_two_runs_at_once_make_one_invoice(world, db):
    import threading

    from app.core.db import SessionLocal

    _plan(db, world.a)
    db.rollback()
    results, gate = [], threading.Barrier(2)

    def run():
        with SessionLocal() as session:
            gate.wait()
            results.append(issue.issue_due(session, DAY))

    threads = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert sum(len(r.issued) for r in results) == 1 and not any(r.failed for r in results)
    assert len(_invoices(db, world, world.a)) == 1


@pytest.mark.parametrize("status", [OrganisationStatus.CLOSING, OrganisationStatus.SUSPENDED])
def test_a_closed_or_suspended_customer_is_not_invoiced(world, db, status):
    _plan(db, world.a)
    with unscoped():
        db.query(Organisation).filter(Organisation.id == world.a).update({"status": status})
    db.commit()
    result = issue.issue_due(db, DAY)
    assert (result.issued, result.failed) == ([], [])
    kept = service.get_billing(db, world.a).next_invoice_on
    # Closing waits in case it is reopened; suspended time isn't charged for later.
    assert kept == (DAY if status == OrganisationStatus.CLOSING else DAY + timedelta(days=1))


def _set_status(db, org_id, status):
    with unscoped():
        db.query(Organisation).filter(Organisation.id == org_id).update({"status": status})
    db.commit()


@pytest.mark.parametrize("days", [1, 45])
def test_a_suspension_costs_only_the_days_it_lasted_even_on_a_yearly_plan(world, db, days):
    """Review of !902: a one-day suspension on the invoice day used to skip the whole year's fee."""
    service.set_plan(
        db, world.a, plan_name="Compliance", price=Decimal("3000"), period="year", next_invoice_on=DAY, today=DAY
    )
    _set_status(db, world.a, OrganisationStatus.SUSPENDED)
    for day in range(days):
        assert issue.issue_due(db, DAY + timedelta(days=day)).issued == []
    _set_status(db, world.a, OrganisationStatus.ACTIVE)
    back = DAY + timedelta(days=days)
    assert len(issue.issue_due(db, back).issued) == 1
    db.rollback()
    with unscoped():
        [record] = db.query(OrgBillingInvoice).filter(OrgBillingInvoice.org_id == world.a).all()
        assert record.period_start == back
    assert service.get_billing(db, world.a).next_invoice_on == back.replace(year=back.year + 1)


def test_a_long_suspension_first_seen_late_waits_and_is_not_a_failure(world, db):
    _plan(db, world.a)
    _set_status(db, world.a, OrganisationStatus.SUSPENDED)
    late = DAY + timedelta(days=200)
    result = issue.issue_due(db, late)
    assert (result.issued, result.failed) == ([], [])
    _set_status(db, world.a, OrganisationStatus.ACTIVE)
    assert len(issue.issue_due(db, late + timedelta(days=1)).issued) == 1


def test_nothing_is_invoiced_without_a_date_or_an_issuer(world, db, monkeypatch):
    service.set_plan(
        db, world.a, plan_name="Compliance", price=Decimal("250"), period="month", next_invoice_on=None, today=DAY
    )
    assert issue.issue_due(db, date(2030, 1, 1)).issued == []
    _plan(db, world.a)
    monkeypatch.setattr(issue, "issuer_org_id", lambda: None)
    assert issue.issue_due(db, DAY).issued == []


def test_a_customer_sees_and_downloads_only_its_own_invoices(world, db):
    _plan(db, world.a)
    _plan(db, world.b, price="99.00")
    issue.issue_due(db, DAY)
    [mine], [theirs] = _invoices(db, world, world.a), _invoices(db, world, world.b)
    mine_id, theirs_id, number = mine.id, theirs.id, mine.invoice_number
    db.rollback()

    client = _client(world, "a")
    body = client.get("/api/core/billing").get_json()
    assert [i["id"] for i in body["invoices"]] == [str(mine_id)]
    assert body["invoices"][0]["total"] == "287.50" and body["how_to_pay"] == "Pay 12-3456-7890123-00"
    assert body["plan"] == {
        "name": "Compliance",
        "price": "250.00",
        "period": "month",
        "next_invoice_on": "2027-02-28",
    }
    pdf = client.get(f"/api/core/billing/invoices/{mine_id}/pdf")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")
    assert f"{number}.pdf" in pdf.headers["Content-Disposition"] and "no-store" in pdf.headers["Cache-Control"]
    for other in (theirs_id, uuid4()):
        assert client.get(f"/api/core/billing/invoices/{other}/pdf").status_code == 404


def test_only_an_administrator_reaches_billing(world, db):
    _plan(db, world.a)
    issue.issue_due(db, DAY)
    [mine] = _invoices(db, world, world.a)
    mine_id = mine.id
    member = _client(world, "a", UserRole.MEMBER)
    assert member.get("/api/core/billing").status_code == 403
    assert member.get(f"/api/core/billing/invoices/{mine_id}/pdf").status_code == 403
    assert member.put("/api/core/billing/contact", json={"name": "", "email": ""}).status_code == 403


def test_statuses_and_order(world, db):
    _plan(db, world.a)
    issue.issue_due(db, date(2027, 3, 1))
    issue.issue_due(db, date(2027, 4, 1))
    first, second, third = _invoices(db, world, world.a)
    with tenant_scope(world.issuer):
        BizeInvoiceService(db).mark_paid(world.issuer, first.id, {"confirm": True, "paid_on": "2027-03-02"}, None)
    second.due_date, third.due_date = date(2027, 3, 20), date(2027, 4, 20)
    db.commit()
    shown = service.list_invoices(db, world.a, today=date(2027, 4, 2))
    assert [(i.number, i.status) for i in shown] == [
        ("BZE-0002", "overdue"),
        ("BZE-0003", "due"),
        ("BZE-0001", "paid"),
    ]
    with tenant_scope(world.issuer):
        BizeInvoiceService(db).void(world.issuer, second.id, None)
    assert [i.number for i in service.list_invoices(db, world.a)] == ["BZE-0003", "BZE-0001"]


def test_the_billing_contact_is_used_on_the_next_invoice(world, db):
    client = _client(world, "a")
    saved = client.put("/api/core/billing/contact", json={"name": "Sam", "email": "Accounts@Example.test"})
    assert saved.get_json() == {"contact": {"name": "Sam", "email": "accounts@example.test"}}
    assert client.put("/api/core/billing/contact", json={"name": "", "email": "nope"}).status_code == 400
    # Nothing but the contact can be set from the customer's side.
    sneaky = {"name": "", "email": "", "issuer_contact_id": str(uuid4())}
    assert client.put("/api/core/billing/contact", json=sneaky).status_code == 400
    db.rollback()
    _plan(db, world.a)
    issue.issue_due(db, DAY)
    [invoice] = _invoices(db, world, world.a)
    with tenant_scope(world.issuer):
        assert db.get(XeroContact, invoice.contact_id).email_address == "accounts@example.test"


def test_a_plan_needs_a_price_and_a_future_date(world, db):
    def plan(**kw):
        values = {"plan_name": "Compliance", "price": Decimal("10"), "period": "month", "next_invoice_on": DAY, **kw}
        return service.set_plan(db, world.a, today=DAY, **values)

    for bad in (
        {"price": None},
        {"plan_name": None},
        {"price": Decimal("0")},
        {"period": "week"},
        {"price": Decimal("1.005")},
        {"next_invoice_on": date(2027, 1, 30)},
    ):
        with pytest.raises(service.BillingError):
            plan(**bad)
        db.rollback()
    assert plan().billing_day == 31
    with unscoped():
        assert db.query(OrgBilling).filter(OrgBilling.org_id == world.b).count() == 0


@pytest.mark.parametrize("period", ["month", "year"])
@pytest.mark.parametrize("prepaid", [False, True])
def test_reactivation_between_worker_runs(world, db, monkeypatch, period, prepaid):
    from app.admin_site.operations import set_organisation_status

    _plan(db, world.a, period=period)
    if prepaid:
        assert len(issue.issue_due(db, DAY).issued) == 1
    due = service.get_billing(db, world.a).next_invoice_on
    set_organisation_status(db, world.a, OrganisationStatus.SUSPENDED, actor="test")
    back = DAY + timedelta(days=10)
    monkeypatch.setattr(service, "nz_today", lambda: back)
    set_organisation_status(db, world.a, OrganisationStatus.ACTIVE, actor="test")
    assert service.get_billing(db, world.a).next_invoice_on == max(due, back)
    # Running several days later must still start on the actual restart day.
    assert len(issue.issue_due(db, back + timedelta(days=3)).issued) == int(not prepaid)
    db.rollback()
    with unscoped():
        record = db.query(OrgBillingInvoice).filter_by(org_id=world.a).one()
        assert record.period_start == (DAY if prepaid else back)
    assert service.get_billing(db, world.a).next_invoice_on == (
        due if prepaid else issue.next_period(back, period, back.day)
    )
