"""BILLING-INVOICES: staff set the plan on the admin site; the background worker makes the invoices."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from click.testing import CliRunner

from app.core.db import SessionLocal
from app.core.security.tenant_scope import unscoped
from app.features.billing import issue, service
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.xero_sync.services.settings import XeroSyncSettings
from app.features.xero_sync.services.worker import XeroSyncWorker
from tests.billing.test_issue import DAY, _invoices, _plan, world  # noqa: F401 -- fixture
from tests.test_admin_site import _app, _browser, _signed_in

# ruff: noqa: F811


@pytest.fixture
def staff(world):
    browser = _browser(_app())
    _signed_in(browser)
    return browser


def _save(staff, org_id, **changes):
    form = {"plan_name": "Compliance (NZ Alcohol)", "price": "250.00", "period": "month", "next_invoice_on": ""}
    return staff.post(f"/organisations/{org_id}/billing", data={**form, **changes})


def test_staff_put_a_customer_on_a_plan(world, db, staff):
    page = staff.get(f"/organisations/{world.a}")
    assert b'value="250.00"' in page.data and b"made automatically on the next invoice date" in page.data
    saved = _save(staff, world.a, next_invoice_on="2099-03-31")
    assert saved.status_code == 200 and b"next invoice is on 31 March 2099" in saved.data
    row = service.get_billing(db, world.a)
    assert (row.plan_name, row.price, row.billing_day) == ("Compliance (NZ Alcohol)", Decimal("250.00"), 31)
    assert b"not invoiced automatically" in _save(staff, world.a).data


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"price": "lots"}, b"Enter the price as a number"),
        ({"price": "NaN"}, b"Enter the price as a number"),
        ({"price": "-1"}, b"Enter a price in dollars and cents"),
        ({"next_invoice_on": "31/03/2099"}, b"Enter a valid date"),
        ({"next_invoice_on": "2020-01-01"}, b"be in the past"),
        ({"next_invoice_on": "2099-01-01", "plan_name": ""}, b"Choose a plan and a price"),
    ],
)
def test_a_bad_form_says_why_and_changes_nothing(world, db, staff, changes, message):
    refused = _save(staff, world.a, **changes)
    assert refused.status_code == 400 and message in refused.data
    row = service.get_billing(db, world.a)
    assert row is None or row.plan_name is None


def test_bize_itself_is_not_billed(world, db, staff):
    assert _save(staff, world.issuer).status_code == 400
    assert b"billing-heading" not in staff.get(f"/organisations/{world.issuer}").data


def test_staff_are_told_when_invoices_cannot_be_made(world, db, staff, monkeypatch):
    with unscoped():
        db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == world.issuer).update({"legal_name": None})
    db.commit()
    assert b"fill in the invoice details" in staff.get(f"/organisations/{world.a}").data
    monkeypatch.setattr(service, "issuer_org_id", lambda: None)
    assert b"switched off" in staff.get(f"/organisations/{world.a}").data


@pytest.mark.parametrize("sync_on", [True, False])
def test_the_worker_makes_invoices_whether_or_not_xero_sync_is_on(world, db, monkeypatch, sync_on):
    _plan(db, world.a)
    db.rollback()
    monkeypatch.setattr(issue, "nz_today", lambda: DAY)
    worker = XeroSyncWorker(settings=XeroSyncSettings(enabled=sync_on))
    looks = []
    monkeypatch.setattr(worker, "tick", lambda **kw: (looks.append(1), worker.stop() if len(looks) == 2 else None)[1])
    monkeypatch.setattr("app.features.xero_sync.services.worker.POLL_EVERY", 0)
    worker.serve_forever()
    assert len(looks) == 2 and len(_invoices(db, world, world.a)) == 1


def test_a_billing_fault_never_stops_the_worker(world, monkeypatch):
    def broken(_db):
        raise RuntimeError("database away")

    monkeypatch.setattr(issue, "issue_due", broken)
    XeroSyncWorker(settings=XeroSyncSettings(enabled=False)).issue_customer_invoices()


def test_the_command_reports_what_it_did(world, db, monkeypatch):
    from app.cli.maintenance import issue_customer_invoices

    _plan(db, world.a)
    db.rollback()
    monkeypatch.setattr(issue, "nz_today", lambda: DAY)
    monkeypatch.setattr("app.cli.maintenance.db_session", SessionLocal)
    result = CliRunner().invoke(issue_customer_invoices)
    assert result.exit_code == 0 and "issued 1 invoice(s), failed for 0" in result.output
    monkeypatch.setattr(service, "issuer_org_id", lambda: None)
    assert CliRunner().invoke(issue_customer_invoices).exit_code == 1


def test_the_periods_do_not_overlap(world, db):
    from app.features.billing.models import OrgBillingInvoice

    _plan(db, world.a)
    issue.issue_due(db, date(2027, 3, 31))
    with unscoped():
        rows = (
            db.query(OrgBillingInvoice)
            .filter(OrgBillingInvoice.org_id == world.a)
            .order_by(OrgBillingInvoice.period_start)
            .all()
        )
    assert [(r.period_start, r.period_end) for r in rows] == [
        (date(2027, 1, 31), date(2027, 2, 27)),
        (date(2027, 2, 28), date(2027, 3, 30)),
        (date(2027, 3, 31), date(2027, 4, 29)),
    ]


def test_staff_see_when_a_date_passed_with_no_invoice(world, db, staff):
    _plan(db, world.a)
    row = service.locked_billing(db, world.a)
    row.next_invoice_on = date(2020, 1, 31)
    db.commit()
    assert b"No invoice was made on 31 January 2020" in staff.get(f"/organisations/{world.a}").data
    row.next_invoice_on = service.nz_today()  # today's run may still be to come
    db.commit()
    assert b"No invoice was made" not in staff.get(f"/organisations/{world.a}").data
