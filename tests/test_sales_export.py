"""Exporting biz-e invoices for an accountant (SALES-NX-EXPORT)."""

from __future__ import annotations

import csv
import io
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.user import UserRole
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import sales_export
from tests import test_sales_bize_credit_notes as credit_notes
from tests import test_sales_bize_invoices as invoices
from tests import test_sales_overlaps as overlaps
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft, _line

db = invoices.db
shop = credit_notes.shop
xero_calls = invoices.xero_calls

PREVIEW = "/api/crm/invoice-export"
FILE = "/api/crm/invoice-export/file"


def _days(start=0, end=0):
    today = sales_today()
    return {"from": (today - timedelta(days=start)).isoformat(), "to": (today - timedelta(days=end)).isoformat()}


def _approved(shop, lines=None, **fields):
    return overlaps._approve(shop, _draft(shop, lines, **fields)["id"])


def _preview(client, **days):
    resp = client.get(PREVIEW, query_string=days or _days())
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _rows(client, **days):
    resp = client.get(FILE, query_string=days or _days())
    assert resp.status_code == 200, resp.get_json()
    assert resp.headers["Cache-Control"] == "no-store"
    return list(csv.DictReader(io.StringIO(resp.get_json()["csv"].removeprefix("\ufeff"))))


def _sum(rows, column):
    return sum((Decimal(row[column]) for row in rows), Decimal("0"))


def test_the_file_adds_up_to_the_preview_with_credit_notes_taken_off(db, shop, xero_calls):
    # 7 at 1.115 rounds on the line: the file has to say what the invoice says.
    sold = _approved(shop, [_line(shop, unit_amount="10.00"), _line(shop, quantity=7, unit_amount="1.115")])
    note = credit_notes._credit(shop, sold, [credit_notes._credit_line(shop)])
    approved = credit_notes._approve(shop, note)

    found, rows = _preview(shop.client), _rows(shop.client)
    assert (found["invoices"], found["credit_notes"]) == (1, 1)
    [totals] = found["totals"]
    assert totals["currency"] == "NZD"
    for column, name in (("Amount excl GST", "excl_gst"), ("GST", "gst"), ("Amount incl GST", "incl_gst")):
        assert _sum(rows, column) == Decimal(totals[name])
    lines = [row for row in rows if row["Type"] == "Invoice"]
    assert _sum(lines, "Amount incl GST") == Decimal(str(sold["total"]))

    [credit] = [row for row in rows if row["Type"] == "Credit note"]
    assert credit["Credits invoice"] == sold["invoice_number"]
    assert credit["Number"] == approved["number"]
    assert (credit["Quantity"], credit["Unit price excl GST"]) == ("-1", "10.00")
    assert (credit["Amount excl GST"], credit["GST"], credit["Amount incl GST"]) == ("-10.00", "-1.50", "-11.50")
    assert lines[1]["Unit price excl GST"] == "1.115"
    assert lines[0]["Date"] == sales_today().strftime("%d/%m/%Y")
    assert xero_calls == []


def test_only_issued_biz_e_documents_in_the_dates_are_in_it(db, shop):
    today = sales_today()
    kept = _approved(shop, invoice_date=(today - timedelta(days=5)).isoformat())
    last = _approved(shop, invoice_date=(today - timedelta(days=3)).isoformat())
    _approved(shop, invoice_date=(today - timedelta(days=6)).isoformat())
    _approved(shop, invoice_date=(today - timedelta(days=2)).isoformat())
    void = _approved(shop, invoice_date=(today - timedelta(days=4)).isoformat())
    assert shop.client.post(f"/api/crm/invoices/{void['id']}/void").status_code == 200
    _draft(shop, invoice_date=(today - timedelta(days=4)).isoformat())
    from tests.test_sales_invoice_screens import _xero_invoice

    _xero_invoice(db, shop, invoice_number="INV-9", date=today - timedelta(days=4))

    days = _days(5, 3)
    found = _preview(shop.client, **days)
    assert (found["invoices"], found["drafts"], found["voided"]) == (2, 1, [void["invoice_number"]])
    assert [row["Number"] for row in _rows(shop.client, **days)] == [kept["invoice_number"], last["invoice_number"]]


def test_text_cannot_run_as_a_formula_and_macrons_survive(db, shop):
    shop.contact.name = '=HYPERLINK("https://x.test","Pay")'
    db.commit()
    _approved(shop, [_line(shop, description="+1 Kōwhai gin")], reference="@SUM(A1)")
    [row] = _rows(shop.client)
    assert row["Customer"] == '\'=HYPERLINK("https://x.test","Pay")'
    assert (row["Description"], row["Reference"]) == ("'+1 Kōwhai gin", "'@SUM(A1)")


@pytest.mark.parametrize("value", ["=1", "+1", "-1", "@a", "\t=1", "\r=1", "  =1", "\n=1"])
def test_every_way_a_formula_can_start_is_guarded(value):
    assert sales_export._text(value) == f"'{value}"


@pytest.mark.parametrize(
    ("value", "places", "shown"),
    [("12345678901234.5678", 2, "12345678901234.5678"), ("3.0000", 0, "3"), ("100", 0, "100"), ("-0.5000", 2, "-0.50")],
)
def test_amounts_are_exact(value, places, shown):
    assert sales_export._number(Decimal(value), places) == shown


def test_no_contact_details_or_ids_are_in_the_file(db, shop):
    shop.contact.email_address = "private@example.test"
    db.commit()
    sold = _approved(shop)
    text = shop.client.get(FILE, query_string=_days()).get_json()["csv"]
    assert text.startswith("\ufeff"), "Excel needs the mark to read macrons"
    assert sold["invoice_number"] in text
    for hidden in ("private@example.test", sold["id"], str(shop.contact.id), str(shop.org_id)):
        assert hidden not in text


def test_another_business_gets_none_of_it(db, shop):
    _approved(shop)
    other = OrganisationFactory()
    db.commit()
    client = user_client(db, shop.app, other)
    assert _preview(client)["invoices"] == 0
    assert _rows(client) == []
    # Outside a request the app's own tenant filter is off: the export has to scope itself.
    export = sales_export.SalesExportService(db).build(other.id, sales_today(), sales_today())
    assert (export.rows, export.invoices, export.totals) == ([], 0, {})


@pytest.mark.parametrize(
    ("role", "status"),
    [(UserRole.SALES, 200), (UserRole.AUDITOR, 200), (UserRole.PRODUCTION, 403), (UserRole.COMPLIANCE, 403)],
)
def test_whoever_may_see_invoices_may_export_them(db, shop, role, status):
    client = user_client(db, shop.app, shop.org, role)
    assert client.get(PREVIEW, query_string=_days()).status_code == status
    assert client.get(FILE, query_string=_days()).status_code == status


def test_a_download_is_recorded_and_a_preview_is_not(db, shop):
    _approved(shop)

    def recorded():
        db.expire_all()
        return db.query(AuditLog).filter_by(org_id=shop.org_id, action="sales_export_downloaded").all()

    _preview(shop.client)
    assert recorded() == []
    _rows(shop.client)
    [entry] = recorded()
    assert entry.user_id is not None
    assert entry.meta_data == {**_days(), "invoices": 1, "credit_notes": 0, "in_xero": 0, "maybe_in_xero": 0}


@pytest.mark.parametrize("days", [{}, {"from": "2026-01-01"}, {"from": "x", "to": "y"}, _days(0, 1)])
def test_dates_that_make_no_sense_are_refused(shop, days):
    for url in (PREVIEW, FILE):
        resp = shop.client.get(url, query_string=days)
        assert resp.status_code == 400
        assert resp.get_json()["error"]


def test_too_much_for_one_file_is_refused_not_cut_short(db, shop, monkeypatch):
    _approved(shop, [_line(shop, quantity=1), _line(shop, quantity=2)])
    monkeypatch.setattr(sales_export, "MAX_LINES", 1)
    resp = shop.client.get(FILE, query_string=_days())
    assert resp.status_code == 400
    assert "shorter period" in resp.get_json()["error"]


# --- the same sale in Xero ----------------------------------------------------------------------

xero = overlaps.xero
sold = overlaps.sold
imported = overlaps.imported


def test_a_sale_xero_may_have_is_marked_until_somebody_decides(db, shop, imported):
    number = imported.bize["invoice_number"]
    found = _preview(shop.client)
    assert (found["maybe_in_xero"], found["in_xero"]) == ([number], [])
    [row] = _rows(shop.client)
    assert (row["Number"], row["Already in Xero?"], row["Xero number"]) == (number, "Maybe: check", "INV-7")

    [pair] = overlaps._pairs(shop)["items"]
    assert overlaps._decide(shop, pair["id"], True).status_code == 200
    found = _preview(shop.client)
    assert (found["maybe_in_xero"], found["in_xero"]) == ([], [number])
    assert _rows(shop.client)[0]["Already in Xero?"] == "Yes"

    assert overlaps._decide(shop, pair["id"], False).status_code == 200
    found = _preview(shop.client)
    assert (found["maybe_in_xero"], found["in_xero"]) == ([], [])
    assert _rows(shop.client)[0]["Already in Xero?"] == ""
