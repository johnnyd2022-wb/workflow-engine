"""Invoices issued in biz-e, with no Xero (spec .agents/specs/sales_without_xero.md, SALES-NX-INVOICES).

ACs 1-7, 9, 10, 14, 16 plus the sync guards. Every request goes through the real routes and access
policy; stock moves through the real FIFO path. A Xero API client is never built here: any attempt
fails the test.
"""

from __future__ import annotations

import importlib
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import db_session, engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.organisation import Organisation
from app.core.db.models.task_board_lane import TaskBoardLane  # noqa: F401 - registers CRM task FK target metadata
from app.core.db.models.user import UserRole
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import bize_invoices
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.bize_invoices import BizeInvoiceService
from tests.costing_helpers import user_client
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.factories import OrganisationFactory
from tests.product_outputs import link_product
from tests.sale_alerts import sale_alerts
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export

D = Decimal
PRODUCT = "Wildflower Gin 700ml"


@pytest.fixture
def db():
    session = db_session()
    try:
        yield session
    finally:
        session.close()
        db_session.remove()


def _drop_org(db, org_id):
    db.rollback()
    from app.core.db.models.api_idempotency_key import ApiIdempotencyKey
    from app.features.crm.models.sales_invoice_item import SalesInvoiceItem
    from app.features.crm.models.sales_return import SalesReturn

    db.query(ApiIdempotencyKey).filter(ApiIdempotencyKey.org_id == org_id).delete(synchronize_session=False)
    db.query(SalesReturn).filter(SalesReturn.org_id == org_id).delete(synchronize_session=False)
    db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org_id).delete(synchronize_session=False)
    db.query(InventoryMovement).filter(InventoryMovement.org_id == org_id).delete(synchronize_session=False)
    db.query(EntityEvent).filter(EntityEvent.org_id == org_id).delete(synchronize_session=False)
    db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id).delete(synchronize_session=False)
    db.query(SalesInvoiceItem).filter(SalesInvoiceItem.org_id == org_id).delete(synchronize_session=False)
    db.query(InventoryItem).filter(InventoryItem.org_id == org_id).delete(synchronize_session=False)
    db.query(ProductMapping).filter(ProductMapping.org_id == org_id).delete(synchronize_session=False)
    db.commit()
    clear_org_synthetic_data(db, org_id)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def xero_calls(monkeypatch):
    """Every attempt to build a Xero API client, recorded and refused (AC1: none is ever built)."""
    calls = []

    def refuse(self, *args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("a Xero API client was built")

    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "__init__", refuse)
    return calls


@pytest.fixture
def shop(db, flask_app, xero_calls):  # noqa: F811
    """An org with no Xero tenant: a biz-e customer, two batches of gin, the gin's mapping, invoice
    details set up, and a signed-in admin."""
    org = OrganisationFactory()
    db.commit()
    contact = XeroContact(org_id=org.id, source="bize", name="Corner Store")
    db.add(contact)
    inventory = InventoryRepository(db)
    lots = [
        inventory.create_inventory_item(
            org.id,
            name=PRODUCT,
            quantity=qty,
            unit="units",
            inventory_type="final_product",
            extra_data={"batch_number": batch},
        )
        for batch, qty in ((1, "5"), (2, "20"))
    ]
    mapping = ProductMapping(
        org_id=org.id,
        biz_e_product_name=PRODUCT,
        biz_e_source_output_id=link_product(db, org.id, PRODUCT),
        xero_description_pattern="WG700 (a Xero code this org never had)",
        match_type="exact",
    )
    db.add(mapping)
    db.add(
        SalesInvoiceSettings(
            org_id=org.id,
            legal_name="Whistle Test Ltd",
            gst_registered=True,
            gst_number="123-456-789",
            default_due_days=14,
        )
    )
    db.commit()
    client = user_client(db, flask_app, org)
    org_id = org.id  # kept: a request or worker run can leave ``org`` detached
    yield SimpleNamespace(
        org=org, org_id=org_id, contact=contact, lots=lots, mapping=mapping, client=client, app=flask_app
    )
    _drop_org(db, org_id)


def _line(shop, quantity=3, unit_amount="10.00", **extra):
    return {"product_mapping_id": str(shop.mapping.id), "quantity": quantity, "unit_amount": unit_amount, **extra}


def _draft(shop, lines=None, client=None, **fields):
    body = {"invoice_date": sales_today().isoformat(), "line_items": lines or [_line(shop)], **fields}
    resp = (client or shop.client).post(
        f"/api/crm/customers/{shop.contact.id}/invoices", json=body, headers={"Idempotency-Key": str(uuid4())}
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["invoice"]


def _stock(db, shop):
    db.expire_all()
    return [D(str(db.get(InventoryItem, lot.id).quantity)) for lot in shop.lots]


def _allocations(db, org_id):
    db.expire_all()
    return sorted(
        (a.xero_invoice_id, a.xero_line_key, a.inventory_item_id, D(str(a.quantity)))
        for a in db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org_id)
    )


# --- AC1, AC2, AC7 ------------------------------------------------------------------------------


def test_ac1_ac2_a_biz_e_invoice_is_drafted_edited_approved_and_takes_the_oldest_stock(db, shop, xero_calls):
    draft = _draft(shop, lines=[_line(shop, quantity=1)])
    assert (draft["status"], draft["source"], draft["invoice_number"]) == ("DRAFT", "bize", None)
    assert draft["xero_invoice_id"] == f"bize:{draft['id']}"
    assert _stock(db, shop) == [D("5"), D("20")], "a draft takes no stock"

    edited = shop.client.patch(f"/api/crm/invoices/{draft['id']}", json={"line_items": [_line(shop, quantity=7)]})
    assert edited.status_code == 200, edited.get_json()
    assert edited.get_json()["invoice"]["line_items"][0]["quantity"] == 7.0

    headers = {"Idempotency-Key": f"approve-{uuid4()}"}
    resp = shop.client.post(f"/api/crm/invoices/{draft['id']}/approve", headers=headers)
    assert resp.status_code == 200, resp.get_json()
    invoice = resp.get_json()["invoice"]
    assert (invoice["status"], invoice["invoice_number"]) == ("AUTHORISED", "BZ-0001")
    assert invoice["xero_invoice_id"] == f"bize:{draft['id']}", "the sale key never changes"

    # Seven units: all five of batch 1, then two of batch 2.
    assert _stock(db, shop) == [D("0"), D("18")]
    line_id = invoice["line_items"][0]["id"]
    key = (f"bize:{draft['id']}", f"bize:{line_id}")
    assert _allocations(db, shop.org.id) == sorted([(*key, shop.lots[0].id, D("5")), (*key, shop.lots[1].id, D("2"))])

    replay = shop.client.post(f"/api/crm/invoices/{draft['id']}/approve", headers=headers)
    assert replay.status_code == 200 and replay.headers.get("Idempotent-Replay") == "true"
    again = shop.client.post(f"/api/crm/invoices/{draft['id']}/approve")
    assert again.status_code == 409
    assert _stock(db, shop) == [D("0"), D("18")], "a second approve consumes nothing more"
    assert len(_allocations(db, shop.org.id)) == 2
    events = {
        e.event_type
        for e in db.query(EntityEvent).filter(
            EntityEvent.org_id == shop.org.id, EntityEvent.entity_type == "crm_invoice"
        )
    }
    assert {"crm_invoice.created", "crm_invoice.updated", "crm_invoice.approved"} <= events
    assert xero_calls == []


def test_a_save_and_a_read_give_the_same_moment_where_the_database_is_on_nz_time(db, shop):
    """The page compares ``updated_at`` as text. Production's database runs in NZ time: a row just saved
    held UTC and the same row read back held NZ time, so the first Approve after Save said it had changed."""

    def nz_time(connection):
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'Pacific/Auckland'")

    event.listen(engine, "begin", nz_time)
    try:
        draft = _draft(shop, lines=[_line(shop, quantity=1)])
        url = f"/api/crm/invoices/{draft['id']}"
        read = shop.client.get(url).get_json()["invoice"]["updated_at"]
        assert draft["updated_at"] == read
        saved = shop.client.patch(url, json={"line_items": [_line(shop, quantity=2)]}).get_json()["invoice"]
        assert saved["updated_at"] == shop.client.get(url).get_json()["invoice"]["updated_at"] != read
        moment = datetime.fromisoformat(saved["updated_at"])
        assert moment.utcoffset() == timedelta(0)

        def approve(at):
            shown = {"updated_at": at.isoformat(), "gst_registered": True}
            return shop.client.post(f"{url}/approve", json={"shown": shown}).status_code

        nz = moment.astimezone(ZoneInfo("Pacific/Auckland"))
        assert approve(nz + timedelta(microseconds=1)) == 409, "another moment, however close"
        assert approve(nz) == 200, "a page opened before this sends NZ time"
    finally:
        event.remove(engine, "begin", nz_time)


def test_approving_is_refused_when_what_was_shown_has_changed(db, shop):
    """The question was built from the draft as it was; under the lock it must still be that draft."""
    draft = _draft(shop, lines=[_line(shop, quantity=1)])
    url = f"/api/crm/invoices/{draft['id']}"
    now = shop.client.get(url).get_json()["invoice"]
    seen = {"updated_at": now["updated_at"], "gst_registered": True}
    assert shop.client.patch(url, json={"line_items": [_line(shop, quantity=3)]}).status_code == 200
    refused = shop.client.post(f"{url}/approve", json={"shown": seen})
    assert refused.status_code == 409 and "changed while you were looking" in refused.get_json()["error"]

    current = {**seen, "updated_at": shop.client.get(url).get_json()["invoice"]["updated_at"]}
    assert shop.client.post(f"{url}/approve", json={"shown": {**current, "gst_registered": False}}).status_code == 409
    assert shop.client.post(f"{url}/approve", json={"shown": {"total": 1}}).status_code == 400
    assert _stock(db, shop) == [D("5"), D("20")], "nothing was approved"
    approved = shop.client.post(f"{url}/approve", json={"shown": current})
    assert approved.status_code == 200, approved.get_json()
    assert approved.get_json()["invoice"]["invoice_number"] == "BZ-0001"
    assert _stock(db, shop) == [D("2"), D("20")]


def _seen(shop, invoice):
    now = shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]
    return {"updated_at": now["updated_at"]}


def test_an_edit_from_an_old_page_is_refused_and_changes_nothing(db, shop):
    """EDIT-FORMS-DRAFT-INVOICES: the page sends what changed and the invoice it was editing."""
    draft = _draft(shop, lines=[_line(shop, quantity=1)])
    url = f"/api/crm/invoices/{draft['id']}"
    old = _seen(shop, draft)
    first = shop.client.patch(url, json={"line_items": [_line(shop, quantity=3)], "seen": old})
    assert first.status_code == 200, first.get_json()
    before = shop.client.get(url).get_json()

    refused = shop.client.patch(url, json={"line_items": [_line(shop, quantity=9)], "seen": old})
    assert refused.status_code == 409
    assert refused.get_json() == {
        "error": "Someone changed this invoice while you had it open. Nothing was saved.",
        "code": "changed_elsewhere",
    }
    assert shop.client.get(url).get_json() == before

    again = shop.client.patch(url, json={"reference": "PO 7", "seen": _seen(shop, draft)})
    assert again.status_code == 200 and again.get_json()["invoice"]["total"] == 34.5, "the lines are left alone"
    assert shop.client.patch(url, json={"reference": "x", "seen": {"total": 1}}).status_code == 400
    event = db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_invoice.updated")
    assert [sorted(row.payload["fields"]) for row in event.order_by(EntityEvent.seq)] == [
        ["line_items"],
        ["reference"],
    ]


def test_a_line_put_back_does_not_start_taking_stock_because_its_item_was_linked_since(db, shop):
    """Codex on !1080: A's page has a line whose item takes no stock, B removes the line and links the item, A saves."""
    item = shop.client.post(
        "/api/crm/invoice-items",
        json={"code": "TASTE", "description": "Tasting", "unit_price": "10.00", "gst": True},
        headers={"Idempotency-Key": str(uuid4())},
    ).get_json()["item"]
    mine = {"invoice_item_id": item["id"], "description": "Tasting", "quantity": 2, "unit_amount": "10.00", "gst": True}
    draft = _draft(shop, lines=[mine])
    url = f"/api/crm/invoices/{draft['id']}"
    linked = shop.client.patch(
        f"/api/crm/invoice-items/{item['id']}", json={"product": {"product_mapping_id": str(shop.mapping.id)}}
    )
    assert linked.get_json()["item"]["product_mapping_id"] == str(shop.mapping.id)
    left = _stock(db, shop)

    back = {**mine, "product_mapping_id": None, "no_product": True}
    saved = shop.client.patch(url, json={"line_items": [back], "seen": _seen(shop, draft)})
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["invoice"]["line_items"][0]["product_mapping_id"] is None
    assert shop.client.post(f"{url}/approve", json={}).status_code == 200
    assert (_stock(db, shop), _allocations(db, shop.org_id)) == (left, [])

    for wrong in ({"no_product": "yes"}, {"no_product": True, "product_mapping_id": str(shop.mapping.id)}):
        assert shop.client.patch(url, json={"line_items": [{**mine, **wrong}]}).status_code == 400
    assert _draft(shop, lines=[mine])["line_items"][0]["product_mapping_id"] == str(shop.mapping.id), "a new line"


def test_an_edit_is_refused_when_gst_registration_changed_since_the_page_showed_its_total(db, shop):
    draft = _draft(shop, lines=[_line(shop, quantity=10)])
    url = f"/api/crm/invoices/{draft['id']}"
    before = shop.client.get(url).get_json()
    assert before["invoice"]["total"] == 115
    seen = _seen(shop, draft)
    settings = db.query(SalesInvoiceSettings).filter_by(org_id=shop.org_id).one()
    settings.gst_registered, settings.gst_number = False, None
    db.commit()

    lines = [{**_line(shop, quantity=10), "id": draft["line_items"][0]["id"], "gst": True}]
    edit = {"reference": "PO 9", "line_items": lines}
    refused = shop.client.patch(url, json={**edit, "seen": {**seen, "gst_registered": True}})
    assert (refused.status_code, refused.get_json()) == (
        409,
        {
            "error": "Your GST registration changed while you had this invoice open. Nothing was saved.",
            "code": "changed_elsewhere",
        },
    )
    assert shop.client.get(url).get_json() == before
    saved = shop.client.patch(url, json={**edit, "seen": {**seen, "gst_registered": False}})
    assert saved.status_code == 200, saved.get_json()
    assert (saved.get_json()["invoice"]["total"], saved.get_json()["invoice"]["reference"]) == (100, "PO 9")


@pytest.mark.parametrize("shown, total", [(True, 115), (False, 100), (None, 115)], ids=["on", "off", "not set up"])
def test_a_registration_change_during_the_save_cannot_change_the_total_that_was_checked(db, shop, shown, total):
    """Codex on !1080: another connection changes the settings between checking the total shown and pricing the lines."""
    settings = db.query(SalesInvoiceSettings).filter_by(org_id=shop.org_id).one()
    draft = _draft(shop, lines=[_line(shop, quantity=1)])
    if shown is None:
        db.delete(settings)
    elif not shown:
        settings.gst_registered, settings.gst_number = False, None
    db.commit()
    seen = {**_seen(shop, draft), "gst_registered": shown is not False}
    changed = []

    def change(conn, cursor, statement, *rest):
        if changed or not statement.startswith("SELECT") or "FROM sales_invoice_settings" not in statement:
            return
        changed.append(statement)
        with Session(engine) as other:
            other.execute(text("SET LOCAL lock_timeout = '3s'"))
            row = other.query(SalesInvoiceSettings).filter_by(org_id=shop.org_id).one_or_none()
            if row is None:
                other.add(row := SalesInvoiceSettings(org_id=shop.org_id))
            row.gst_registered = shown is False
            row.gst_number = "123-456-789" if row.gst_registered else None
            other.commit()

    lines = [{**_line(shop, quantity=10), "id": draft["line_items"][0]["id"], "gst": True}]
    del settings
    db.expunge_all()  # as a real request starts: a row this test still held would hide a second read
    event.listen(engine, "after_cursor_execute", change)
    try:
        saved = shop.client.patch(
            f"/api/crm/invoices/{draft['id']}", json={"reference": "PO 9", "line_items": lines, "seen": seen}
        )
    finally:
        event.remove(engine, "after_cursor_execute", change)

    assert changed and saved.status_code == 200, saved.get_json()
    assert saved.get_json()["invoice"]["total"] == total


def test_an_old_draft_page_cannot_move_the_stock_of_an_invoice_approved_since(db, shop):
    draft = _draft(shop, lines=[_line(shop, quantity=1)])
    url, old = f"/api/crm/invoices/{draft['id']}", _seen(shop, draft)
    assert shop.client.post(f"{url}/approve", json={}).status_code == 200
    left = _stock(db, shop)
    refused = shop.client.patch(url, json={"line_items": [_line(shop, quantity=4)], "seen": old})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "changed_elsewhere")
    assert _stock(db, shop) == left
    assert shop.client.post(f"{url}/mark-paid", json={"confirm": True}).status_code == 200
    paid = shop.client.patch(url, json={"reference": "late", "seen": old})
    assert (paid.status_code, paid.get_json()["code"]) == (409, "changed_elsewhere")


def test_ac7_gst_is_per_line_exclusive_and_none_when_not_registered(db, shop):
    invoice = _draft(shop, lines=[_line(shop, quantity=3, unit_amount="10.00")])
    line = invoice["line_items"][0]
    assert (line["line_amount"], line["tax_amount"], line["tax_type"]) == (30.0, 4.5, "GST15")
    no_gst = _draft(shop, lines=[_line(shop, quantity=3, unit_amount="10.00"), _line(shop, quantity=1, gst=False)])
    assert [(li["tax_type"], li["tax_amount"]) for li in no_gst["line_items"]] == [("GST15", 4.5), ("NONE", 0.0)]
    assert (no_gst["sub_total"], no_gst["total_tax"], no_gst["total"]) == (40.0, 4.5, 44.5)
    assert (invoice["sub_total"], invoice["total_tax"], invoice["total"]) == (30.0, 4.5, 34.5)

    # Half a cent rounds up, per line: 0.03 x 15% = 0.0045 -> 0.00; 0.10 x 15% = 0.015 -> 0.02.
    odd = _draft(
        shop,
        lines=[
            _line(shop, quantity=1, unit_amount="0.10"),
            {"description": "Freight", "quantity": 1, "unit_amount": "0.03"},
        ],
    )
    assert [li["tax_amount"] for li in odd["line_items"]] == [0.02, 0.0]
    assert odd["total_tax"] == 0.02

    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org.id).one()
    settings.gst_registered, settings.gst_number = False, None
    db.commit()
    plain = _draft(shop, lines=[_line(shop, quantity=3, unit_amount="10.00", gst=True)])
    assert (plain["total_tax"], plain["total"]) == (0.0, 30.0)
    # A draft made while registered is fixed at approve with the settings as they are then.
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200, resp.get_json()
    assert (resp.get_json()["invoice"]["total_tax"], resp.get_json()["invoice"]["total"]) == (0.0, 30.0)


def test_lines_validate_and_keep_their_order(shop):
    bad = shop.client.post(
        f"/api/crm/customers/{shop.contact.id}/invoices",
        json={"invoice_date": sales_today().isoformat(), "line_items": [_line(shop, quantity=0)]},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert bad.status_code == 400
    for line in (
        {"description": "x", "quantity": 1, "unit_amount": "1.00001"},
        {"description": "x", "quantity": 1, "unit_amount": "1", "gst": "yes"},
        {"quantity": 1, "unit_amount": "1"},
    ):
        resp = shop.client.post(
            f"/api/crm/customers/{shop.contact.id}/invoices",
            json={"invoice_date": sales_today().isoformat(), "line_items": [line]},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert resp.status_code == 400, line
    lines = [{"description": f"Line {n}", "quantity": 1, "unit_amount": "1"} for n in range(6)]
    invoice = _draft(shop, lines=lines)
    assert [li["description"] for li in invoice["line_items"]] == [f"Line {n}" for n in range(6)]


# --- AC3 ----------------------------------------------------------------------------------------


def test_ac3_every_sales_report_counts_an_approved_biz_e_invoice_and_no_draft_or_void(db, shop):
    from app.features.crm.services import sales_sources
    from app.features.crm.services.crm_service import CRMService
    from app.features.recalls.service import scope_for

    sold = _draft(shop, lines=[_line(shop, quantity=2, unit_amount="50.00")])
    assert shop.client.post(f"/api/crm/invoices/{sold['id']}/approve").status_code == 200
    _draft(shop, lines=[_line(shop, quantity=1, unit_amount="999.00")])  # stays a draft
    voided = _draft(shop, lines=[_line(shop, quantity=1, unit_amount="777.00")])
    assert shop.client.post(f"/api/crm/invoices/{voided['id']}/approve").status_code == 200
    assert shop.client.post(f"/api/crm/invoices/{voided['id']}/void").status_code == 200

    today = sales_today()
    month = today.strftime("%Y-%m")
    monthly = shop.client.get("/api/crm/analytics/monthly-sales?months=2").get_json()["monthly_sales"]
    assert [(r["total"], r["invoice_count"]) for r in monthly if r["month"] == month] == [("100.00", 1)]

    window = f"start_date={today.replace(day=1).isoformat()}&end_date={today.isoformat()}"
    rankings = shop.client.get(f"/api/crm/analytics/rankings?entity=products&{window}").get_json()
    assert rankings["revenue"]["total"] == "100.00"
    products = rankings["rankings"]
    assert [(p["description"], p["total_revenue"]) for p in products] == [(PRODUCT, 100.0)]

    overview = CRMService(db).get_overview(shop.org.id)
    assert [(p["description"], p["total_revenue"]) for p in overview["top_products"]] == [(PRODUCT, 100.0)]
    assert overview["product_sales_summary"]["total_revenue"] == 100.0

    lines, unmapped = sales_sources.sale_lines(db, shop.org.id, today.replace(day=1), today + timedelta(days=1))
    assert unmapped == []
    assert [(sl.source, sl.reference, sl.units, sl.revenue) for sl in lines] == [("bize", "BZ-0001", D("2"), D("100"))]
    assert [s.label for s in sales_sources.connected_sources(db, shop.org.id)] == ["biz-e"]

    _, customers = scope_for(db, shop.org.id, shop.lots[0].id)
    assert [(c["customer_name"], c["quantity"], c["invoices"]) for c in customers] == [
        ("Corner Store", D("2"), ["BZ-0001"])
    ]


# --- AC4, AC5 -----------------------------------------------------------------------------------


def test_ac4_voiding_puts_the_stock_back_on_its_batches_and_a_paid_invoice_cannot_be_voided(db, shop):
    invoice = _draft(shop, lines=[_line(shop, quantity=7)])
    shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert _stock(db, shop) == [D("0"), D("18")]

    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/void")
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["invoice"]["status"] == "VOIDED"
    assert _stock(db, shop) == [D("5"), D("20")]
    assert _allocations(db, shop.org.id) == []
    assert shop.client.post(f"/api/crm/invoices/{invoice['id']}/void").status_code == 409

    paid = _draft(shop, lines=[_line(shop, quantity=1, unit_amount="10.00")])
    shop.client.post(f"/api/crm/invoices/{paid['id']}/approve")
    assert shop.client.post(f"/api/crm/invoices/{paid['id']}/mark-paid", json={"confirm": True}).status_code == 200
    assert shop.client.post(f"/api/crm/invoices/{paid['id']}/void").status_code == 409
    assert _stock(db, shop) == [D("4"), D("20")]


def test_voiding_an_invoice_that_never_took_stock_ends_its_notification(db, shop):
    """Nothing to put back, so no stock event: the invoice's own event has to mark the findings old."""
    db.get(Organisation, shop.org_id).go_live_date = sales_today()
    db.commit()
    invoice = _draft(shop, lines=[_line(shop, quantity=30)])  # 25 units in stock
    approved = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert approved.status_code == 200, approved.get_json()
    assert _allocations(db, shop.org_id) == []
    assert len(sale_alerts(shop.client)) == 1

    voided = shop.client.post(f"/api/crm/invoices/{invoice['id']}/void")
    assert voided.status_code == 200, voided.get_json()
    assert sale_alerts(shop.client) == []


def test_mark_paid_needs_a_confirmation_and_leaves_the_invoice_read_only(db, shop):
    """Founder decision 4: paid is marked by hand, confirmed, and then nothing on the invoice changes."""
    invoice = _draft(shop, lines=[_line(shop, quantity=3, unit_amount="10.00")])  # 34.50
    base = f"/api/crm/invoices/{invoice['id']}"
    assert shop.client.post(f"{base}/mark-paid", json={"confirm": True}).status_code == 409, "a draft can't be paid"
    shop.client.post(f"{base}/approve")

    assert shop.client.post(f"{base}/mark-paid", json={}).status_code == 400
    assert shop.client.post(f"{base}/mark-paid", json={"confirm": "yes"}).status_code == 400
    resp = shop.client.post(f"{base}/mark-paid", json={"confirm": True, "paid_on": sales_today().isoformat()})
    assert resp.status_code == 200, resp.get_json()
    paid = resp.get_json()["invoice"]
    assert (paid["status"], paid["amount_due"], paid["amount_paid"], paid["fully_paid_on_date"]) == (
        "PAID",
        0.0,
        34.5,
        sales_today().isoformat(),
    )
    assert paid["paid_marked_at"] is not None
    stock = _stock(db, shop)
    for method, path, body in (
        ("patch", base, {"reference": "x"}),
        ("patch", base, {"line_items": [_line(shop, quantity=1)]}),
        ("post", f"{base}/void", None),
        ("delete", base, None),
        ("post", f"{base}/mark-paid", {"confirm": True}),
    ):
        resp = getattr(shop.client, method)(path, json=body) if body is not None else getattr(shop.client, method)(path)
        assert resp.status_code == 409, (method, path)
    assert _stock(db, shop) == stock


def test_editing_an_approved_invoice_re_matches_only_the_lines_that_changed(db, shop):
    """Founder decision 3: an invoice can be edited until it is paid; edits re-run stock matching."""
    invoice = _draft(
        shop,
        lines=[_line(shop, quantity=3), {"description": "Freight", "quantity": 1, "unit_amount": "12.00"}],
    )
    base = f"/api/crm/invoices/{invoice['id']}"
    approved = shop.client.post(f"{base}/approve").get_json()["invoice"]
    gin, freight = approved["line_items"]
    freight_line = {"id": freight["id"], "description": "Freight", "quantity": 1, "unit_amount": "12.00"}
    assert _stock(db, shop) == [D("2"), D("20")]
    before = _allocations(db, shop.org.id)

    # A price-only edit keeps the line's match exactly as it is.
    resp = shop.client.patch(
        base, json={"line_items": [{**_line(shop, quantity=3, unit_amount="12.00"), "id": gin["id"]}, freight_line]}
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["invoice"]
    assert (body["status"], body["invoice_number"], body["sub_total"]) == ("AUTHORISED", "BZ-0001", 48.0)
    assert body["amount_due"] == body["total"] == 55.2
    assert _allocations(db, shop.org.id) == before

    # More gin: the line gives its 3 back and takes 7, oldest batch first; its key is unchanged.
    resp = shop.client.patch(base, json={"line_items": [{**_line(shop, quantity=7), "id": gin["id"]}, freight_line]})
    assert resp.status_code == 200, resp.get_json()
    assert _stock(db, shop) == [D("0"), D("18")]
    key = (f"bize:{invoice['id']}", f"bize:{gin['id']}")
    assert _allocations(db, shop.org.id) == sorted([(*key, shop.lots[0].id, D("5")), (*key, shop.lots[1].id, D("2"))])

    # Removing the gin line puts all its stock back.
    resp = shop.client.patch(base, json={"line_items": [freight_line]})
    assert resp.status_code == 200, resp.get_json()
    assert _stock(db, shop) == [D("5"), D("20")]
    assert _allocations(db, shop.org.id) == []

    # A line id from another invoice is refused, and nothing moves.
    other = _draft(shop)
    resp = shop.client.patch(base, json={"line_items": [{**_line(shop), "id": other["line_items"][0]["id"]}]})
    assert resp.status_code == 400
    assert _stock(db, shop) == [D("5"), D("20")]


# --- AC6 ----------------------------------------------------------------------------------------


def test_ac6_concurrent_approvals_never_share_a_number_and_a_void_keeps_its_number(db, shop):
    drafts = [_draft(shop, lines=[_line(shop, quantity=1)]) for _ in range(3)]
    org_id = shop.org.id
    numbers, errors = [], []
    barrier = threading.Barrier(3)

    def approve(invoice_id):
        with shop.app.app_context():
            session = db_session()
            try:
                barrier.wait()
                invoice, _ = BizeInvoiceService(session).approve(org_id, invoice_id, None)
                numbers.append(invoice.invoice_number)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
            finally:
                session.close()
                db_session.remove()

    threads = [threading.Thread(target=approve, args=(UUID_(d["id"]),)) for d in drafts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert sorted(numbers) == ["BZ-0001", "BZ-0002", "BZ-0003"]

    shop.client.post(f"/api/crm/invoices/{drafts[2]['id']}/void")
    after = _draft(shop, lines=[_line(shop, quantity=1)])
    resp = shop.client.post(f"/api/crm/invoices/{after['id']}/approve").get_json()["invoice"]
    assert resp["invoice_number"] == "BZ-0004", "a voided number is never given again"

    # The database refuses a second biz-e invoice with a number already used in the org.
    db.expire_all()
    dup_id = uuid4()
    db.add(
        XeroInvoice(id=dup_id, org_id=org_id, source="bize", xero_invoice_id=f"bize:{dup_id}", invoice_number="BZ-0001")
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def UUID_(value):  # noqa: N802 - a tiny local alias, read as the type it builds
    from uuid import UUID

    return UUID(str(value))


# --- AC9 ----------------------------------------------------------------------------------------


def test_ac9_another_org_gets_404_for_every_action_and_cannot_use_this_orgs_product(db, shop, flask_app):  # noqa: F811
    invoice = _draft(shop)
    other = OrganisationFactory()
    db.commit()
    try:
        stranger = user_client(db, flask_app, other)
        base = f"/api/crm/invoices/{invoice['id']}"
        for method, path, body in (
            ("get", base, None),
            ("patch", base, {"reference": "x"}),
            ("delete", base, None),
            ("post", f"{base}/approve", None),
            ("post", f"{base}/void", None),
            ("post", f"{base}/mark-paid", {"confirm": True}),
            (
                "post",
                f"/api/crm/customers/{shop.contact.id}/invoices",
                {"line_items": [{"description": "x", "quantity": 1, "unit_amount": 1}]},
            ),
        ):
            # Every write sends a key, so the refusal is the one under test, not a missing key.
            key = {"Idempotency-Key": str(uuid4())}
            resp = (
                getattr(stranger, method)(path, json=body, headers=key)
                if body is not None
                else getattr(stranger, method)(path, headers=key)
            )
            assert resp.status_code == 404, (method, path, resp.get_json())

        # The service's own org filter, without the request's global tenant filter behind it.
        service = BizeInvoiceService(db)
        for call in (
            lambda: service.update(other.id, UUID_(invoice["id"]), {"reference": "x"}, None, can_approve=True),
            lambda: service.approve(other.id, UUID_(invoice["id"]), None),
            lambda: service.void(other.id, UUID_(invoice["id"]), None),
            lambda: service.mark_paid(other.id, UUID_(invoice["id"]), {"confirm": True}, None),
            lambda: service.delete_draft(other.id, UUID_(invoice["id"]), None),
        ):
            with pytest.raises(bize_invoices.InvoiceNotFoundError):
                call()
            db.rollback()

        their_contact = XeroContact(org_id=other.id, source="bize", name="Their Shop")
        db.add(their_contact)
        db.commit()
        resp = stranger.post(
            f"/api/crm/customers/{their_contact.id}/invoices",
            json={"line_items": [{"product_mapping_id": str(shop.mapping.id), "quantity": 1, "unit_amount": 1}]},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert resp.status_code == 400 and "product not found" in resp.get_json()["error"]
        db.expire_all()
        assert db.query(XeroInvoice).filter(XeroInvoice.id == UUID_(invoice["id"])).one().status == "DRAFT"

        # And the database itself refuses a line pointing at another org's mapping.
        theirs_id = uuid4()
        db.add(XeroInvoice(id=theirs_id, org_id=other.id, source="bize", xero_invoice_id=f"bize:{theirs_id}"))
        db.flush()
        db.add(XeroInvoiceLineItem(org_id=other.id, invoice_id=theirs_id, product_mapping_id=shop.mapping.id))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    finally:
        _drop_org(db, other.id)


# --- AC10 ---------------------------------------------------------------------------------------


def test_ac10_view_only_users_can_read_but_not_change_and_settings_need_manage(db, shop, flask_app):  # noqa: F811
    invoice = _draft(shop)
    viewer = user_client(db, flask_app, shop.org, permissions=["sales.view"])
    base = f"/api/crm/invoices/{invoice['id']}"
    assert viewer.get(base).status_code == 200
    assert viewer.get("/api/crm/invoice-settings").status_code == 200
    for method, path, body in (
        ("post", f"/api/crm/customers/{shop.contact.id}/invoices", {"line_items": [_line(shop)]}),
        ("patch", base, {"reference": "x"}),
        ("delete", base, None),
        ("post", f"{base}/approve", None),
        ("post", f"{base}/void", None),
        ("post", f"{base}/mark-paid", {"confirm": True}),
        ("put", "/api/crm/invoice-settings", {"legal_name": "x"}),
    ):
        # Every write sends a key, so the refusal is the one under test, not a missing key.
        key = {"Idempotency-Key": str(uuid4())}
        resp = (
            getattr(viewer, method)(path, json=body, headers=key)
            if body is not None
            else getattr(viewer, method)(path, headers=key)
        )
        assert resp.status_code == 403, (method, path)

    # Founder decision 7: approving needs its own permission. A role that can record sales but not
    # approve can make and edit the draft and no more.
    recorder = user_client(db, flask_app, shop.org, permissions=["sales.view", "sales.record"])
    assert recorder.patch(base, json={"reference": "checked"}).status_code == 200
    assert recorder.post(f"{base}/approve").status_code == 403
    seller = user_client(db, flask_app, shop.org, role=UserRole.SALES)
    assert seller.post(f"{base}/approve").status_code == 200, "the Sales role is granted approve"
    assert seller.put("/api/crm/invoice-settings", json={"legal_name": "x"}).status_code == 403


# --- AC16, settings -----------------------------------------------------------------------------


def test_ac16_approve_waits_for_settings_and_for_a_running_sync_and_changes_nothing(db, shop, monkeypatch):
    from app.features.xero_sync.services.org_lock import _LOCK_NAMESPACE, org_lock_key

    invoice = _draft(shop, lines=[_line(shop, quantity=2)])
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org.id).one()
    settings.gst_registered = None
    db.commit()
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert (resp.status_code, resp.get_json()["error"]) == (409, "Set up invoice details first")

    settings.gst_registered = True
    db.commit()
    monkeypatch.setattr(bize_invoices, "SYNC_LOCK_WAIT_MS", 200)
    params = {"ns": _LOCK_NAMESPACE, "key": org_lock_key(shop.org.id)}
    with db.get_bind().connect() as sync:
        assert sync.execute(text("SELECT pg_try_advisory_lock(:ns, :key)"), params).scalar()
        try:
            resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
            assert (resp.status_code, resp.get_json()["error"]) == (409, "A sync is running, try again in a moment")
        finally:
            sync.execute(text("SELECT pg_advisory_unlock(:ns, :key)"), params)
            sync.commit()

    db.expire_all()
    stored = db.get(XeroInvoice, UUID_(invoice["id"]))
    assert (stored.status, stored.invoice_number) == ("DRAFT", None)
    assert db.get(SalesInvoiceSettings, settings.id).next_number == 1, "no number consumed"
    assert _stock(db, shop) == [D("5"), D("20")], "no stock moved"
    lock_timeout = db.execute(text("SELECT current_setting('lock_timeout')")).scalar()
    assert lock_timeout == "0", "the wait never leaks into the session"

    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200 and resp.get_json()["invoice"]["invoice_number"] == "BZ-0001"


def test_settings_validate_and_numbering_locks_once_an_invoice_is_approved(db, flask_app, xero_calls):  # noqa: F811
    org = OrganisationFactory()
    db.commit()
    try:
        admin = user_client(db, flask_app, org)
        blank = admin.get("/api/crm/invoice-settings").get_json()["settings"]
        assert (blank["configured"], blank["next_invoice_number"], blank["ready_to_approve"]) == (
            False,
            "BZ-0001",
            False,
        )
        assert admin.put("/api/crm/invoice-settings", json={"gst_registered": True}).status_code == 400
        assert admin.put("/api/crm/invoice-settings", json={"gst_number": "12"}).status_code == 400
        ok = admin.put(
            "/api/crm/invoice-settings",
            json={"legal_name": "Acme Ltd", "gst_registered": False, "number_prefix": "INV-", "next_number": 120},
        )
        assert ok.status_code == 200, ok.get_json()
        assert ok.get_json()["settings"]["next_invoice_number"] == "INV-0120"
        assert ok.get_json()["settings"]["ready_to_approve"] is True

        contact = XeroContact(org_id=org.id, source="bize", name="Buyer")
        db.add(contact)
        db.commit()
        made = admin.post(
            f"/api/crm/customers/{contact.id}/invoices",
            json={
                "due_date": (sales_today() + timedelta(days=7)).isoformat(),
                "line_items": [{"description": "Freight", "quantity": 1, "unit_amount": "5"}],
            },
            headers={"Idempotency-Key": str(uuid4())},
        ).get_json()["invoice"]
        assert (
            admin.post(f"/api/crm/invoices/{made['id']}/approve").get_json()["invoice"]["invoice_number"] == "INV-0120"
        )
        assert admin.put("/api/crm/invoice-settings", json={"next_number": 1}).status_code == 409
        assert admin.put("/api/crm/invoice-settings", json={"number_prefix": "BZ-"}).status_code == 409
        assert admin.put("/api/crm/invoice-settings", json={"legal_name": "Acme Holdings Ltd"}).status_code == 200
    finally:
        _drop_org(db, org.id)


def test_due_date_defaults_from_settings_and_is_required_to_approve(db, shop):
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org.id).one()
    settings.default_due_days = None
    db.commit()
    no_due = _draft(shop)
    assert no_due["due_date"] is None
    assert shop.client.post(f"/api/crm/invoices/{no_due['id']}/approve").status_code == 400
    settings.default_due_days = 20
    db.commit()
    with_due = _draft(shop, invoice_date="2026-12-01")
    assert with_due["due_date"] == "2026-12-21"


def test_drafts_delete_but_approved_invoices_do_not(shop):
    draft = _draft(shop)
    assert shop.client.delete(f"/api/crm/invoices/{draft['id']}").status_code == 200
    assert shop.client.get(f"/api/crm/invoices/{draft['id']}").status_code == 404
    issued = _draft(shop)
    shop.client.post(f"/api/crm/invoices/{issued['id']}/approve")
    assert shop.client.delete(f"/api/crm/invoices/{issued['id']}").status_code == 409


def test_a_product_on_a_biz_e_line_cannot_be_deleted_and_matching_uses_the_line_product(db, shop):
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    _draft(shop)
    assert shop.client.delete(f"/api/crm/product-mappings/{shop.mapping.id}").status_code == 409
    line = SimpleNamespace(description="Anything at all", item_code=None, product_mapping_id=shop.mapping.id)
    other = SimpleNamespace(id=uuid4(), xero_description_pattern="Anything at all", match_type="exact")
    assert SalesTraceabilityService._find_mapping(line, [other, shop.mapping], True) is shop.mapping
    assert SalesTraceabilityService._find_mapping(line, [other], True) is None, "a product turned off is never guessed"
    unpicked = SimpleNamespace(description="Anything at all", item_code=None, product_mapping_id=None)
    assert SalesTraceabilityService._find_mapping(unpicked, [other], True) is other


def test_pdf_and_view_of_a_biz_e_invoice_are_made_in_biz_e_without_calling_xero(shop, xero_calls):
    # SALES-NX-PRINT: biz-e draws the PDF and serves the print page; Xero is never asked.
    invoice = _draft(shop)
    pdf = shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf")
    assert pdf.status_code == 200 and pdf.data[:5] == b"%PDF-"
    view = shop.client.get(f"/api/crm/invoices/{invoice['id']}/view-url")
    assert view.status_code == 200 and view.get_json()["view_url"] == f"/crm/invoices/{invoice['id']}/print"
    assert xero_calls == []


# --- who may approve, and change an approved invoice (founder, 2026-12-22) ------------------------


def test_admin_and_sales_may_approve_and_the_other_roles_may_not():
    from app.core.security.access_policy import ROLE_PERMISSIONS

    holders = {role for role, permissions in ROLE_PERMISSIONS.items() if "sales.invoice.approve" in permissions}
    assert holders == {UserRole.ADMIN, UserRole.SALES}
    assert "sales.record" in ROLE_PERMISSIONS[UserRole.MEMBER], "Staff still make drafts and mark invoices paid"


def test_staff_make_drafts_but_cannot_approve_or_change_an_approved_invoice(db, shop):
    staff = user_client(db, shop.app, shop.org, role=UserRole.MEMBER)
    invoice = _draft(shop, client=staff, lines=[_line(shop, quantity=2)])
    url = f"/api/crm/invoices/{invoice['id']}"
    assert staff.patch(url, json={"reference": "PO 1"}).status_code == 200, "a draft is theirs to edit"
    assert staff.post(f"{url}/approve").status_code == 403
    assert _stock(db, shop) == [D("5"), D("20")]

    sales = user_client(db, shop.app, shop.org, role=UserRole.SALES)
    assert sales.post(f"{url}/approve").status_code == 200
    assert _stock(db, shop) == [D("3"), D("20")]

    refused = staff.patch(url, json={"reference": "PO 2", "line_items": [_line(shop, quantity=4)]})
    assert refused.status_code == 403
    assert "approve" in refused.get_json()["error"]
    assert staff.post(f"{url}/void").status_code == 403
    db.expire_all()
    stored = db.get(XeroInvoice, UUID_(invoice["id"]))
    assert (stored.status, stored.reference) == ("AUTHORISED", "PO 1")
    assert _stock(db, shop) == [D("3"), D("20")], "nothing moved"

    assert sales.patch(url, json={"reference": "PO 3"}).status_code == 200
    assert staff.post(f"{url}/mark-paid", json={"confirm": True}).status_code == 200


def test_sales_can_void_an_approved_invoice(db, shop):
    sales = user_client(db, shop.app, shop.org, role=UserRole.SALES)
    invoice = _draft(shop, lines=[_line(shop, quantity=2)])
    assert sales.post(f"/api/crm/invoices/{invoice['id']}/approve").status_code == 200
    assert sales.post(f"/api/crm/invoices/{invoice['id']}/void").status_code == 200
    assert _stock(db, shop) == [D("5"), D("20")]


# --- AC14: the migration ------------------------------------------------------------------------


def test_ac14_upgrade_keeps_xero_rows_as_they_were_and_downgrade_refuses_while_biz_e_invoices_exist(db, monkeypatch):
    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_invoices_001")
    schema = "nxinv_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            for ddl in (
                "CREATE TABLE organisations(id uuid PRIMARY KEY)",
                "CREATE TABLE users(id uuid PRIMARY KEY)",
                "CREATE TABLE product_mappings(id uuid PRIMARY KEY, org_id uuid NOT NULL, UNIQUE(org_id, id))",
                "CREATE TABLE xero_invoices(id uuid PRIMARY KEY, org_id uuid NOT NULL, xero_invoice_id varchar(100) NOT NULL,"
                " xero_tenant_id varchar(100) NOT NULL, invoice_number varchar(100))",
                "CREATE TABLE xero_invoice_line_items(id uuid PRIMARY KEY, org_id uuid NOT NULL, invoice_id uuid NOT NULL)",
            ):
                connection.execute(text(ddl))
            ids = {"org": uuid4(), "inv": uuid4(), "bize": uuid4()}
            connection.execute(text("INSERT INTO organisations VALUES (:org)"), ids)
            connection.execute(
                text("INSERT INTO xero_invoices VALUES (:inv, :org, 'xero-abc', 'tenant-1', 'INV-1')"), ids
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            row = connection.execute(text("SELECT source, xero_invoice_id, xero_tenant_id FROM xero_invoices")).one()
            assert tuple(row) == ("xero", "xero-abc", "tenant-1")
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("INSERT INTO xero_invoices(id, org_id, xero_invoice_id) VALUES (:bize, :org, 'x')"), ids
                )

            connection.execute(
                text(
                    "INSERT INTO xero_invoices(id, org_id, xero_invoice_id, source) VALUES (:bize, :org, 'bize:1', 'bize')"
                ),
                ids,
            )
            with pytest.raises(RuntimeError, match="issued in Biz-E"):
                migration.downgrade()
            connection.execute(text("DELETE FROM xero_invoices WHERE source = 'bize'"))
            migration.downgrade()
            nullable = connection.execute(
                text(
                    "SELECT is_nullable FROM information_schema.columns WHERE table_schema = :s"
                    " AND table_name = 'xero_invoices' AND column_name = 'xero_tenant_id'"
                ),
                {"s": schema},
            ).scalar()
            assert nullable == "NO"
            assert connection.execute(text("SELECT xero_invoice_id FROM xero_invoices")).scalar() == "xero-abc"
        finally:
            transaction.rollback()


def test_custom_roles_that_record_sales_are_granted_invoice_approve_and_downgrade_takes_it_back(db, monkeypatch):
    """Founder decision 7: sales_nx_invoices_002 gives sales.invoice.approve to custom roles holding
    sales.record, never to Auditor-based ones; the downgrade removes only that string."""
    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_invoices_002")
    schema = "nxinv_roles_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text("CREATE TABLE org_roles(name text PRIMARY KEY, base_role text, permissions jsonb)"))
            connection.execute(
                text(
                    "INSERT INTO org_roles VALUES"
                    " ('seller', 'member', '[\"sales.view\", \"sales.record\"]'),"
                    " ('viewer', 'member', '[\"sales.view\"]'),"
                    " ('auditor', 'auditor', '[\"sales.record\"]'),"
                    " ('has_it', 'member', '[\"sales.invoice.approve\", \"sales.record\"]')"
                )
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            def roles():
                rows = connection.execute(text("SELECT name, permissions FROM org_roles")).all()
                return {name: sorted(perms) for name, perms in rows}

            migration.upgrade()
            migration.upgrade()  # safe to re-run
            assert roles() == {
                "seller": ["sales.invoice.approve", "sales.record", "sales.view"],
                "viewer": ["sales.view"],
                "auditor": ["sales.record"],
                "has_it": ["sales.invoice.approve", "sales.record"],
            }
            migration.downgrade()
            assert roles() == {
                "seller": ["sales.record", "sales.view"],
                "viewer": ["sales.view"],
                "auditor": ["sales.record"],
                "has_it": ["sales.record"],
            }
        finally:
            transaction.rollback()


def test_erasing_a_closed_account_removes_its_biz_e_invoices(db, shop):
    """ACCOUNT-CLOSE: the erase walks the live schema, so the native-invoice tables go with the rest."""
    from app.features.account_closure import erase

    invoice = _draft(shop)
    assert shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve").status_code == 200
    db.expire_all()
    before = erase.org_row_counts(db, erase.live_schema(db), shop.org_id)
    assert {"xero_invoices", "sales_invoice_settings", "sales_fifo_allocations"} <= {
        t.removeprefix("crm_") for t in before
    }, sorted(before)
    try:
        erase.delete_org(db, shop.org_id)
        assert erase.org_row_counts(db, erase.live_schema(db), shop.org_id) == {}
    finally:
        db.rollback()  # the fixture removes the org itself
