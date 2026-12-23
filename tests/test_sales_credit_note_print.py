"""Printing a Biz-E credit note (SALES-NX-CREDIT-PRINT): the page and PDF a customer is sent.

Same harness as ``tests/test_sales_invoice_print.py``: real routes and access policy, no Xero client.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.xero_credit_note import XeroCreditNote
from tests import test_sales_bize_credit_notes as credits
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_credit_notes import _approve, _credit, _credit_line, _sold
from tests.test_sales_bize_invoices import _drop_org
from tests.test_sales_invoice_print import UUID_RE, _pdf_text, _set_up, _visible_text

db = credits.db
shop = credits.shop
xero_calls = credits.xero_calls


def _registration(db, shop, gst_number):
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    settings.gst_registered, settings.gst_number = gst_number is not None, gst_number
    db.commit()


def _pdf(shop, note, client=None):
    return (client or shop.client).get(f"/api/crm/credit-notes/{note['id']}/pdf")


def _page(shop, note, client=None):
    return (client or shop.client).get(f"/crm/credit-notes/{note['id']}/print")


def _both(shop, note):
    """What a reader sees on the page, and in the PDF."""
    page, pdf = _page(shop, note), _pdf(shop, note)
    assert (page.status_code, pdf.status_code) == (200, 200)
    return _visible_text(page.get_data(as_text=True)), " ".join(_pdf_text(pdf.data).split())


def _credited(shop):
    invoice = _sold(shop, quantity=3, unit_amount="45.50", reference="PO 77")
    lines = [
        _credit_line(shop, quantity=2, unit_amount="45.50", description="Wildflower Gin 700ml"),
        {"description": "Late delivery", "quantity": 1, "unit_amount": "5.00", "gst": False},
    ]
    return _credit(shop, invoice, lines, reference="RMA 4")


def test_the_page_and_the_pdf_say_what_was_credited_and_for_which_invoice(db, shop, xero_calls):
    _set_up(db, shop)
    note = _approve(shop, _credited(shop))
    for text in _both(shop, note):
        for expected in (
            "Credit note",
            "CN-0001",
            "For invoice",
            "BZ-0001",
            "RMA 4",
            "Credit to",
            "Corner Store",
            "PO Box 12",
            "Whistle Test Ltd",
            "GST: 123-456-789",
            "Wildflower Gin 700ml",
            "Late delivery",
            "No GST",
            "91.00",
            "Subtotal",
            "96.00",
            "Total GST 15%",
            "13.65",
            "Total credit",
            "$109.65",
        ):
            assert expected in text, expected
        # Nothing on it may read as a bill.
        for wrong in ("Amount due", "Due date", "How to pay", "Bank account", "Bill to", "ax invoice"):
            assert wrong not in text, wrong
        assert not UUID_RE.search(text), "no UUID is ever shown"
    pdf = _pdf(shop, note)
    assert pdf.mimetype == "application/pdf" and "CN-0001.pdf" in pdf.headers["Content-Disposition"]
    assert "attachment" in pdf.headers["Content-Disposition"]
    assert pdf.headers["Cache-Control"] == _page(shop, note).headers["Cache-Control"] == "private, no-store"
    assert f"/api/crm/credit-notes/{note['id']}/pdf" in _page(shop, note).get_data(as_text=True)
    assert xero_calls == []


def test_a_draft_says_draft_with_no_number_and_a_void_one_says_void(db, shop):
    _set_up(db, shop)
    note = _credited(shop)
    page, pdf = _both(shop, note)
    assert "Draft" in page and "DRAFT" in pdf and "CN-" not in page + pdf
    assert "draft-credit-note.pdf" in _pdf(shop, note).headers["Content-Disposition"]
    _approve(shop, note)
    assert shop.client.post(f"/api/crm/credit-notes/{note['id']}/void").status_code == 200
    page, pdf = _both(shop, note)
    assert "Void" in page and "VOID" in pdf and "CN-0001" in page and "CN-0001" in pdf


@pytest.mark.parametrize("approved", ["before", "after"])
def test_deregistering_never_takes_the_gst_off_a_credit_of_an_invoice_that_charged_it(db, shop, approved):
    """A credit follows its invoice (wb SALES-NX-CREDIT-GST), and so does what it prints."""
    _set_up(db, shop)
    note = _credited(shop)
    if approved == "before":
        _approve(shop, note)
    _registration(db, shop, None)
    if approved == "after":
        _approve(shop, note)
    for text in _both(shop, note):
        assert "GST: 123-456-789" in text and "13.65" in text and "$109.65" in text


@pytest.mark.parametrize("approved", ["before", "after"])
def test_registering_later_prints_no_gst_on_a_credit_of_an_invoice_without_it(db, shop, approved):
    _set_up(db, shop, gst_registered=False, gst_number=None)
    note = _credited(shop)
    if approved == "before":
        _approve(shop, note)
    _registration(db, shop, "999-999-999")
    if approved == "after":
        _approve(shop, note)
    for text in _both(shop, note):
        assert "GST" not in text and "$96.00" in text


def test_only_this_orgs_own_credit_notes_print_and_viewing_sales_is_enough(db, shop, flask_app):  # noqa: F811
    _set_up(db, shop)
    note = _credited(shop)
    viewer = user_client(db, flask_app, shop.org, permissions=["sales.view"])
    assert (_page(shop, note, viewer).status_code, _pdf(shop, note, viewer).status_code) == (200, 200)
    nobody = user_client(db, flask_app, shop.org, permissions=["production.view"])
    assert (_page(shop, note, nobody).status_code, _pdf(shop, note, nobody).status_code) == (403, 403)

    xero = XeroCreditNote(
        org_id=shop.org_id,
        source="xero",
        xero_tenant_id="tenant-x",
        xero_credit_note_id=f"xero-{uuid4()}",
        status="AUTHORISED",
        total=10,
    )
    db.add(xero)
    other = OrganisationFactory()
    db.commit()
    try:
        stranger = user_client(db, flask_app, other)
        for client, bad in (
            (stranger, note["id"]),
            (shop.client, xero.id),
            (shop.client, uuid4()),
            (shop.client, "not-a-uuid"),
        ):
            missing = {"id": bad}
            assert (_page(shop, missing, client).status_code, _pdf(shop, missing, client).status_code) == (404, 404)
    finally:
        _drop_org(db, other.id)
