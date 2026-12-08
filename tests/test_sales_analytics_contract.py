"""Sales analytics contract (spec .agents/specs/sales-analytics.md, design review A3).

Worked numbers for the rules the spec states and no other test pinned: month and day edges follow
the document date whatever the process timezone, only authorised and paid documents count, a
foreign-currency credit note is counted rather than subtracted, an amount that can't be told ex GST
is counted rather than guessed, the costing base currency decides what "foreign" means, and a
customer's months take off only that customer's credit notes.
"""

from __future__ import annotations

import time
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.features.costing.models import CostingSettings
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from tests import test_crm as crm_fixtures

db = crm_fixtures.db
org = crm_fixtures.org

D = Decimal


@pytest.fixture(autouse=True)
def cleanup_sales_rows(db, org):
    yield
    db.rollback()
    for model in (XeroCreditNote, XeroInvoice, XeroContact, CostingSettings):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _invoice(db, org, day, sub_total, tax, *, status="AUTHORISED", currency="NZD", total=None, contact=None):
    row = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="contract",
        invoice_type="ACCREC",
        status=status,
        date=day,
        currency_code=currency,
        sub_total=None if sub_total is None else D(str(sub_total)),
        total_tax=None if tax is None else D(str(tax)),
        total=D(str(total)) if total is not None else D(str(sub_total)) + D(str(tax or 0)),
        contact_id=contact.id if contact else None,
    )
    db.add(row)
    return row


def _credit(db, org, day, sub_total, tax, *, status="AUTHORISED", currency="NZD", xero_contact_id=None):
    db.add(
        XeroCreditNote(
            org_id=org.id,
            xero_credit_note_id=f"cn-{uuid4()}",
            xero_tenant_id="contract",
            xero_contact_id=xero_contact_id,
            status=status,
            date=day,
            total=D(str(sub_total)) + D(str(tax)),
            currency=currency,
            raw_fields={"sub_total": str(sub_total), "total_tax": str(tax)},
        )
    )


@pytest.fixture
def process_tz(monkeypatch):
    """Run the code under a given process timezone, restored afterwards."""

    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("tz", ["UTC", "Pacific/Auckland"])
def test_ac_s7_months_and_days_follow_the_document_date_in_any_process_timezone(db, org, process_tz, tz):
    """31 Oct is October and 1 Nov is November, whether the server runs in UTC or NZ time:
    Xero's document date is a calendar date and is never shifted through a timezone."""
    process_tz(tz)
    _invoice(db, org, date(2026, 10, 31), 100, 15)
    _invoice(db, org, date(2026, 11, 1), 40, 6)
    _credit(db, org, date(2026, 11, 1), 10, "1.50")
    db.commit()
    repo = XeroInvoiceRepository(db)

    months = repo.monthly_revenue_between(org.id, date(2026, 10, 1), date(2026, 12, 1))
    assert {month: total.as_json()["total"] for month, total in months.items()} == {
        "2026-10": "100.00",
        "2026-11": "30.00",
    }

    monthly, daily = repo.home_revenue(
        org.id, date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1), date(2026, 11, 1)
    )
    assert (monthly["2026-10"].revenue, monthly["2026-11"].revenue) == (D("100"), D("30"))
    # Home's month-to-date on 1 November is that one day, not 31 October.
    assert [(row["day"], row["total"]) for row in daily] == [("2026-11-01", "30.00")]


def test_ac_s5_only_authorised_and_paid_invoices_and_credit_notes_count(db, org):
    day = date(2026, 10, 8)
    _invoice(db, org, day, 100, 15)
    _invoice(db, org, day, 50, "7.50", status="PAID")
    for status in ("DRAFT", "SUBMITTED", "VOIDED", "DELETED"):
        _invoice(db, org, day, 9000, 0, status=status)
        _credit(db, org, day, 700, 0, status=status)
    _credit(db, org, day, 20, 3, status="PAID")
    db.commit()

    (row,) = XeroInvoiceRepository(db).monthly_sales_totals(org.id, months=1)

    assert (row["month"], row["total"], row["invoice_count"]) == ("2026-10", "130.00", 2)  # 100 + 50 - 20
    assert row["invoiced_inc_gst"] == "149.50"  # 115 + 57.50 - 23


def test_ac_s3_a_foreign_currency_credit_note_is_counted_not_subtracted(db, org):
    day = date(2026, 10, 8)
    _invoice(db, org, day, 100, 15)
    _credit(db, org, day, 50, "7.50", currency="AUD")
    db.commit()

    (row,) = XeroInvoiceRepository(db).monthly_sales_totals(org.id, months=1)

    assert (row["total"], row["not_converted"], row["invoice_count"]) == ("100.00", 1, 1)
    # The named inc-GST figure is Xero's totals as they stand, every currency: 115 - 57.50.
    assert row["invoiced_inc_gst"] == "57.50"


def test_ac_s2_revenue_that_cant_be_told_ex_gst_is_counted_not_guessed(db, org):
    day = date(2026, 10, 8)
    _invoice(db, org, day, None, 15, total=115)  # no sub-total: total less its tax, 100
    _invoice(db, org, day, None, None, total=230)  # neither: unknown, never 230
    db.commit()

    (row,) = XeroInvoiceRepository(db).monthly_sales_totals(org.id, months=1)

    assert (row["total"], row["ex_gst_unknown"], row["invoice_count"]) == ("100.00", 1, 2)
    assert row["invoiced_inc_gst"] == "345.00"


def test_ac_s4_the_costing_base_currency_decides_what_is_foreign(db, org):
    day = date(2026, 10, 8)
    db.add(CostingSettings(org_id=org.id, base_currency="aud"))
    _invoice(db, org, day, 100, 15)  # NZD
    _invoice(db, org, day, 40, 4, currency="AUD")
    db.commit()

    (row,) = XeroInvoiceRepository(db).monthly_sales_totals(org.id, months=1)

    assert (row["currency"], row["total"], row["not_converted"]) == ("AUD", "40.00", 1)


def test_ac_s9_a_customers_months_take_off_only_their_own_credit_notes(db, org):
    """A credit note comes off the customer its Xero ContactID names, in its own month. Another
    customer's credit, and one with no customer, come off the business's month only."""
    contact = XeroContact(org_id=org.id, xero_contact_id=f"c-{uuid4()}", xero_tenant_id="contract", name="Corner Store")
    other = XeroContact(org_id=org.id, xero_contact_id=f"c-{uuid4()}", xero_tenant_id="contract", name="Corner Store")
    db.add_all([contact, other])
    db.flush()
    day = date(2026, 10, 8)
    _invoice(db, org, day, 100, 15, contact=contact)
    _credit(db, org, day, 20, 3, xero_contact_id=contact.xero_contact_id)
    _credit(db, org, date(2026, 11, 2), 10, 1.5, xero_contact_id=contact.xero_contact_id)
    _credit(db, org, day, 7, 1.05, xero_contact_id=other.xero_contact_id)  # same name, another customer
    _credit(db, org, day, 5, 0.75)  # no customer
    db.commit()
    repo = XeroInvoiceRepository(db)

    months = repo.monthly_sales_totals_for_contact(contact.id, org.id)
    october_only = repo.monthly_sales_totals_for_contact(
        contact.id, org.id, start_date=date(2026, 10, 1), end_date=date(2026, 11, 1)
    )
    org_months = {row["month"]: row["total"] for row in repo.monthly_sales_totals(org.id, months=2)}

    assert [(row["month"], row["total"], row["invoice_count"]) for row in months] == [
        ("2026-10", "80.00", 1),
        ("2026-11", "-10.00", 0),
    ]
    assert [(row["month"], row["total"]) for row in october_only] == [("2026-10", "80.00")]
    assert org_months == {"2026-10": "68.00", "2026-11": "-10.00"}


def test_ac_s1_amounts_are_two_decimal_strings_rounded_half_up():
    from app.features.crm.services.sales_sources import money

    assert [money(D(v)) for v in ("0.005", "2.675", "-0.005", "100")] == ["0.01", "2.68", "-0.01", "100.00"]
