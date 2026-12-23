"""Biz-E credit notes against what can change around them (!852 review, SALES-NX-CREDITS).

* a credit note and the goods returned against it never disagree, however void and return interleave;
* the sale line a unit came back from is counted once, whether the return names the sale or the credit;
* approving a draft checks it against the invoice as it is now, not as it was when drafted;
* a multipack is credited by the case but comes back by the unit;
* an explicit sale line must be the credited product;
* a credit follows the GST registration its invoice was issued under, whatever the settings say now.

Two-connection tests hold one transaction open on a real PostgreSQL connection while another runs.
"""

from __future__ import annotations

import importlib
import threading
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import text

from app.core.db import db_session
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.bize_credit_notes import BizeCreditNoteService
from app.features.crm.services.sales_returns import record_return
from tests.product_outputs import link_product
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_credit_notes import (  # noqa: F401 -- fixture re-exports
    _approve,
    _credit,
    _credit_line,
    _pending,
    _sold,
    db,
    shop,
    xero_calls,
)
from tests.test_sales_bize_invoices import _draft, _line, _stock

D = Decimal
WAIT = 1.5  # long enough for an unblocked statement to finish; a blocked one is still waiting


@pytest.fixture(autouse=True)
def _clear_holds(db, shop):  # noqa: F811
    """A damaged return puts its lot on hold; the hold goes before the org's lots do."""
    yield
    from app.core.db.models.lot_hold import LotHold

    db.rollback()
    db.query(SalesReturn).filter(SalesReturn.org_id == shop.org_id).delete(synchronize_session=False)
    db.query(LotHold).filter(LotHold.org_id == shop.org_id).delete(synchronize_session=False)
    db.commit()


def _returns(db, shop):  # noqa: F811
    db.expire_all()
    return db.query(SalesReturn).filter(SalesReturn.org_id == shop.org_id).all()


def _allocation_ids(db, shop, invoice) -> list[UUID]:  # noqa: F811
    db.expire_all()
    return [
        a.id
        for a in db.query(SalesFifoAllocation)
        .filter(
            SalesFifoAllocation.org_id == shop.org_id,
            SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"],
        )
        .order_by(SalesFifoAllocation.created_at, SalesFifoAllocation.id)
    ]


def _in_worker(shop, work, outcome: list, *, release: threading.Event | None = None):  # noqa: F811
    """Run ``work(session)`` on its own connection. With ``release``, hold the transaction open (its
    locks and uncommitted rows in place) until it is set, then commit."""

    def run():
        with shop.app.app_context():
            session = db_session()
            try:
                if release is not None:
                    real_commit = session.commit

                    def held_commit():
                        session.flush()
                        outcome.append("holding")
                        release.wait(30)
                        real_commit()

                    session.commit = held_commit
                value = work(session)
                session.commit()
                outcome.append(("ok", value))
            except Exception as exc:  # noqa: BLE001 - asserted by the caller
                session.rollback()
                outcome.append(("error", type(exc).__name__, getattr(exc, "message", None) or str(exc)))
            finally:
                session.close()
                db_session.remove()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _wait_for(outcome: list, item, timeout=30):
    for _ in range(int(timeout / 0.05)):
        if item in outcome:
            return
        threading.Event().wait(0.05)
    raise AssertionError(f"never reached {item!r}: {outcome!r}")


def _return(shop, condition="resaleable", quantity=1, **ids):  # noqa: F811
    def work(session):
        ret = record_return(
            session,
            shop.org_id,
            None,
            condition=condition,
            quantity=quantity,
            received_on=sales_today(),
            **ids,
        )
        return ret.id

    return work


# --- void and return (blocker 1) ----------------------------------------------------------------


def test_a_return_held_open_makes_the_void_wait_and_then_refuse(db, shop):  # noqa: F811
    invoice = _sold(shop, quantity=1)
    note = _approve(shop, _credit(shop, invoice))
    line_id = UUID(_pending(shop)[0]["line_id"])

    first, second = [], []
    release = threading.Event()
    returning = _in_worker(shop, _return(shop, credit_note_line_id=line_id), first, release=release)
    _wait_for(first, "holding")

    voiding = _in_worker(
        shop, lambda s: BizeCreditNoteService(s).void(shop.org_id, UUID(note["id"]), None).status, second
    )
    voiding.join(WAIT)
    assert second == [], "the void went ahead while a return against the credit was uncommitted"
    release.set()
    returning.join(30)
    voiding.join(30)

    assert first[-1][0] == "ok", first
    assert second == [
        (
            "error",
            "InvoiceConflictError",
            "Customer returns are recorded against this credit note, so it can't be voided",
        )
    ]
    db.expire_all()
    assert db.get(XeroCreditNote, UUID(note["id"])).status == "AUTHORISED"
    assert len(_returns(db, shop)) == 1


def test_a_void_held_open_makes_the_return_wait_and_then_refuse(db, shop):  # noqa: F811
    invoice = _sold(shop, quantity=1)
    note = _approve(shop, _credit(shop, invoice))
    line_id = UUID(_pending(shop)[0]["line_id"])

    first, second = [], []
    release = threading.Event()
    voiding = _in_worker(
        shop,
        lambda s: BizeCreditNoteService(s).void(shop.org_id, UUID(note["id"]), None).status,
        first,
        release=release,
    )
    _wait_for(first, "holding")

    returning = _in_worker(shop, _return(shop, credit_note_line_id=line_id), second)
    returning.join(WAIT)
    assert second == [], "the return went ahead while the credit's void was uncommitted"
    release.set()
    voiding.join(30)
    returning.join(30)

    assert first[-1] == ("ok", "VOIDED"), first
    assert second and second[0][0] == "error" and second[0][1] == "LookupError", second
    assert _returns(db, shop) == []
    assert _stock(db, shop) == [D("4"), D("20")], "nothing came back against a void credit"


# --- one sold unit, two returns (blocker 2) -----------------------------------------------------


def test_a_credit_return_waits_for_an_invoice_return_on_the_same_sale_line(db, shop):  # noqa: F811
    invoice = _sold(shop, quantity=1)
    _approve(shop, _credit(shop, invoice))
    line_id = UUID(_pending(shop)[0]["line_id"])
    [allocation_id] = _allocation_ids(db, shop, invoice)

    first, second = [], []
    release = threading.Event()
    by_sale = _in_worker(shop, _return(shop, "damaged", allocation_id=allocation_id), first, release=release)
    _wait_for(first, "holding")

    by_credit = _in_worker(shop, _return(shop, "damaged", credit_note_line_id=line_id), second)
    by_credit.join(WAIT)
    assert second == [], "the credit's return read the sale line while another return held it"
    release.set()
    by_sale.join(30)
    by_credit.join(30)

    assert first[-1][0] == "ok", first
    assert second == [("error", "ReturnError", "Everything sold on the credited invoice has already come back")]
    assert len(_returns(db, shop)) == 1, "one sold unit came back twice"


# --- approving a stale draft (major 3) ----------------------------------------------------------


def test_approving_refuses_a_draft_whose_product_left_the_invoice(db, shop):  # noqa: F811
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice)
    edit = shop.client.patch(
        f"/api/crm/invoices/{invoice['id']}",
        json={"line_items": [{"description": "Consulting", "quantity": 3, "unit_amount": "10.00"}]},
    )
    assert edit.status_code == 200, edit.get_json()

    error = _approve(shop, draft, status=409)["error"]
    assert "changed since this credit note was drafted" in error and "isn't on the invoice" in error
    db.expire_all()
    assert db.query(SalesInvoiceSettings).filter_by(org_id=shop.org_id).one().next_credit_note_number == 1


def test_approving_refuses_a_draft_for_the_invoices_former_customer_until_it_is_saved_again(db, shop):  # noqa: F811
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice)
    other = XeroContact(org_id=shop.org_id, source="bize", name="Other Store")
    db.add(other)
    db.commit()
    edit = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"contact_id": str(other.id)})
    assert edit.status_code == 200, edit.get_json()

    error = _approve(shop, draft, status=409)["error"]
    assert "changed since this credit note was drafted" in error and "customer" in error

    saved = shop.client.patch(f"/api/crm/credit-notes/{draft['id']}", json={})
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["credit_note"]["contact_id"] == str(other.id)
    assert _approve(shop, draft)["contact_id"] == str(other.id)


def test_approving_refuses_a_draft_dated_before_its_invoice_now_is(db, shop):  # noqa: F811
    today = sales_today()
    invoice = _sold(shop, quantity=3, invoice_date=(today - timedelta(days=10)).isoformat())
    draft = _credit(shop, invoice, date=(today - timedelta(days=5)).isoformat())
    edit = shop.client.patch(
        f"/api/crm/invoices/{invoice['id']}", json={"invoice_date": (today - timedelta(days=2)).isoformat()}
    )
    assert edit.status_code == 200, edit.get_json()

    error = _approve(shop, draft, status=409)["error"]
    assert "changed since this credit note was drafted" in error and "dated before" in error


# --- multipacks (major 4) -----------------------------------------------------------------------


def test_a_credited_case_comes_back_as_its_units(db, shop):  # noqa: F811
    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    invoice = _sold(shop, quantity=1, unit_amount="30.00")  # one case of three
    assert _stock(db, shop) == [D("2"), D("20")]
    _approve(shop, _credit(shop, invoice, lines=[_credit_line(shop, quantity=1, unit_amount="30.00")]))

    [pending] = _pending(shop)
    assert (pending["quantity"], pending["units"], pending["returned"]) == ("1.0000", "3", "0")

    one = shop.client.post(
        "/api/crm/returns", json={"credit_note_line_id": pending["line_id"], "condition": "resaleable", "quantity": 1}
    )
    assert one.status_code == 201, one.get_json()
    assert len(_pending(shop)) == 1, "two bottles of the case are still to come back"

    rest = shop.client.post(
        "/api/crm/returns", json={"credit_note_line_id": pending["line_id"], "condition": "resaleable", "quantity": 2}
    )
    assert rest.status_code == 201, rest.get_json()
    assert _stock(db, shop) == [D("5"), D("20")]
    assert _pending(shop) == []
    more = shop.client.post(
        "/api/crm/returns", json={"credit_note_line_id": pending["line_id"], "condition": "resaleable", "quantity": 1}
    )
    assert more.status_code == 400, more.get_json()


def _two_cases_sold_one_credited(db, shop):  # noqa: F811
    """Two cases of three sold (six bottles), one case credited: three bottles may come back."""
    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    invoice = _sold(shop, quantity=2, unit_amount="30.00")
    _approve(shop, _credit(shop, invoice, lines=[_credit_line(shop, quantity=1, unit_amount="30.00")]))
    [pending] = _pending(shop)
    assert pending["units"] == "3"
    return mapping, pending["line_id"]


def _set_pack_size(db, mapping, size):  # noqa: F811
    mapping.units_per_line = size
    db.commit()


def _bring_back(shop, line_id, quantity):  # noqa: F811
    return shop.client.post(
        "/api/crm/returns", json={"credit_note_line_id": line_id, "condition": "resaleable", "quantity": quantity}
    )


def test_a_bigger_pack_size_set_after_the_credit_does_not_let_more_come_back(db, shop):  # noqa: F811
    mapping, line_id = _two_cases_sold_one_credited(db, shop)
    _set_pack_size(db, mapping, 4)

    [pending] = _pending(shop)
    assert pending["units"] == "3", "the credit was for a case of three, whatever a case is now"
    four = _bring_back(shop, line_id, 4)
    assert four.status_code == 400, four.get_json()
    assert "Only 3 more" in four.get_json()["error"]
    three = _bring_back(shop, line_id, 3)
    assert three.status_code == 201, three.get_json()
    assert _pending(shop) == []
    assert _bring_back(shop, line_id, 1).status_code == 400


def test_a_smaller_pack_size_set_after_the_credit_keeps_the_rest_pending(db, shop):  # noqa: F811
    mapping, line_id = _two_cases_sold_one_credited(db, shop)
    _set_pack_size(db, mapping, 1)

    one = _bring_back(shop, line_id, 1)
    assert one.status_code == 201, one.get_json()
    [pending] = _pending(shop)
    assert (pending["units"], pending["returned"]) == ("3", "1.0000"), "two bottles of the case are still to come"
    rest = _bring_back(shop, line_id, 2)
    assert rest.status_code == 201, rest.get_json()
    assert _pending(shop) == []


def _two_cases_sold_then_pack_size_changed(db, shop, size):  # noqa: F811
    """Two cases of three sold; the pack size is then edited to ``size`` BEFORE one case is credited
    and approved. The credit is for a case as that invoice sold it: three bottles (!852 re-check)."""
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    invoice = _sold(shop, quantity=2, unit_amount="30.00")
    [sale_line] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])).all()
    assert sale_line.units_per_line == 3, "the invoice line records its pack size when the invoice is approved"
    _set_pack_size(db, mapping, size)
    _approve(shop, _credit(shop, invoice, lines=[_credit_line(shop, quantity=1, unit_amount="30.00")]))
    [pending] = _pending(shop)
    assert pending["units"] == "3", "a credited case is the case the invoice sold, whatever a case is now"
    return pending["line_id"]


def _stock_total(db, shop):  # noqa: F811
    return sum(_stock(db, shop), D("0"))


def test_a_bigger_pack_size_set_between_sale_and_credit_brings_back_only_the_case_sold(db, shop):  # noqa: F811
    line_id = _two_cases_sold_then_pack_size_changed(db, shop, 4)
    before = _stock_total(db, shop)

    four = _bring_back(shop, line_id, 4)
    assert four.status_code == 400, four.get_json()
    assert "Only 3 more" in four.get_json()["error"]
    three = _bring_back(shop, line_id, 3)
    assert three.status_code == 201, three.get_json()
    assert _stock_total(db, shop) == before + 3, "three bottles restocked, not four"
    assert _pending(shop) == []
    assert _bring_back(shop, line_id, 1).status_code == 400


def test_a_smaller_pack_size_set_between_sale_and_credit_keeps_the_rest_pending(db, shop):  # noqa: F811
    line_id = _two_cases_sold_then_pack_size_changed(db, shop, 1)

    one = _bring_back(shop, line_id, 1)
    assert one.status_code == 201, one.get_json()
    [pending] = _pending(shop)
    assert (pending["units"], pending["returned"]) == ("3", "1.0000"), "two bottles of the case are still due"
    rest = _bring_back(shop, line_id, 2)
    assert rest.status_code == 201, rest.get_json()
    assert _pending(shop) == []


def test_a_draft_invoice_line_records_no_pack_size_until_approved(db, shop):  # noqa: F811
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    draft = _draft(shop, lines=[_line(shop, quantity=1)])
    [row] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(draft["id"])).all()
    assert row.units_per_line is None
    _set_pack_size(db, mapping, 6)
    assert shop.client.post(f"/api/crm/invoices/{draft['id']}/approve").status_code == 200
    db.expire_all()
    assert db.get(XeroInvoiceLineItem, row.id).units_per_line == 6, "fixed at approve, as it is then"


def test_an_approved_line_keeps_its_pack_size_unless_its_sale_is_matched_again(db, shop):  # noqa: F811
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    invoice = _sold(shop, quantity=1, unit_amount="30.00")
    [row] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])).all()
    _set_pack_size(db, mapping, 2)

    def edit(**changes):
        line = {"id": str(row.id), **_line(shop, quantity=1, unit_amount="30.00"), **changes}
        resp = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": [line]})
        assert resp.status_code == 200, resp.get_json()
        db.expire_all()
        return db.get(XeroInvoiceLineItem, row.id).units_per_line

    assert edit(unit_amount="31.00") == 3, "a price edit takes no stock again, so the case stays a case of three"
    assert edit(quantity=2) == 2, "a quantity edit matches the sale again, at the pack size as it is now"


def test_a_product_sold_at_two_pack_sizes_on_one_invoice_is_not_credited_by_guess(db, shop):  # noqa: F811
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    invoice = _sold(shop, quantity=1, unit_amount="30.00")
    [row] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])).all()
    _set_pack_size(db, mapping, 2)
    lines = [
        {"id": str(row.id), **_line(shop, quantity=1, unit_amount="30.00")},
        _line(shop, quantity=1, unit_amount="20.00"),  # added after the edit: a case of two
    ]
    edit = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": lines})
    assert edit.status_code == 200, edit.get_json()
    draft = _credit(shop, invoice, lines=[_credit_line(shop, quantity=1, unit_amount="20.00")])
    refused = _approve(shop, draft, status=409)
    assert "packs of 2 and 3" in refused["error"]
    assert _pending(shop) == []


def _two_cases_sold_then_shrunk(db, shop):  # noqa: F811
    """Two cases of three sold (six bottles out), then the pack size is set to one bottle a case."""
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    before = _stock_total(db, shop)
    invoice = _sold(shop, quantity=2, unit_amount="30.00")
    assert _stock_total(db, shop) == before - 6
    [row] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])).all()
    _set_pack_size(db, mapping, 1)
    return invoice, row.id, before - 6


def _allocated_units(db, shop, invoice):  # noqa: F811
    db.expire_all()
    rows = db.query(SalesFifoAllocation).filter(
        SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"]
    )
    return sum((D(str(a.quantity)) for a in rows), D("0"))


def test_a_price_only_edit_after_a_pack_size_change_keeps_the_sale_as_sold(db, shop):  # noqa: F811
    """!852 re-check: a price edit re-matched the sale at the new pack size, putting four of the six
    bottles back in stock, and a one-case credit then refused the three bottles it was owed."""
    invoice, row_id, after_sale = _two_cases_sold_then_shrunk(db, shop)

    line = {"id": str(row_id), **_line(shop, quantity=2, unit_amount="32.00")}
    edit = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": [line]})
    assert edit.status_code == 200, edit.get_json()
    assert _stock_total(db, shop) == after_sale, "a price edit puts no bottles back"
    assert _allocated_units(db, shop, invoice) == 6

    _approve(shop, _credit(shop, invoice, lines=[_credit_line(shop, quantity=1, unit_amount="32.00")]))
    [pending] = _pending(shop)
    assert pending["units"] == "3"
    back = _bring_back(shop, pending["line_id"], 3)
    assert back.status_code == 201, back.get_json()
    assert _stock_total(db, shop) == after_sale + 3
    assert _pending(shop) == []


def _price_only(shop, invoice, row_id, quantity, unit_amount):  # noqa: F811
    line = {"id": str(row_id), **_line(shop, quantity=quantity, unit_amount=unit_amount)}
    edit = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": [line], "reference": "PO 7"})
    assert edit.status_code == 200, edit.get_json()
    return edit.get_json()


def _only_line_id(db, invoice):  # noqa: F811
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    [row] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])).all()
    return row.id


def test_a_price_only_edit_after_go_live_moves_past_the_sale_puts_nothing_back(db, shop):  # noqa: F811
    """!852 Codex re-check (a): with go-live set after the invoice date, a price edit reversed the
    whole sale and restored six bottles. An edit that changes no product or quantity moves no stock."""
    invoice, row_id, after_sale = _two_cases_sold_then_shrunk(db, shop)
    go_live = (sales_today() + timedelta(days=1)).isoformat()
    assert shop.client.put("/api/core/go-live", json={"go_live_date": go_live}).status_code == 200
    assert _stock_total(db, shop) == after_sale, "setting go-live alone moves nothing"

    _price_only(shop, invoice, row_id, quantity=2, unit_amount="32.00")
    assert _stock_total(db, shop) == after_sale, "a price edit puts no bottles back"
    assert _allocated_units(db, shop, invoice) == 6


def test_a_price_only_edit_of_an_unmatched_sale_takes_no_stock(db, shop):  # noqa: F811
    """!852 Codex re-check (b): a sale left unmatched for want of stock was matched by a later price
    edit once stock was free again, taking six bottles. Only a product or quantity change re-matches."""
    start = _stock_total(db, shop)
    first = _sold(shop, quantity=20, unit_amount="10.00")
    second = _sold(shop, quantity=6, unit_amount="10.00")
    assert _allocated_units(db, shop, second) == 0, "not enough stock left to match it"
    assert shop.client.post(f"/api/crm/invoices/{first['id']}/void").status_code == 200
    assert _stock_total(db, shop) == start

    _price_only(shop, second, _only_line_id(db, second), quantity=6, unit_amount="11.00")
    assert _stock_total(db, shop) == start, "a price edit takes no bottles"
    assert _allocated_units(db, shop, second) == 0


def test_a_quantity_edit_after_go_live_moves_past_the_sale_leaves_the_other_lines_sold(db, shop):  # noqa: F811
    """Only the line whose quantity changed is matched again; the line left alone keeps its batches
    even though go-live now falls after the invoice date."""
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    start = _stock_total(db, shop)
    invoice = _draft(shop, lines=[_line(shop, quantity=2), _line(shop, quantity=3)])
    assert shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve").status_code == 200
    assert _stock_total(db, shop) == start - 5
    rows = (
        db.query(XeroInvoiceLineItem)
        .filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"]))
        .order_by(XeroInvoiceLineItem.created_at, XeroInvoiceLineItem.id)
        .all()
    )
    go_live = (sales_today() + timedelta(days=1)).isoformat()
    assert shop.client.put("/api/core/go-live", json={"go_live_date": go_live}).status_code == 200

    lines = [{"id": str(rows[0].id), **_line(shop, quantity=2)}, {"id": str(rows[1].id), **_line(shop, quantity=1)}]
    edit = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": lines})
    assert edit.status_code == 200, edit.get_json()
    db.expire_all()
    kept = db.query(SalesFifoAllocation).filter(
        SalesFifoAllocation.org_id == shop.org_id,
        SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"],
        SalesFifoAllocation.xero_line_key == rows[0].xero_line_item_id,
    )
    assert sum((D(str(a.quantity)) for a in kept), D("0")) == 2, "the untouched line keeps its two bottles"
    assert _stock_total(db, shop) == start - 2, "the changed line, now before go-live, gives its three back"


def test_re_running_matching_after_a_pack_size_change_keeps_a_biz_e_sale_at_its_recorded_size(db, shop):  # noqa: F811
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    invoice, _row_id, after_sale = _two_cases_sold_then_shrunk(db, shop)
    SalesTraceabilityService(db).reconcile_org(shop.org_id)
    db.commit()
    assert _allocated_units(db, shop, invoice) == 6, "replay matches the case the invoice sold"
    assert _stock_total(db, shop) == after_sale


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [((3,), 3), ((None,), 1), ((3, 6), 1)],
    ids=["the size it sold at", "no size recorded: the mapping's", "two sizes recorded: the mapping's"],
)
def test_the_migration_backfills_the_size_a_line_sold_at_not_the_mappings_edited_one(db, shop, recorded, expected):  # noqa: F811
    """Approved before invoice lines recorded a size, then edited from 3 to 1. Stamping 1 made the next
    re-match take two bottles for the six sold, and put four back in stock."""
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_credits_003")
    invoice, row_id, after_sale = _two_cases_sold_then_shrunk(db, shop)
    allocations = db.query(SalesFifoAllocation).filter(
        SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"]
    )
    rows = allocations.order_by(SalesFifoAllocation.id).all()
    assert len(rows) >= len(recorded), "the sale must span a batch for each recorded size"
    for index, row in enumerate(rows):
        row.units_per_line = recorded[min(index, len(recorded) - 1)]
    db.get(XeroInvoiceLineItem, row_id).units_per_line = None
    db.commit()

    db.execute(text(migration.BACKFILL))
    db.commit()
    db.expire_all()
    assert db.get(XeroInvoiceLineItem, row_id).units_per_line == expected
    if recorded == (3,):
        SalesTraceabilityService(db).reconcile_org(shop.org_id)
        db.commit()
        assert _allocated_units(db, shop, invoice) == 6
        assert _stock_total(db, shop) == after_sale


def test_a_sale_matched_only_after_a_pack_size_change_takes_the_size_it_was_approved_at(db, shop):  # noqa: F811
    """Approved with too little stock, so no batch says what size it sold at: only the invoice line does.
    Matching it later, after the pack size was edited, takes the six bottles sold, not two."""
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    mapping = db.get(ProductMapping, shop.mapping.id)
    _set_pack_size(db, mapping, 3)
    start = _stock_total(db, shop)
    first = _sold(shop, quantity=8, unit_amount="30.00")
    second = _sold(shop, quantity=2, unit_amount="30.00")
    assert _stock_total(db, shop) == start - 24
    assert _allocated_units(db, shop, second) == 0, "not enough stock left to match it"
    assert shop.client.post(f"/api/crm/invoices/{first['id']}/void").status_code == 200
    _set_pack_size(db, db.get(ProductMapping, shop.mapping.id), 1)

    SalesTraceabilityService(db).reconcile_org(shop.org_id)
    db.commit()
    assert _allocated_units(db, shop, second) == 6
    assert _stock_total(db, shop) == start - 6


def test_the_matching_queue_asks_for_the_bottles_sold_not_todays_pack_size(db, shop):  # noqa: F811
    """A sale still waiting for stock, whose pack size was edited from 3 to 1 since: six bottles, not two."""
    _set_pack_size(db, db.get(ProductMapping, shop.mapping.id), 3)
    _sold(shop, quantity=8, unit_amount="30.00")
    waiting = _sold(shop, quantity=2, unit_amount="30.00")
    assert _allocated_units(db, shop, waiting) == 0, "not enough stock left to match it"
    _set_pack_size(db, db.get(ProductMapping, shop.mapping.id), 1)

    queue = shop.client.get("/api/crm/matching").get_json()
    asked = {
        name: row["quantity"]
        for name, rows in queue.items()
        if isinstance(rows, list)
        for row in rows
        if row.get("invoice_id") == waiting["xero_invoice_id"]
    }
    assert asked and set(asked.values()) == {"6"}, asked


def test_a_money_only_credit_is_allowed_on_an_invoice_with_a_product_at_two_pack_sizes(db, shop):  # noqa: F811
    """The two-pack-size refusal is for a credit that returns that product; a price adjustment with
    no stock coming back needs no pack size (!852 re-check)."""
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    mapping = db.get(ProductMapping, shop.mapping.id)
    mapping.units_per_line = 3
    db.commit()
    invoice = _sold(shop, quantity=1, unit_amount="30.00")
    [row] = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])).all()
    _set_pack_size(db, mapping, 2)
    lines = [
        {"id": str(row.id), **_line(shop, quantity=1, unit_amount="30.00")},
        _line(shop, quantity=1, unit_amount="20.00"),
    ]
    assert shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": lines}).status_code == 200
    adjustment = {"description": "Price adjustment", "quantity": 1, "unit_amount": "5.00"}
    approved = _approve(shop, _credit(shop, invoice, lines=[adjustment]))
    assert approved["status"] == "AUTHORISED"
    assert _pending(shop) == [], "nothing comes back on a money-only credit"


def test_a_xero_resync_keeps_the_pack_size_a_line_was_credited_at(db, shop):  # noqa: F811
    from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
    from app.features.crm.repositories.xero_credit_note_repo import XeroCreditNoteRepository

    mapping, line_id = _two_cases_sold_one_credited(db, shop)
    line = db.get(XeroCreditNoteLine, UUID(line_id))
    values = {
        "line_key": line.line_key,
        "quantity": line.quantity,
        "product_mapping_id": mapping.id,
    }
    repo = XeroCreditNoteRepository(db)
    repo.upsert_lines(shop.org_id, line.credit_note_id, [{**values, "units_per_line": 4}])
    assert line.units_per_line == 3, "same product, so the pack size it was credited at stands"
    repo.upsert_lines(
        shop.org_id, line.credit_note_id, [{**values, "product_mapping_id": None, "units_per_line": None}]
    )
    assert line.units_per_line is None
    repo.upsert_lines(shop.org_id, line.credit_note_id, [{**values, "units_per_line": 4}])
    assert line.units_per_line == 4, "mapped afresh, it takes the pack size as it is now"
    db.rollback()


# --- the wrong product (major 5) ----------------------------------------------------------------


@pytest.fixture
def tonic(db, shop):  # noqa: F811
    """A second product with its own batch, sold alongside the gin."""
    name = "Test Tonic 1L"
    lot = InventoryRepository(db).create_inventory_item(
        shop.org_id,
        name=name,
        quantity="10",
        unit="units",
        inventory_type="final_product",
        extra_data={"batch_number": 7},
    )
    mapping = ProductMapping(
        org_id=shop.org_id,
        biz_e_product_name=name,
        biz_e_source_output_id=link_product(db, shop.org_id, name),
        xero_description_pattern="TT1 (never in Xero)",
        match_type="exact",
    )
    db.add(mapping)
    db.commit()
    return SimpleNamespace(lot_id=lot.id, mapping_id=mapping.id)


def test_an_explicit_sale_line_must_be_the_credited_product(db, shop, tonic):  # noqa: F811
    invoice = _draft(
        shop,
        lines=[
            _line(shop, quantity=1),
            {"product_mapping_id": str(tonic.mapping_id), "quantity": 1, "unit_amount": "5.00"},
        ],
    )
    invoice = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve").get_json()["invoice"]
    _approve(shop, _credit(shop, invoice))  # credits the gin
    gin_line = _pending(shop)[0]["line_id"]
    db.expire_all()
    tonic_sale = (
        db.query(SalesFifoAllocation)
        .filter(SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.inventory_item_id == tonic.lot_id)
        .one()
    )

    resp = shop.client.post(
        "/api/crm/returns",
        json={
            "credit_note_line_id": gin_line,
            "allocation_id": str(tonic_sale.id),
            "condition": "resaleable",
            "quantity": 1,
        },
    )
    assert resp.status_code == 400, resp.get_json()
    assert "isn't the credited product" in resp.get_json()["error"]
    db.expire_all()
    assert D(str(db.get(InventoryItem, tonic.lot_id).quantity)) == D("9")
    assert _stock(db, shop) == [D("4"), D("20")]
    assert len(_pending(shop)) == 1 and _pending(shop)[0]["returned"] == "0"

    # The gin's own sale line is accepted.
    [gin_sale] = [a for a in _allocation_ids(db, shop, invoice) if a != tonic_sale.id]
    ok = shop.client.post(
        "/api/crm/returns",
        json={
            "credit_note_line_id": gin_line,
            "allocation_id": str(gin_sale),
            "condition": "resaleable",
            "quantity": 1,
        },
    )
    assert ok.status_code == 201, ok.get_json()
    assert _stock(db, shop) == [D("5"), D("20")]


# --- GST choice (major 6) -----------------------------------------------------------------------


def _set_gst(db, shop, registered: bool):  # noqa: F811
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    settings.gst_registered, settings.gst_number = registered, ("123-456-789" if registered else None)
    db.commit()


def _refund(gst=True):
    return [{"description": "Refund", "quantity": 1, "unit_amount": "10", "gst": gst}]


@pytest.mark.parametrize("drafted", ["before", "after"])
def test_deregistering_still_gives_back_the_gst_the_invoice_charged(db, shop, drafted):  # noqa: F811
    """wb SALES-NX-CREDIT-GST: a credit follows the registration its invoice was issued under."""
    invoice = _sold(shop, quantity=3)  # taxable: 34.50
    line = _credit_line(shop, quantity=3)
    if drafted == "before":
        draft = _credit(shop, invoice, lines=[line])
    _set_gst(db, shop, False)
    if drafted == "after":
        draft = _credit(shop, invoice, lines=[line])
    assert (draft["total_tax"], draft["total"]) == (4.5, 34.5)

    note = _approve(shop, draft)
    assert (note["total_tax"], note["total"], note["line_items"][0]["tax_type"]) == (4.5, 34.5, "GST15")
    after = shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]
    assert after["amount_due"] == 0, "the whole invoice is credited, GST included"


@pytest.mark.parametrize("drafted", ["before", "after"])
def test_registering_later_adds_no_gst_to_a_credit_of_an_invoice_that_charged_none(db, shop, drafted):  # noqa: F811
    _set_gst(db, shop, False)
    invoice = _sold(shop, quantity=3)
    assert (invoice["total_tax"], invoice["total"]) == (0.0, 30.0)
    if drafted == "before":
        draft = _credit(shop, invoice, lines=_refund())
    _set_gst(db, shop, True)
    if drafted == "after":
        draft = _credit(shop, invoice, lines=_refund())
    assert (draft["total_tax"], draft["total"]) == (0.0, 10.0)

    note = _approve(shop, draft)
    assert (note["total_tax"], note["total"], note["line_items"][0]["tax_type"]) == (0.0, 10.0, "NONE")


@pytest.mark.parametrize(("issued", "now"), [(True, False), (False, True)])
def test_approving_goes_by_the_registration_the_sheet_showed_for_that_invoice(db, shop, issued, now):  # noqa: F811
    _set_gst(db, shop, issued)
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice, lines=_refund())
    _set_gst(db, shop, now)
    seen = shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]
    assert seen["issuer_gst_registered"] is issued
    url = f"/api/crm/credit-notes/{draft['id']}/approve"
    assert shop.client.post(url, json={"shown": {"gst_registered": now}}).status_code == 409
    resp = shop.client.post(url, json={"shown": {"gst_registered": issued}})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["credit_note"]["total"] == (11.5 if issued else 10.0)


def test_a_no_gst_choice_stays_without_gst(db, shop):  # noqa: F811
    invoice = _sold(shop, quantity=3)
    _set_gst(db, shop, False)
    draft = _credit(shop, invoice, lines=[{"description": "Refund", "quantity": 1, "unit_amount": "10", "gst": False}])
    _set_gst(db, shop, True)
    note = _approve(shop, draft)
    assert (note["total_tax"], note["total"]) == (0.0, 10.0)
