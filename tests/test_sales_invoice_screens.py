"""The invoice screens (SALES-NX-INVOICE-UI): the combined list, who may read it, and what a page shows
an organisation with and without Xero (spec AC10, AC11, AC11a)."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.db.models.user import UserRole
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.bize_invoices import BizeInvoiceService
from tests import test_sales_bize_invoices as invoices
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_invoice_routing import _connect

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls

SEARCH = "/api/crm/invoices/search"
# Words and hooks that only make sense with Xero connected (AC11, AC11a).
XERO_ONLY = ("data-xero-sync", "synced from xero", "sync xero", "connect xero and sync")


def _draft(shop, contact=None, days_ago=0, **data):
    raised = sales_today() - timedelta(days=days_ago)
    line = {"description": "Tasting", "quantity": 1, "unit_amount": "10.00", "gst": True}
    body = {"invoice_date": raised.isoformat(), "line_items": [line], **data}
    resp = shop.client.post(
        f"/api/crm/customers/{(contact or shop.contact).id}/invoices",
        json=body,
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["invoice"]


def _approve(shop, invoice):
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def _xero_invoice(db, shop, **values):
    row = XeroInvoice(
        org_id=shop.org_id,
        source="xero",
        xero_invoice_id=str(uuid4()),
        xero_tenant_id="an-earlier-tenant",
        **{
            "invoice_type": "ACCREC",
            "contact_id": shop.contact.id,
            "status": "AUTHORISED",
            "total": 50,
            "amount_due": 50,
            **values,
        },
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def listed(db, shop):
    """One biz-e invoice in every state, two from Xero, and a supplier's bill that isn't a sale."""
    bar = XeroContact(org_id=shop.org_id, source="bize", name="100% Bar")
    db.add(bar)
    db.commit()
    today = sales_today()
    _draft(shop, reference="PO_7")
    _approve(shop, _draft(shop, bar, days_ago=1))  # BZ-0001, due later
    late = (today - timedelta(days=30)).isoformat()
    _approve(shop, _draft(shop, days_ago=40, due_date=late))  # BZ-0002, overdue
    paid = _approve(shop, _draft(shop, days_ago=2))  # BZ-0003
    assert shop.client.post(f"/api/crm/invoices/{paid['id']}/mark-paid", json={"confirm": True}).status_code == 200
    void = _approve(shop, _draft(shop, days_ago=3))  # BZ-0004
    assert shop.client.post(f"/api/crm/invoices/{void['id']}/void").status_code == 200
    _xero_invoice(db, shop, invoice_number="INV-9", date=today - timedelta(days=4), due_date=today)
    _xero_invoice(db, shop, invoice_number="INV-8", date=today - timedelta(days=5), status="SUBMITTED")
    _xero_invoice(db, shop, invoice_number="BILL-1", date=today, invoice_type="ACCPAY")
    return bar


def _numbers(client, **params):
    resp = client.get(SEARCH, query_string=params)
    assert resp.status_code == 200, resp.get_json()
    return [i["invoice_number"] or "draft" for i in resp.get_json()["invoices"]]


def test_the_list_holds_both_kinds_newest_first_and_no_bills(shop, listed):
    assert _numbers(shop.client) == ["draft", "BZ-0001", "BZ-0003", "BZ-0004", "INV-9", "INV-8", "BZ-0002"]
    first = shop.client.get(SEARCH).get_json()["invoices"][1]
    assert (first["contact_name"], first["source"]) == ("100% Bar", "bize")


@pytest.mark.parametrize(
    ("params", "numbers"),
    [
        ({"status": "draft"}, ["draft", "INV-8"]),
        ({"status": "awaiting"}, ["BZ-0001", "INV-9", "BZ-0002"]),
        ({"status": "overdue"}, ["BZ-0002"]),  # due today isn't overdue
        ({"status": "paid"}, ["BZ-0003"]),
        ({"status": "void"}, ["BZ-0004"]),
        ({"source": "xero"}, ["INV-9", "INV-8"]),
        ({"source": "bize", "status": "awaiting"}, ["BZ-0001", "BZ-0002"]),
        ({"q": "bz-0003"}, ["BZ-0003"]),
        ({"q": "bar"}, ["BZ-0001"]),
        ({"q": "PO_7"}, ["draft"]),
        ({"q": "%"}, ["BZ-0001"]),  # a character to find, not a wildcard
        ({"q": "_"}, ["draft"]),
        ({"q": "nothing like it"}, []),
    ],
)
def test_filters_and_search(shop, listed, params, numbers):
    assert _numbers(shop.client, **params) == numbers


def test_pages_cover_every_invoice_once_and_a_bad_filter_is_refused(shop, listed):
    pages = [shop.client.get(SEARCH, query_string={"page": n, "page_size": 3}).get_json() for n in (1, 2, 3)]
    assert [len(p["invoices"]) for p in pages] == [3, 3, 1]
    assert {p["total"] for p in pages} == {7}
    assert len({i["id"] for p in pages for i in p["invoices"]}) == 7
    assert shop.client.get(SEARCH, query_string={"status": "nope"}).status_code == 400
    assert shop.client.get(SEARCH, query_string={"source": "nope"}).status_code == 400


def test_another_organisation_sees_none_of_it(db, shop, listed):
    stranger = OrganisationFactory()
    db.commit()
    client = user_client(db, shop.app, stranger)
    assert client.get(SEARCH).get_json()["total"] == 0
    assert _numbers(client, q="Bar") == []


@pytest.mark.parametrize(("role", "status"), [(UserRole.AUDITOR, 200), (UserRole.PRODUCTION, 403)])
def test_reading_the_list_needs_sales_view(db, shop, listed, role, status):
    client = user_client(db, shop.app, shop.org, role=role)
    assert client.get(SEARCH).status_code == status


def test_someone_who_only_reads_gets_no_way_to_write(db, shop):
    reader = user_client(db, shop.app, shop.org, role=UserRole.AUDITOR)
    html = reader.get("/crm/invoices").get_data(as_text=True)
    assert "data-new-invoice" not in html
    assert 'data-can-record="false"' in html and 'data-can-approve="false"' in html
    assert "data-new-invoice" in shop.client.get("/crm/invoices").get_data(as_text=True)


def _pages(shop):
    return ("/crm", "/crm/customers", f"/crm/customers/{shop.contact.id}", "/crm/invoices", "/crm/analytics")


def test_without_xero_no_page_talks_about_syncing(shop):
    for path in (*_pages(shop), "/crm/configuration"):
        resp = shop.client.get(path)
        assert resp.status_code == 200, path
        html = resp.get_data(as_text=True).lower()
        assert [word for word in XERO_ONLY if word in html] == [], path
    html = shop.client.get("/crm/invoices").get_data(as_text=True)
    assert "data-invoice-where" not in html and "View in Xero" not in html and "biz-e and Xero" not in html


def test_with_xero_the_controls_are_back(db, shop):
    _connect(db, shop)
    html = shop.client.get("/crm/invoices").get_data(as_text=True)
    for hook in ("data-invoice-destination-prompt", "data-invoice-where", "View in Xero", "biz-e and Xero"):
        assert hook in html
    assert "data-xero-sync" in shop.client.get(f"/crm/customers/{shop.contact.id}").get_data(as_text=True)


def test_invoices_from_a_connection_that_ended_can_still_be_told_apart(db, shop):
    _xero_invoice(db, shop, invoice_number="INV-1", date=sales_today())
    html = shop.client.get("/crm/invoices").get_data(as_text=True)
    assert "biz-e and Xero" in html and "no longer connected" in html
    assert "View in Xero" not in html and "data-xero-sync" not in html


def test_an_opened_invoice_names_its_customer_and_how_it_was_taxed(db, shop):
    made = _draft(shop)
    shown = shop.client.get(f"/api/crm/invoices/{made['id']}").get_json()["invoice"]
    assert (shown["contact_name"], shown["issuer_gst_registered"]) == ("Corner Store", None)
    issued = _approve(shop, made)
    assert issued["issuer_gst_registered"] is True
    BizeInvoiceService(db).update_settings(shop.org_id, {"gst_registered": False})
    again = shop.client.get(f"/api/crm/invoices/{made['id']}").get_json()["invoice"]
    assert again["issuer_gst_registered"] is True, "an issued invoice keeps the registration it was issued under"
