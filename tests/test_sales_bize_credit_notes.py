"""Credit notes issued in biz-e against biz-e invoices (spec .agents/specs/sales_without_xero.md,
"Credit notes", SALES-NX-CREDITS, AC13).

Every request goes through the real routes and access policy; stock moves only through the real
customer-returns path. A Xero API client is never built here: any attempt fails the test.
"""

from __future__ import annotations

import importlib
import threading
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session, engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import bize_invoices
from app.features.crm.services.bize_credit_notes import BizeCreditNoteService
from tests import test_sales_bize_invoices as invoices
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import PRODUCT, _draft, _line, _stock

D = Decimal
db = invoices.db
xero_calls = invoices.xero_calls


def drop_credit_notes(db, org_id):
    db.rollback()
    db.query(SalesReturn).filter(SalesReturn.org_id == org_id).delete(synchronize_session=False)
    db.query(XeroCreditNoteLine).filter(XeroCreditNoteLine.org_id == org_id).delete(synchronize_session=False)
    db.query(XeroCreditNote).filter(XeroCreditNote.org_id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def shop(db, flask_app, xero_calls):  # noqa: F811
    """The invoices suite's shop (no Xero, a biz-e customer, batches of 5 and 20 gin), with its credit
    notes cleared before the org is."""
    generator = invoices.shop.__wrapped__(db, flask_app, xero_calls)
    value = next(generator)
    yield value
    drop_credit_notes(db, value.org_id)
    next(generator, None)


def _sold(shop, quantity=3, unit_amount="10.00", **fields):
    """An approved biz-e invoice: ``quantity`` gin at ``unit_amount`` + GST, from the oldest batch."""
    invoice = _draft(shop, lines=[_line(shop, quantity=quantity, unit_amount=unit_amount)], **fields)
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def _credit_line(shop, quantity=1, unit_amount="10.00", **extra):
    return {"product_mapping_id": str(shop.mapping.id), "quantity": quantity, "unit_amount": unit_amount, **extra}


def _credit(shop, invoice, lines=None, client=None, status=201, **fields):
    resp = (client or shop.client).post(
        f"/api/crm/invoices/{invoice['id']}/credit-notes", json={"line_items": lines or [_credit_line(shop)], **fields}
    )
    assert resp.status_code == status, resp.get_json()
    return resp.get_json().get("credit_note", resp.get_json())


def _approve(shop, note, client=None, status=200):
    resp = (client or shop.client).post(f"/api/crm/credit-notes/{note['id']}/approve")
    assert resp.status_code == status, resp.get_json()
    return resp.get_json().get("credit_note", resp.get_json())


def _invoice(shop, invoice):
    return shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]


def _month_revenue(shop) -> str | None:
    month = sales_today().strftime("%Y-%m")
    rows = shop.client.get("/api/crm/analytics/monthly-sales?months=2").get_json()["monthly_sales"]
    return next((r["total"] for r in rows if r["month"] == month), None)


def _pending(shop):
    return shop.client.get("/api/crm/returns/pending").get_json()["items"]


# --- AC13 ---------------------------------------------------------------------------------------


def test_ac13_a_credit_note_takes_its_ex_gst_off_revenue_and_its_goods_come_back_once(db, shop, xero_calls):
    invoice = _sold(shop, quantity=3)  # 3 x 10.00 + GST = 34.50; takes 3 from batch 1
    assert _stock(db, shop) == [D("2"), D("20")]
    assert _month_revenue(shop) == "30.00"

    draft = _credit(shop, invoice, lines=[_credit_line(shop, quantity=1)])
    assert (draft["status"], draft["source"], draft["number"]) == ("DRAFT", "bize", None)
    assert draft["xero_credit_note_id"] == f"bize:{draft['id']}"
    assert (draft["sub_total"], draft["total_tax"], draft["total"]) == (10.0, 1.5, 11.5)
    assert draft["line_items"][0]["tax_type"] == "GST15", "a product credits at the GST it was sold at"
    assert _month_revenue(shop) == "30.00", "a draft counts nowhere"
    assert _pending(shop) == []

    note = _approve(shop, draft)
    assert (note["status"], note["number"]) == ("AUTHORISED", "CN-0001")
    assert _stock(db, shop) == [D("2"), D("20")], "approving a credit note moves no stock"

    # Money: the ex-GST 10.00 comes off this month, the product and the customer.
    assert _month_revenue(shop) == "20.00"
    today = sales_today()
    window = f"start_date={today.replace(day=1).isoformat()}&end_date={today.isoformat()}"
    rankings = shop.client.get(f"/api/crm/analytics/rankings?entity=products&{window}").get_json()
    assert rankings["revenue"]["total"] == "20.00"
    assert [(p["description"], p["total_revenue"]) for p in rankings["rankings"]] == [(PRODUCT, 20.0)], (
        "the credit comes off the product the biz-e line names, never matched by its words"
    )
    repo = XeroInvoiceRepository(db)
    assert [(c["contact_id"], c["total"]) for c in repo.customer_sales_breakdown(shop.org_id)] == [
        (str(shop.contact.id), 20.0)
    ]
    month = repo.monthly_sales_totals_for_contact(shop.contact.id, shop.org_id)
    assert [(m["month"], m["total"]) for m in month] == [(today.strftime("%Y-%m"), "20.00")]
    basis = repo.revenue_basis(shop.org_id)
    assert (basis["total"], basis["without_customer"]["total"]) == ("20.00", "0.00")
    # The Sales overview reads the same figures from its own query: the credit still has its customer.
    assert repo.monthly_revenue_and_basis(shop.org_id)[1] == basis
    by_customer = repo.customer_product_breakdown(shop.org_id)
    assert [(r["contact_id"], r["total_revenue"]) for r in by_customer] == [(str(shop.contact.id), 20.0)]
    assert _invoice(shop, invoice)["amount_due"] == 23.0, "the credit comes off what is owed"

    # Goods: the credited unit waits in pending returns, and comes back through the returns path once.
    pending = _pending(shop)
    assert [(p["credit_note_number"], p["product_name"], p["quantity"], p["needs_customer"]) for p in pending] == [
        ("CN-0001", PRODUCT, "1.0000", False)
    ]
    body = {"credit_note_line_id": pending[0]["line_id"], "condition": "resaleable", "quantity": 1}
    resp = shop.client.post("/api/crm/returns", json=body)
    assert resp.status_code == 201, resp.get_json()
    returned = resp.get_json()["return"]
    assert returned["contact_id"] == str(shop.contact.id), "the customer is the invoice's, by identity"
    assert _stock(db, shop) == [D("3"), D("20")], "back on the batch it was sold from"
    assert _pending(shop) == []
    again = shop.client.post("/api/crm/returns", json=body)
    assert again.status_code == 400, again.get_json()
    assert _stock(db, shop) == [D("3"), D("20")], "a credited unit comes back once"

    events = {
        e.event_type
        for e in db.query(EntityEvent).filter(
            EntityEvent.org_id == shop.org_id, EntityEvent.entity_type == "crm_credit_note"
        )
    }
    assert {"crm_credit_note.created", "crm_credit_note.approved"} <= events
    assert xero_calls == []


def test_an_amount_only_credit_is_revenue_only_and_never_a_return(db, shop):
    invoice = _sold(shop, quantity=3)
    note = _approve(
        shop, _credit(shop, invoice, lines=[{"description": "Price adjustment", "quantity": 1, "unit_amount": "5"}])
    )
    assert (note["total"], note["line_items"][0]["product_mapping_id"]) == (5.75, None)
    assert _month_revenue(shop) == "25.00"
    assert _pending(shop) == []
    assert _stock(db, shop) == [D("2"), D("20")]


def test_a_voided_credit_note_stops_counting_and_leaves_pending_returns(db, shop):
    invoice = _sold(shop, quantity=3)
    note = _approve(shop, _credit(shop, invoice))
    assert _month_revenue(shop) == "20.00" and len(_pending(shop)) == 1

    resp = shop.client.post(f"/api/crm/credit-notes/{note['id']}/void")
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["credit_note"]["status"] == "VOIDED"
    assert _month_revenue(shop) == "30.00"
    assert _pending(shop) == []
    assert _invoice(shop, invoice)["amount_due"] == 34.5
    assert shop.client.post(f"/api/crm/credit-notes/{note['id']}/void").status_code == 409


# --- the limits (G7) ----------------------------------------------------------------------------


def test_credit_is_capped_at_the_invoice_total_less_earlier_credits(db, shop):
    invoice = _sold(shop, quantity=3)  # 34.50
    too_much = _credit(shop, invoice, lines=[{"description": "x", "quantity": 1, "unit_amount": "30.01"}], status=400)
    assert "34.50 is left" in too_much["error"]

    first = _approve(shop, _credit(shop, invoice, lines=[{"description": "x", "quantity": 1, "unit_amount": "20"}]))
    assert first["total"] == 23.0
    over = _credit(shop, invoice, lines=[{"description": "x", "quantity": 1, "unit_amount": "10.01"}], status=400)
    assert "11.50 is left" in over["error"]
    rest = _approve(shop, _credit(shop, invoice, lines=[{"description": "x", "quantity": 1, "unit_amount": "10"}]))
    assert rest["number"] == "CN-0002"
    assert _invoice(shop, invoice)["amount_due"] == 0.0
    _credit(shop, invoice, lines=[{"description": "x", "quantity": 1, "unit_amount": "0.01"}], status=400)

    # A void gives the credit back.
    assert shop.client.post(f"/api/crm/credit-notes/{first['id']}/void").status_code == 200
    _credit(shop, invoice, lines=[{"description": "x", "quantity": 1, "unit_amount": "20"}])


@pytest.mark.parametrize("price", ["34.78", "10.10", "26.05", "39.10", "0.10"])
def test_crediting_one_unit_at_a_time_adds_up_to_the_invoice(db, shop, price):
    """3 at 34.78 is 119.99 with GST but one is 40.00, so the third credit used to be refused by a cent."""
    invoice = _sold(shop, quantity=3, unit_amount=price)
    notes = [_approve(shop, _credit(shop, invoice, [_credit_line(shop, unit_amount=price)])) for _ in range(3)]
    assert sum(D(str(n["total"])) for n in notes) == D(str(invoice["total"]))
    for part in ("line_amount", "tax_amount"):
        credited = sum(D(str(n["line_items"][0][part])) for n in notes)
        assert credited == D(str(invoice["line_items"][0][part])), part
    assert _invoice(shop, invoice)["amount_due"] == 0

    # Voiding one in the middle and crediting that unit again still adds up.
    resp = shop.client.post(f"/api/crm/credit-notes/{notes[1]['id']}/void")
    assert resp.status_code == 200, resp.get_json()
    _approve(shop, _credit(shop, invoice, [_credit_line(shop, unit_amount=price)]))
    assert _invoice(shop, invoice)["amount_due"] == 0


def test_prices_under_a_cent_credit_a_unit_at_a_time_without_running_out(db, shop):
    """Each unit rounds up from 0.055 to 0.06: the fourth would take the total past the invoice's."""
    invoice = _sold(shop, quantity=5, unit_amount="0.055")
    notes = [_approve(shop, _credit(shop, invoice, [_credit_line(shop, unit_amount="0.055")])) for _ in range(5)]
    assert sum(D(str(n["total"])) for n in notes) == D(str(invoice["total"]))


def test_a_line_with_no_product_and_lines_on_one_note_add_up_too(db, shop):
    freight = {"description": "Freight", "quantity": 3, "unit_amount": "34.78"}
    draft = _draft(shop, lines=[freight])
    invoice = shop.client.post(f"/api/crm/invoices/{draft['id']}/approve").get_json()["invoice"]
    one = {**freight, "quantity": 1}
    _approve(shop, _credit(shop, invoice, [one]))
    last = _approve(shop, _credit(shop, invoice, [one, one]))
    assert D(str(last["total"])) == D(str(invoice["total"])) - D("40.00")
    assert _invoice(shop, invoice)["amount_due"] == 0


def test_a_draft_is_worked_out_again_as_it_is_approved_and_the_amount_must_be_the_one_shown(db, shop):
    """Two drafts of 40.00 on a paid invoice: approving one leaves the other a cent less than it said."""
    invoice = _sold(shop, quantity=3, unit_amount="34.78")
    paid = shop.client.post(f"/api/crm/invoices/{invoice['id']}/mark-paid", json={"confirm": True})
    assert paid.status_code == 200
    first, second = (_credit(shop, invoice, [_credit_line(shop, unit_amount="34.78")]) for _ in range(2))
    assert [first["total"], second["total"]] == [40, 40]
    _approve(shop, first)
    url = f"/api/crm/credit-notes/{second['id']}/approve"
    assert shop.client.post(url, json={"shown": {"amount": 40}}).status_code == 409
    approved = shop.client.post(url, json={"shown": {"amount": 39.99}})
    assert approved.status_code == 200, approved.get_json()
    assert approved.get_json()["credit_note"]["total"] == 39.99


def test_two_drafts_that_each_fit_cannot_both_be_approved(db, shop):
    invoice = _sold(shop, quantity=3)  # 34.50
    one = _credit(shop, invoice, lines=[{"description": "a", "quantity": 1, "unit_amount": "20"}])
    two = _credit(shop, invoice, lines=[{"description": "b", "quantity": 1, "unit_amount": "20"}])
    _approve(shop, one)
    refused = _approve(shop, two, status=400)
    assert "11.50 is left" in refused["error"]
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    db.refresh(settings)
    assert settings.next_credit_note_number == 2, "a refused approval uses no number"


def test_a_product_is_credited_for_no_more_than_the_invoice_sold_of_it(db, shop):
    from app.features.crm.models.product_mapping import ProductMapping

    invoice = _sold(shop, quantity=3)
    assert (
        "only 3 more"
        in _credit(shop, invoice, lines=[_credit_line(shop, quantity=4, unit_amount="1")], status=400)["error"]
    )
    _approve(shop, _credit(shop, invoice, lines=[_credit_line(shop, quantity=2, unit_amount="1")]))
    refused = _credit(shop, invoice, lines=[_credit_line(shop, quantity=2, unit_amount="1")], status=400)
    assert "only 1 more" in refused["error"]

    other = ProductMapping(
        org_id=shop.org_id, biz_e_product_name="Vodka", xero_description_pattern="V", match_type="exact"
    )
    db.add(other)
    db.commit()
    off_invoice = {"product_mapping_id": str(other.id), "quantity": 1, "unit_amount": "1"}
    assert "isn't on the invoice" in _credit(shop, invoice, lines=[off_invoice], status=400)["error"]


def test_lines_validate(shop):
    invoice = _sold(shop)
    for line in (
        {"description": "x", "quantity": 0, "unit_amount": "1"},
        {"description": "x", "quantity": 1, "unit_amount": "-1"},
        {"description": "x", "quantity": 1, "unit_amount": "1.00001"},
        {"description": "x", "quantity": 1, "unit_amount": "1", "gst": "yes"},
        {"quantity": 1, "unit_amount": "1"},
        {"description": "x", "quantity": 1, "unit_amount": "0"},  # credits nothing
    ):
        _credit(shop, invoice, lines=[line], status=400)
    empty = shop.client.post(f"/api/crm/invoices/{invoice['id']}/credit-notes", json={"line_items": []})
    assert empty.status_code == 400
    before = _credit(shop, invoice, date=(sales_today().replace(year=sales_today().year - 1)).isoformat(), status=400)
    assert "before the invoice" in before["error"]


# --- lifecycle and the invoice ------------------------------------------------------------------


def test_only_an_approved_or_paid_biz_e_invoice_can_be_credited(db, shop):
    draft = _draft(shop)
    assert _credit(shop, draft, status=409)["error"] == "Only an approved or paid invoice can be credited"
    paid = _sold(shop, quantity=1)
    assert shop.client.post(f"/api/crm/invoices/{paid['id']}/mark-paid", json={"confirm": True}).status_code == 200
    note = _approve(shop, _credit(shop, paid))
    assert note["status"] == "AUTHORISED"
    assert _invoice(shop, paid)["amount_due"] == 0.0, "a paid invoice stays settled"
    assert shop.client.post(f"/api/crm/credit-notes/{note['id']}/void").status_code == 409, "paid is read-only"

    voided = _sold(shop, quantity=1)
    assert shop.client.post(f"/api/crm/invoices/{voided['id']}/void").status_code == 200
    _credit(shop, voided, status=409)

    xero_id = uuid4()
    db.add(
        XeroInvoice(
            id=xero_id,
            org_id=shop.org_id,
            source="xero",
            xero_invoice_id=str(uuid4()),
            xero_tenant_id="tenant",
            invoice_type="ACCREC",
            status="AUTHORISED",
            total=10,
        )
    )
    db.commit()
    assert "managed in Xero" in _credit(shop, {"id": str(xero_id)}, status=409)["error"]
    db.query(XeroInvoice).filter(XeroInvoice.id == xero_id).delete()
    db.commit()


def test_drafts_edit_and_delete_and_approved_notes_do_neither(db, shop):
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice)
    edited = shop.client.patch(
        f"/api/crm/credit-notes/{draft['id']}",
        json={"reference": "Broken bottle", "line_items": [_credit_line(shop, quantity=2, unit_amount="10")]},
    )
    assert edited.status_code == 200, edited.get_json()
    body = edited.get_json()["credit_note"]
    assert (body["reference"], body["total"], body["line_items"][0]["quantity"]) == ("Broken bottle", 23.0, 2.0)
    assert len(body["line_items"]) == 1

    listed = shop.client.get(f"/api/crm/invoices/{invoice['id']}/credit-notes").get_json()["credit_notes"]
    assert [n["id"] for n in listed] == [draft["id"]]

    spare = _credit(shop, invoice)
    assert shop.client.delete(f"/api/crm/credit-notes/{spare['id']}").status_code == 200
    assert shop.client.get(f"/api/crm/credit-notes/{spare['id']}").status_code == 404

    _approve(shop, draft)
    assert _approve(shop, draft, status=409)["error"] == "This credit note is already approved"
    assert shop.client.patch(f"/api/crm/credit-notes/{draft['id']}", json={"reference": "x"}).status_code == 409
    assert shop.client.delete(f"/api/crm/credit-notes/{draft['id']}").status_code == 409


def test_an_edit_from_an_old_page_is_refused_and_changes_nothing(shop):
    """EDIT-FORMS-CREDIT-NOTES: any change to the draft since the page opened it stops the save, as on an invoice."""
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice, reference="First")
    url, old = f"/api/crm/credit-notes/{draft['id']}", {"updated_at": draft["updated_at"], "gst_registered": True}
    saved = shop.client.patch(url, json={"line_items": [_credit_line(shop, quantity=3)], "seen": old})
    assert saved.status_code == 200 and saved.get_json()["credit_note"]["total"] == 34.5
    before = shop.client.get(url).get_json()

    for body in ({"line_items": [_credit_line(shop, quantity=2)]}, {"reference": "Second"}):
        refused = shop.client.patch(url, json={**body, "seen": old})
        assert refused.status_code == 409
        assert refused.get_json() == {
            "error": "Someone changed this credit note while you had it open. Nothing was saved.",
            "code": "changed_elsewhere",
        }
    assert shop.client.get(url).get_json() == before

    now = {**old, "updated_at": before["credit_note"]["updated_at"]}
    assert shop.client.patch(url, json={"reference": "x", "seen": {**now, "gst_registered": False}}).status_code == 409
    assert shop.client.patch(url, json={"reference": "x", "seen": {"total": 1}}).status_code == 400
    again = shop.client.patch(url, json={"reference": "Second", "seen": now})
    assert again.status_code == 200 and again.get_json()["credit_note"]["total"] == 34.5, "the lines are left alone"


def test_saving_only_the_reference_still_checks_what_can_be_credited(db, shop):
    """Codex on !1097: the page sends only what changed, and another note was approved since it opened."""
    invoice = _sold(shop, quantity=3)  # 34.50
    one, two = (_credit(shop, invoice, lines=[_credit_line(shop, quantity=2)]) for _ in range(2))
    _approve(shop, one)
    url = f"/api/crm/credit-notes/{two['id']}"
    before = shop.client.get(url).get_json()
    seen = {"updated_at": two["updated_at"], "gst_registered": True}
    refused = shop.client.patch(url, json={"reference": "Late", "seen": seen})
    assert refused.status_code == 400 and "11.50 is left" in refused.get_json()["error"], refused.get_json()
    assert shop.client.get(url).get_json() == before
    # With room for it, the reference is saved and the lines are the same rows.
    fewer = shop.client.patch(url, json={"line_items": [_credit_line(shop, quantity=1)], "seen": seen})
    lines = fewer.get_json()["credit_note"]["line_items"]
    saved = shop.client.patch(url, json={"reference": "Late"}).get_json()["credit_note"]
    assert (saved["reference"], saved["line_items"]) == ("Late", lines)


def test_an_old_page_is_told_when_the_draft_was_approved_since(shop):
    draft = _credit(shop, _sold(shop, quantity=3))
    _approve(shop, draft)
    refused = shop.client.patch(
        f"/api/crm/credit-notes/{draft['id']}", json={"reference": "x", "seen": {"updated_at": draft["updated_at"]}}
    )
    assert (refused.status_code, refused.get_json()["code"]) == (409, "changed_elsewhere")


def test_a_save_and_a_read_give_the_same_moment_where_the_database_is_on_nz_time(db, shop):
    """The page compares ``updated_at`` as text, and production's database runs in NZ time."""

    def nz_time(connection):
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'Pacific/Auckland'")

    invoice = _sold(shop, quantity=3)
    event.listen(engine, "begin", nz_time)
    try:
        saved = _credit(shop, invoice)
        url = f"/api/crm/credit-notes/{saved['id']}"
        assert saved["updated_at"] == shop.client.get(url).get_json()["credit_note"]["updated_at"]
        edited = shop.client.patch(url, json={"reference": "x"}).get_json()["credit_note"]
        assert edited["updated_at"] == shop.client.get(url).get_json()["credit_note"]["updated_at"]
        resp = shop.client.post(f"{url}/approve", json={"shown": {"updated_at": edited["updated_at"]}})
        assert resp.status_code == 200, resp.get_json()
    finally:
        event.remove(engine, "begin", nz_time)


def test_approving_is_refused_when_what_was_shown_has_changed(db, shop):
    """The question was built from the draft and invoice as they were; under the locks they must still be."""
    invoice = _sold(shop, quantity=3)  # 34.50
    note = _credit(shop, invoice)
    url = f"/api/crm/credit-notes/{note['id']}"

    def shown(**changes):
        now = _invoice(shop, invoice)
        listed = shop.client.get(url).get_json()["credit_note"]
        return {
            "updated_at": listed["updated_at"],
            "invoice_status": now["status"],
            "amount_due": now["amount_due"],
            "gst_registered": True,
            **changes,
        }

    def approve(sent, status):
        resp = shop.client.post(f"{url}/approve", json={"shown": sent})
        assert resp.status_code == status, resp.get_json()
        return resp.get_json()

    before = shown()
    edited = shop.client.patch(url, json={"line_items": [_credit_line(shop, quantity=3)]})
    assert edited.status_code == 200
    assert "changed while you were looking" in approve(before, 409)["error"]

    unpaid = shown()
    paid = shop.client.post(f"/api/crm/invoices/{invoice['id']}/mark-paid", json={"confirm": True})
    assert paid.status_code == 200
    approve(unpaid, 409)
    for wrong in ({"amount_due": 1}, {"gst_registered": False}, {"updated_at": None}, {"invoice_status": "AUTHORISED"}):
        approve(shown(**wrong), 409)
    approve({"total": 1}, 400)
    approve("yes", 400)
    left = shop.client.get(url).get_json()["credit_note"]
    assert (left["status"], left["number"]) == ("DRAFT", None), "nothing was approved and no number used"
    assert approve(shown(), 200)["credit_note"]["number"] == "CN-0001"


def test_numbering_is_its_own_gapless_sequence_and_locks_once_used(db, shop):
    first = _sold(shop, quantity=1)
    second = _sold(shop, quantity=1)
    assert (first["invoice_number"], second["invoice_number"]) == ("BZ-0001", "BZ-0002")
    put = shop.client.put("/api/crm/invoice-settings", json={"credit_note_prefix": "CR-", "next_credit_note_number": 7})
    assert put.status_code == 200, put.get_json()
    assert put.get_json()["settings"]["next_credit_note"] == "CR-0007"
    numbers = [
        _approve(shop, _credit(shop, inv, lines=[_credit_line(shop, unit_amount="1")]))["number"]
        for inv in (first, second)
    ]
    assert numbers == ["CR-0007", "CR-0008"]
    locked = shop.client.put("/api/crm/invoice-settings", json={"credit_note_prefix": "CN-"})
    assert locked.status_code == 409
    assert shop.client.put("/api/crm/invoice-settings", json={"credit_note_prefix": "CR-"}).status_code == 200
    assert shop.client.put("/api/crm/invoice-settings", json={"next_credit_note_number": 0}).status_code == 409
    assert _sold(shop, quantity=1)["invoice_number"] == "BZ-0003", "invoices keep their own sequence"


def test_concurrent_approvals_never_share_a_number_and_never_pass_the_limit(db, shop):
    invoice = _sold(shop, quantity=3)  # 34.50: room for three credits of 11.50, not four
    others = [_sold(shop, quantity=1) for _ in range(2)]  # numbers are per org, across invoices
    notes = [
        _credit(shop, invoice, lines=[{"description": f"n{i}", "quantity": 1, "unit_amount": "10"}]) for i in range(4)
    ]
    notes += [_credit(shop, other, lines=[{"description": "o", "quantity": 1, "unit_amount": "1"}]) for other in others]
    numbers, errors = [], []
    barrier = threading.Barrier(len(notes))

    def approve(note_id):
        with shop.app.app_context():
            session = db_session()
            try:
                barrier.wait()
                numbers.append(BizeCreditNoteService(session).approve(shop.org_id, note_id, None).number)
            except Exception as exc:  # noqa: BLE001 - reported below
                session.rollback()
                errors.append(getattr(exc, "message", repr(exc)))
            finally:
                session.close()
                db_session.remove()

    threads = [threading.Thread(target=approve, args=(UUID(n["id"]),)) for n in notes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(numbers) == [f"CN-000{n}" for n in range(1, 6)]
    assert [e.split(":")[0] for e in errors] == ["Credit can't exceed the invoice total less earlier credits"]
    assert _invoice(shop, invoice)["amount_due"] == 0.0

    # The database refuses a second biz-e credit note with a number already used in the org.
    db.expire_all()
    dup = uuid4()
    db.add(
        XeroCreditNote(
            id=dup,
            org_id=shop.org_id,
            source="bize",
            xero_credit_note_id=f"bize:{dup}",
            number="CN-0001",
            status="DRAFT",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_approving_checks_the_limit_against_the_invoice_as_its_holder_left_it(db, shop):
    """An invoice edit holds the invoice row while it changes the total. Approving a credit note takes
    that row before measuring its limit, so it measures against the total the edit left, not the one
    it read before."""
    invoice = _sold(shop, quantity=3)  # 34.50
    draft = _credit(shop, invoice)  # 11.50
    outcome: list = []

    def approve():
        with shop.app.app_context():
            session = db_session()
            try:
                outcome.append(BizeCreditNoteService(session).approve(shop.org_id, UUID(draft["id"]), None).number)
            except bize_invoices.InvoiceError as exc:
                session.rollback()
                outcome.append(exc.message)
            finally:
                session.close()
                db_session.remove()

    with db.get_bind().connect() as holder:
        transaction = holder.begin()
        holder.execute(text("UPDATE xero_invoices SET total = 5, amount_due = 5 WHERE id = :id"), {"id": invoice["id"]})
        thread = threading.Thread(target=approve)
        thread.start()
        thread.join(1.5)
        assert outcome == [], "approving went ahead while another transaction held the invoice"
        transaction.commit()
    thread.join(30)
    assert outcome == ["Credit can't exceed the invoice total less earlier credits: 5.00 is left"]


def test_an_invoice_with_an_approved_credit_keeps_what_was_credited(db, shop):
    invoice = _sold(shop, quantity=3)
    line = invoice["line_items"][0]
    note = _approve(shop, _credit(shop, invoice))
    base = f"/api/crm/invoices/{invoice['id']}"

    # Its lines, date and customer are what the credit was measured against.
    for body in (
        {"line_items": [{"id": line["id"], **_line(shop, quantity=1)}]},
        {"line_items": [{"id": line["id"], **_line(shop, quantity=3, unit_amount="9.00")}]},
        {
            "line_items": [
                {"id": line["id"], **_line(shop, quantity=3)},
                {"description": "x", "quantity": 1, "unit_amount": 1},
            ]
        },
        {"invoice_date": (sales_today().replace(day=1)).isoformat() if sales_today().day > 1 else "2020-01-01"},
    ):
        resp = shop.client.patch(base, json=body)
        assert resp.status_code == 409, (body, resp.get_json())
        assert "Void the credit note first" in resp.get_json()["error"]
    assert _stock(db, shop) == [D("2"), D("20")]
    # The same lines sent back, a new reference or due date: still fine (decision 3).
    same = shop.client.patch(
        base, json={"reference": "PO 7", "line_items": [{"id": line["id"], **_line(shop, quantity=3)}]}
    )
    assert same.status_code == 200, same.get_json()
    assert same.get_json()["invoice"]["amount_due"] == 23.0, "an edit keeps the credit off what is owed"

    void = shop.client.post(f"{base}/void")
    assert void.status_code == 409 and "Void the credit note first" in void.get_json()["error"]

    # Paid in full is the total less the credit.
    paid = shop.client.post(f"{base}/mark-paid", json={"confirm": True}).get_json()["invoice"]
    assert (paid["amount_paid"], paid["amount_due"]) == (23.0, 0.0)
    assert shop.client.post(f"/api/crm/credit-notes/{note['id']}/void").status_code == 409


def test_a_credit_note_with_a_return_recorded_cannot_be_voided(db, shop):
    invoice = _sold(shop, quantity=3)
    note = _approve(shop, _credit(shop, invoice))
    line_id = _pending(shop)[0]["line_id"]
    assert (
        shop.client.post(
            "/api/crm/returns", json={"credit_note_line_id": line_id, "condition": "resaleable", "quantity": 1}
        ).status_code
        == 201
    )
    resp = shop.client.post(f"/api/crm/credit-notes/{note['id']}/void")
    assert resp.status_code == 409 and "returns are recorded" in resp.get_json()["error"]
    assert _month_revenue(shop) == "20.00"


def test_approving_waits_for_invoice_details(db, shop):
    invoice = _sold(shop, quantity=1)
    draft = _credit(shop, invoice)
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    settings.legal_name = None
    db.commit()
    assert _approve(shop, draft, status=409)["error"] == "Set up invoice details first"
    db.refresh(settings)
    assert settings.next_credit_note_number == 1


def test_a_non_gst_org_credits_without_gst(db, shop):
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    settings.gst_registered, settings.gst_number = False, None
    db.commit()
    invoice = _sold(shop, quantity=3)
    assert (invoice["total_tax"], invoice["total"]) == (0.0, 30.0)
    draft = _credit(shop, invoice, lines=[_credit_line(shop, gst=True)])
    note = _approve(shop, draft)
    assert (note["total_tax"], note["total"], note["line_items"][0]["tax_type"]) == (0.0, 10.0, "NONE")


# --- tenancy and permissions --------------------------------------------------------------------


def test_the_gst_choice_is_told_apart_from_the_gst_charged(db, shop):
    """An invoice issued without a GST registration charges none back, but the choice made is kept."""
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    settings.gst_registered = False
    db.commit()
    invoice = _sold(shop)
    lines = [_credit_line(shop, gst=True), {"description": "Freight", "quantity": 1, "unit_amount": "2", "gst": False}]
    note = _credit(shop, invoice, lines)
    assert [(ln["tax_type"], ln["gst"]) for ln in note["line_items"]] == [("NONE", True), ("NONE", False)]


def test_another_org_gets_404_for_every_credit_note_action(db, shop, flask_app):  # noqa: F811
    invoice = _sold(shop)
    note = _credit(shop, invoice)
    other = OrganisationFactory()
    db.commit()
    try:
        stranger = user_client(db, flask_app, other)
        base = f"/api/crm/credit-notes/{note['id']}"
        for method, path, body in (
            ("get", base, None),
            ("patch", base, {"reference": "x"}),
            ("delete", base, None),
            ("post", f"{base}/approve", None),
            ("post", f"{base}/void", None),
            ("get", f"/api/crm/invoices/{invoice['id']}/credit-notes", None),
            ("post", f"/api/crm/invoices/{invoice['id']}/credit-notes", {"line_items": [_credit_line(shop)]}),
        ):
            resp = getattr(stranger, method)(path, json=body) if body is not None else getattr(stranger, method)(path)
            assert resp.status_code == 404, (method, path, resp.get_json())

        # The service's own org filter, without the request's global tenant filter behind it.
        service = BizeCreditNoteService(db)
        for call in (
            lambda: service.create_draft(other.id, UUID(invoice["id"]), {"line_items": [_credit_line(shop)]}, None),
            lambda: service.update_draft(other.id, UUID(note["id"]), {"reference": "x"}, None),
            lambda: service.approve(other.id, UUID(note["id"]), None),
            lambda: service.void(other.id, UUID(note["id"]), None),
            lambda: service.delete_draft(other.id, UUID(note["id"]), None),
        ):
            with pytest.raises(bize_invoices.InvoiceNotFoundError):
                call()
            db.rollback()
        db.expire_all()
        assert db.get(XeroCreditNote, UUID(note["id"])).status == "DRAFT"

        # The database refuses a credit line pointing at another org's product.
        theirs = uuid4()
        db.add(
            XeroCreditNote(
                id=theirs, org_id=other.id, source="bize", xero_credit_note_id=f"bize:{theirs}", status="DRAFT"
            )
        )
        db.flush()
        db.add(
            XeroCreditNoteLine(
                org_id=other.id, credit_note_id=theirs, line_key="bize:x", product_mapping_id=shop.mapping.id
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    finally:
        drop_credit_notes(db, other.id)
        invoices._drop_org(db, other.id)


def test_recording_sales_drafts_credit_notes_and_approving_needs_invoice_approve(db, shop, flask_app):  # noqa: F811
    invoice = _sold(shop)
    note = _credit(shop, invoice)
    base = f"/api/crm/credit-notes/{note['id']}"
    viewer = user_client(db, flask_app, shop.org, permissions=["sales.view"])
    assert viewer.get(base).status_code == 200
    assert viewer.get(f"/api/crm/invoices/{invoice['id']}/credit-notes").status_code == 200
    for method, path, body in (
        ("post", f"/api/crm/invoices/{invoice['id']}/credit-notes", {"line_items": [_credit_line(shop)]}),
        ("patch", base, {"reference": "x"}),
        ("delete", base, None),
        ("post", f"{base}/approve", None),
        ("post", f"{base}/void", None),
    ):
        resp = getattr(viewer, method)(path, json=body) if body is not None else getattr(viewer, method)(path)
        assert resp.status_code == 403, (method, path)

    recorder = user_client(db, flask_app, shop.org, permissions=["sales.view", "sales.record"])
    drafted = _credit(shop, invoice, client=recorder)
    assert recorder.patch(base, json={"reference": "checked"}).status_code == 200
    assert recorder.post(f"{base}/approve").status_code == 403
    for client, record, approve in (
        (viewer, "false", "false"),
        (recorder, "true", "false"),
        (shop.client, "true", "true"),
    ):
        for page in ("/crm/invoices", f"/crm/customers/{shop.contact.id}"):
            html = client.get(page).get_data(as_text=True)
            sheet = html[html.index("data-credit-sheet") :][:200]
            assert f'data-can-record="{record}"' in sheet and f'data-can-approve="{approve}"' in sheet, page
    seller = user_client(db, flask_app, shop.org, role=UserRole.SALES)
    _approve(shop, note, client=seller)
    assert recorder.post(f"{base}/void").status_code == 403, "voiding needs invoice approve, as for an invoice"
    assert seller.post(f"{base}/void").status_code == 200
    assert recorder.delete(f"/api/crm/credit-notes/{drafted['id']}").status_code == 200


def test_an_idempotent_retry_replays_and_another_note_with_the_same_key_is_refused(shop):
    invoice = _sold(shop, quantity=3)
    one, two = _credit(shop, invoice), _credit(shop, invoice)
    headers = {"Idempotency-Key": f"cn-{uuid4()}"}
    first = shop.client.post(f"/api/crm/credit-notes/{one['id']}/approve", headers=headers)
    assert first.status_code == 200
    replay = shop.client.post(f"/api/crm/credit-notes/{one['id']}/approve", headers=headers)
    assert replay.status_code == 200 and replay.headers.get("Idempotent-Replay") == "true"
    other = shop.client.post(f"/api/crm/credit-notes/{two['id']}/approve", headers=headers)
    assert other.status_code == 409
    assert shop.client.get(f"/api/crm/credit-notes/{two['id']}").get_json()["credit_note"]["status"] == "DRAFT"


# --- migration ----------------------------------------------------------------------------------


def test_upgrade_keeps_xero_credit_notes_as_they_were_and_downgrade_refuses_while_biz_e_ones_exist(db, monkeypatch):
    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_credits_001")
    schema = "nxcred_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            for ddl in (
                "CREATE TABLE users(id uuid PRIMARY KEY)",
                "CREATE TABLE xero_contacts(id uuid PRIMARY KEY)",
                "CREATE TABLE xero_invoices(id uuid PRIMARY KEY)",
                "CREATE TABLE xero_credit_notes(id uuid PRIMARY KEY, org_id uuid NOT NULL,"
                " xero_credit_note_id varchar(100) NOT NULL, xero_tenant_id varchar(100) NOT NULL, number varchar(100))",
                "CREATE TABLE xero_credit_note_lines(id uuid PRIMARY KEY)",
                "CREATE TABLE sales_invoice_settings(id uuid PRIMARY KEY)",
            ):
                connection.execute(text(ddl))
            ids = {"org": uuid4(), "note": uuid4(), "bize": uuid4(), "settings": uuid4()}
            connection.execute(
                text("INSERT INTO xero_credit_notes VALUES (:note, :org, 'xero-cn', 'tenant-1', 'CN-9')"), ids
            )
            connection.execute(text("INSERT INTO sales_invoice_settings VALUES (:settings)"), ids)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            row = connection.execute(
                text("SELECT source, xero_credit_note_id, xero_tenant_id, number FROM xero_credit_notes")
            ).one()
            assert tuple(row) == ("xero", "xero-cn", "tenant-1", "CN-9")
            assert tuple(
                connection.execute(
                    text("SELECT credit_note_prefix, next_credit_note_number FROM sales_invoice_settings")
                ).one()
            ) == ("CN-", 1)
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("INSERT INTO xero_credit_notes(id, org_id, xero_credit_note_id) VALUES (:bize, :org, 'x')"),
                    ids,
                )
            connection.execute(
                text(
                    "INSERT INTO xero_credit_notes(id, org_id, xero_credit_note_id, source, number)"
                    " VALUES (:bize, :org, 'bize:1', 'bize', 'CN-9')"
                ),
                ids,
            )
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text(
                        "INSERT INTO xero_credit_notes(id, org_id, xero_credit_note_id, source, number)"
                        " VALUES (:note2, :org, 'bize:2', 'bize', 'CN-9')"
                    ),
                    {**ids, "note2": uuid4()},
                )
            with pytest.raises(RuntimeError, match="issued in Biz-E"):
                migration.downgrade()
            connection.execute(text("DELETE FROM xero_credit_notes WHERE source = 'bize'"))
            migration.downgrade()
            nullable = connection.execute(
                text(
                    "SELECT is_nullable FROM information_schema.columns WHERE table_schema = :s"
                    " AND table_name = 'xero_credit_notes' AND column_name = 'xero_tenant_id'"
                ),
                {"s": schema},
            ).scalar()
            assert nullable == "NO"
            assert connection.execute(text("SELECT xero_credit_note_id FROM xero_credit_notes")).scalar() == "xero-cn"
        finally:
            transaction.rollback()
