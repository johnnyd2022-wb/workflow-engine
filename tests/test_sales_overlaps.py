"""The same sale in Xero and biz-e counts once (SALES-NX-OVERLAP, spec sales_without_xero AC19)."""

from __future__ import annotations

import threading
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from app.core.db import engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sale_overlap import SaleOverlap
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import sales_returns
from app.features.crm.services.sale_overlaps import SaleOverlapService, compare_invoices
from app.features.crm.services.xero_sync_service import XeroSyncService
from app.features.xero_sync.services.runner import org_lock
from tests import test_sales_bize_invoices as invoices
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.sales_xero_helpers import ScriptedXero, remote_contact, remote_invoice, remote_line, sync
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import PRODUCT, _draft, _line
from tests.test_xero_void_return_concurrency import _until_blocked_or_done

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls

SOLD = 34.5
CODE = "WG700"


@pytest.fixture
def xero(db, shop, monkeypatch):
    monkeypatch.undo()
    # Xero's own code for the same gin, so an imported sale takes stock.
    db.add(
        ProductMapping(
            org_id=shop.org_id,
            biz_e_product_name=PRODUCT,
            biz_e_source_output_id=shop.mapping.biz_e_source_output_id,
            xero_description_pattern=CODE,
            match_type="exact",
        )
    )
    db.commit()
    yield ScriptedXero().install(monkeypatch)
    db.rollback()
    db.query(SalesReturn).filter(SalesReturn.org_id == shop.org_id).delete(synchronize_session=False)
    db.query(XeroCreditNote).filter(XeroCreditNote.org_id == shop.org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def sold(db, shop):
    """3 of 25 sold to Corner Store in biz-e for $34.50."""
    return _approve(shop, _draft(shop)["id"])


@pytest.fixture
def imported(db, shop, xero, sold):
    """Xero, connected afterwards, has that sale under an id and number of its own."""
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7"))
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    return SimpleNamespace(contact=remote, invoice=xero.invoices[0], bize=sold)


def _approve(shop, invoice_id):
    resp = shop.client.post(f"/api/crm/invoices/{invoice_id}/approve")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def _stock(db, shop):
    db.expire_all()
    for lot in shop.lots:
        db.refresh(lot)
    return sum(int(float(lot.quantity)) for lot in shop.lots)


def _figures(db, org_id):
    db.expire_all()
    repo = XeroInvoiceRepository(db)
    day = sales_today()
    period = repo.sales_totals_for_period(org_id, day - timedelta(days=60), day + timedelta(days=1))
    owed = repo.outstanding_receivables(org_id)
    return float(period["invoiced_inc_gst"]), period["invoice_count"], owed["total"]


def _pairs(shop, client=None, **query):
    resp = (client or shop.client).get("/api/crm/sale-overlaps", query_string=query)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _decide(shop, overlap_id, same_sale, client=None):
    return (client or shop.client).post(f"/api/crm/sale-overlaps/{overlap_id}/decision", json={"same_sale": same_sale})


def _undo(shop, overlap_id, client=None):
    return (client or shop.client).delete(f"/api/crm/sale-overlaps/{overlap_id}/decision")


def _xero_row(db, org_id, remote):
    db.expire_all()
    return db.query(XeroInvoice).filter_by(org_id=org_id, xero_invoice_id=remote.invoice_id).one()


# --- what is suspected --------------------------------------------------------------------------


def _doc(total="34.50", days=0, number=None, reference=None, currency="NZD", quantities=(3,)):
    return SimpleNamespace(
        total=total,
        date=date(2026, 12, 1) + timedelta(days=days),
        invoice_number=number,
        reference=reference,
        currency_code=currency,
        lines=[SimpleNamespace(quantity=q) for q in quantities],
    )


@pytest.mark.parametrize(
    ("xero", "bize", "same_customer", "suspected"),
    [
        pytest.param(_doc(), _doc(), True, True, id="same-customer-total-day"),
        pytest.param(_doc(), _doc(), False, False, id="another-customer"),
        pytest.param(_doc("34.51"), _doc(), True, False, id="another-total"),
        pytest.param(_doc(currency="AUD"), _doc(), True, False, id="another-currency"),
        pytest.param(_doc(days=3), _doc(), True, True, id="three-days-same-quantities"),
        pytest.param(_doc(days=3, quantities=(1, 1)), _doc(), True, False, id="three-days-other-quantities"),
        pytest.param(_doc(days=4), _doc(), True, False, id="four-days"),
        pytest.param(_doc(days=20, reference="PO 9"), _doc(reference="po 9"), True, True, id="same-order-number"),
        pytest.param(_doc(days=32, reference="PO 9"), _doc(reference="PO 9"), True, False, id="order-number-too-far"),
        pytest.param(_doc("99.00", 40, "BZ-0001"), _doc(number="BZ-0001"), True, True, id="number-and-customer"),
        pytest.param(_doc(days=40, number="BZ-0001"), _doc(number="BZ-0001"), False, True, id="number-and-total"),
        pytest.param(_doc("99.00", 40, "BZ-0001"), _doc(number="BZ-0001"), False, False, id="a-number-alone"),
        pytest.param(
            _doc("99.00", 40, reference="for BZ-0001"), _doc(number="BZ-0001"), True, True, id="number-in-reference"
        ),
        pytest.param(_doc("34.51", 3, "BZ-0001"), _doc(number="BZ-0001"), False, True, id="number-and-rounding"),
        pytest.param(_doc("34.55", 0, "BZ-0001"), _doc(number="BZ-0001"), False, True, id="number-and-five-cents"),
        pytest.param(_doc("34.56", 0, "BZ-0001"), _doc(number="BZ-0001"), False, False, id="number-and-six-cents"),
        pytest.param(_doc("34.51", 4, "BZ-0001"), _doc(number="BZ-0001"), False, False, id="rounding-four-days"),
        pytest.param(
            _doc("34.51", 0, "BZ-0001", quantities=(2,)),
            _doc(number="BZ-0001"),
            False,
            False,
            id="rounding-other-quantities",
        ),
        pytest.param(_doc("34.51"), _doc(number="BZ-0001"), False, False, id="rounding-without-the-number"),
        pytest.param(_doc("99.00", 40, "BZ-00012"), _doc(number="BZ-0001"), True, False, id="a-longer-number"),
    ],
)
def test_what_is_suspected(xero, bize, same_customer, suspected):
    found = compare_invoices(xero, bize, same_customer=same_customer, xero_lines=xero.lines, bize_lines=bize.lines)
    assert (found is not None) is suspected


# --- the sale recorded in both ------------------------------------------------------------------


def test_the_same_sale_counts_once_before_anyone_decides(db, shop, imported):
    assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
    assert _stock(db, shop) == 22
    body = _pairs(shop)
    (pair,) = body["items"]
    assert (pair["status"], pair["held"]) == ("pending", True)
    assert (pair["xero"]["number"], pair["bize"]["number"]) == ("INV-7", imported.bize["invoice_number"])
    assert {"Same total", "Same date"} <= set(pair["same"])
    assert body["held"] == {
        "count": 1,
        "amounts": [{"currency": "NZD", "total": SOLD}],
        "counted_twice": 0,
        "credit_notes": 0,
        "stock_to_put_back": 0,
        "changed": [],
        "earlier": [],
    }


@pytest.mark.parametrize("paths", [("full", "full"), ("incremental", "full"), ("full", "incremental")])
def test_every_way_a_sale_arrives_gives_the_same_answer(db, shop, xero, sold, paths):
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7"))
    xero.connect(db, shop.org_id)
    for path in paths:
        sync(db, shop.org_id, full=path == "full")
        assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
        assert _stock(db, shop) == 22
    xero.connect(db, shop.org_id)  # sign in to the same Xero organisation again
    sync(db, shop.org_id)
    assert shop.client.post("/api/crm/matching/run").status_code == 200
    assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
    assert _stock(db, shop) == 22
    assert _pairs(shop)["total"] == 1


def test_one_sale_confirmed_then_linked_customers_and_the_next_invoice(db, shop, xero, imported):
    (pair,) = _pairs(shop)["items"]
    resp = _decide(shop, pair["id"], True)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["overlap"]["status"] == "duplicate"
    copy = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=imported.contact.contact_id).one().id
    resp = shop.client.post(f"/api/crm/customers/{shop.contact.id}/xero-link", json={"xero_customer_id": str(copy)})
    assert resp.status_code == 200, resp.get_json()
    for full in (True, False):
        sync(db, shop.org_id, full=full)
    assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
    assert _stock(db, shop) == 22
    rows = db.query(XeroInvoice).filter_by(org_id=shop.org_id).all()
    assert {r.contact_id for r in rows} == {shop.contact.id} and len(rows) == 2, "both documents are kept"
    assert _pairs(shop)["held"]["count"] == 0 and _pairs(shop, decided="true")["total"] == 1

    assert shop.client.put("/api/crm/invoice-destination", json={"issue_invoices_in": "bize"}).status_code == 200
    _approve(shop, _draft(shop, lines=[_line(shop, quantity=1)])["id"])
    assert _stock(db, shop) == 21


def test_two_equal_sales_both_count_after_one_decision_and_stay_counted(db, shop, xero, imported):
    (pair,) = _pairs(shop)["items"]
    resp = _decide(shop, pair["id"], False)
    assert resp.status_code == 200, resp.get_json()
    for full in (True, False, True):
        assert _figures(db, shop.org_id) == (2 * SOLD, 2, 2 * SOLD)
        assert _stock(db, shop) == 19
        assert _pairs(shop)["items"] == []
        sync(db, shop.org_id, full=full)


def test_only_one_of_two_equal_xero_sales_is_held(db, shop, xero, imported):
    xero.invoices.append(remote_invoice(imported.contact, [remote_line(CODE, 3)], invoice_number="INV-8"))
    sync(db, shop.org_id)
    assert _figures(db, shop.org_id) == (2 * SOLD, 2, 2 * SOLD)
    assert _stock(db, shop) == 19
    assert _pairs(shop)["total"] == 1


def test_a_different_sale_of_the_same_amount_counts_at_once(db, shop, xero, sold):
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    earlier = sales_today() - timedelta(days=10)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7", date=earlier))
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 0
    assert _figures(db, shop.org_id) == (2 * SOLD, 2, 2 * SOLD)
    assert _stock(db, shop) == 19


def test_deciding_twice_changes_nothing_and_a_decision_can_be_taken_back(db, shop, imported):
    (pair,) = _pairs(shop)["items"]
    for _ in range(2):
        assert _decide(shop, pair["id"], False).status_code == 200
    assert _stock(db, shop) == 19
    assert _decide(shop, pair["id"], True).status_code == 200, "the other answer replaces it"
    assert (_stock(db, shop), _figures(db, shop.org_id)[0]) == (22, SOLD)

    resp = _undo(shop, pair["id"])
    assert resp.status_code == 200, resp.get_json()
    again = resp.get_json()["overlap"]
    assert (again["status"], again["held"]) == ("pending", True)
    assert (_stock(db, shop), _figures(db, shop.org_id)[0]) == (22, SOLD)
    assert _undo(shop, again["id"]).status_code == 409
    events = db.query(EntityEvent).filter_by(org_id=shop.org_id, entity_type="crm_sale_overlap").all()
    assert [e.event_type.rsplit(".")[-1] for e in sorted(events, key=lambda e: e.created_at)] == [
        "decided",
        "decided",
        "undone",
    ]


# --- changes on either side ---------------------------------------------------------------------


def test_an_edit_in_xero_that_makes_it_another_sale_counts_it(db, shop, xero, imported):
    changed = remote_invoice(imported.contact, [remote_line(CODE, 2)], invoice_number="INV-7")
    changed.invoice_id = imported.invoice.invoice_id
    xero.invoices[:] = [changed]
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 0
    assert _figures(db, shop.org_id)[0] == 57.5
    assert _stock(db, shop) == 20


def test_voiding_the_biz_e_sale_counts_the_xero_one(db, shop, imported):
    (pair,) = _pairs(shop)["items"]
    assert _decide(shop, pair["id"], True).status_code == 200
    assert shop.client.post(f"/api/crm/invoices/{imported.bize['id']}/void").status_code == 200
    assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
    assert _stock(db, shop) == 22
    assert _xero_row(db, shop.org_id, imported.invoice).overlap is None


def test_voiding_the_xero_copy_leaves_the_biz_e_sale(db, shop, xero, imported):
    imported.invoice.status = "VOIDED"
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 0
    assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
    assert _stock(db, shop) == 22


def test_a_sale_xero_voids_and_issues_again_is_matched_again(db, shop, xero, imported):
    (pair,) = _pairs(shop)["items"]
    assert _decide(shop, pair["id"], True).status_code == 200
    imported.invoice.status = "VOIDED"
    number = imported.bize["invoice_number"]
    xero.invoices.append(
        remote_invoice(imported.contact, [remote_line(CODE, 3)], invoice_number="INV-8", reference=number)
    )
    for full in (True, False):
        sync(db, shop.org_id, full=full)
        assert (_figures(db, shop.org_id), _stock(db, shop)) == ((SOLD, 1, SOLD), 22)
        (again,) = _pairs(shop)["items"]
        assert (again["xero"]["number"], again["held"]) == ("INV-8", True)
    assert _xero_row(db, shop.org_id, imported.invoice).overlap is None
    assert _decide(shop, again["id"], True).status_code == 200


def test_the_same_number_in_both_systems_is_not_enough(db, shop, xero, sold):
    db.query(XeroInvoice).filter_by(org_id=shop.org_id, source="bize").update({"invoice_number": "INV-0001"})
    db.commit()
    remote = remote_contact("Someone Else")
    xero.contacts.append(remote)
    old = sales_today() - timedelta(days=400)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 1)], invoice_number="INV-0001", date=old))
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 0
    assert _xero_row(db, shop.org_id, xero.invoices[0]).overlap is None
    assert _stock(db, shop) == 21


def _xero_total(xero, imported, quantity):
    changed = remote_invoice(imported.contact, [remote_line(CODE, quantity)], invoice_number="INV-7")
    changed.invoice_id = imported.invoice.invoice_id
    xero.invoices[:] = [changed]


def test_a_total_that_changes_in_xero_after_the_decision_asks_again(db, shop, xero, imported):
    (pair,) = _pairs(shop)["items"]
    assert _decide(shop, pair["id"], True).status_code == 200
    _xero_total(xero, imported, 13)
    for full in (True, False):
        sync(db, shop.org_id, full=full)
        # Only the biz-e sale counts until somebody decides again.
        assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SOLD, 22)
        body = _pairs(shop)
        (again,) = body["items"]
        assert (again["id"], again["held"]) == (pair["id"], True)
        assert again["changed"] == [{"source": "xero", "before": SOLD, "after": 149.5}]
        assert body["held"]["changed"] == [
            {"source": "xero", "before": SOLD, "after": 149.5, "number": "INV-7", "currency": "NZD"}
        ]
        assert body["held"]["count"] == 1
    # Said again of the new totals, it stays settled.
    assert _decide(shop, pair["id"], True).status_code == 200
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 0 and _pairs(shop)["held"]["changed"] == []
    # And back to the old total is a change from what was said last.
    _xero_total(xero, imported, 3)
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 1
    assert _decide(shop, pair["id"], False).status_code == 200
    sync(db, shop.org_id)
    assert (_figures(db, shop.org_id)[0], _stock(db, shop), _pairs(shop)["total"]) == (2 * SOLD, 19, 0)


def test_a_total_that_changes_and_changes_back_needs_no_second_answer(db, shop, xero, imported):
    (pair,) = _pairs(shop)["items"]
    _decide(shop, pair["id"], True)
    _xero_total(xero, imported, 13)
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 1
    _xero_total(xero, imported, 3)
    sync(db, shop.org_id)
    assert _pairs(shop)["total"] == 0 and _pairs(shop, decided="true")["items"][0]["status"] == "duplicate"
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SOLD, 22)


def test_editing_the_biz_e_total_after_the_decision_asks_again(db, shop, imported):
    (pair,) = _pairs(shop)["items"]
    assert _decide(shop, pair["id"], True).status_code == 200
    line = imported.bize["line_items"][0]["id"]
    resp = shop.client.patch(
        f"/api/crm/invoices/{imported.bize['id']}", json={"line_items": [_line(shop, quantity=1, id=line)]}
    )
    assert resp.status_code == 200, resp.get_json()
    (again,) = _pairs(shop)["items"]
    assert again["changed"] == [{"source": "bize", "before": SOLD, "after": 11.5}]
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (11.5, 24)


def test_two_sales_looks_for_the_next_match_at_once(db, shop, xero, imported):
    xero.invoices.append(remote_invoice(imported.contact, [remote_line(CODE, 3)], invoice_number="INV-8"))
    sync(db, shop.org_id)
    (pair,) = _pairs(shop)["items"]
    assert _decide(shop, pair["id"], False).status_code == 200
    after = _figures(db, shop.org_id), _stock(db, shop)
    assert after == ((2 * SOLD, 2, 2 * SOLD), 19)
    (following,) = _pairs(shop)["items"]
    assert following["id"] != pair["id"]
    sync(db, shop.org_id)
    assert (_figures(db, shop.org_id), _stock(db, shop)) == after


def test_editing_the_biz_e_sale_away_from_it_counts_both(db, shop, imported):
    line = imported.bize["line_items"][0]["id"]
    resp = shop.client.patch(
        f"/api/crm/invoices/{imported.bize['id']}", json={"line_items": [_line(shop, quantity=2, id=line)]}
    )
    assert resp.status_code == 200, resp.get_json()
    assert _pairs(shop)["total"] == 0
    assert _figures(db, shop.org_id)[1] == 2
    assert _stock(db, shop) == 20


def _xero_first(db, shop, xero):
    """The sale is in Xero, counted and out of stock, before it is entered in biz-e."""
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7"))
    draft = _draft(shop)
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _stock(db, shop) == 22
    return draft


def test_approving_in_biz_e_a_sale_xero_already_has(db, shop, xero):
    draft = _xero_first(db, shop, xero)
    _approve(shop, draft["id"])
    assert _figures(db, shop.org_id) == (SOLD, 1, SOLD)
    assert _stock(db, shop) == 22
    assert _pairs(shop)["held"]["count"] == 1


def _return_one(db, shop, session=None, allocation_id=None):
    allocation_id = allocation_id or db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id).first().id
    sales_returns.record_return(
        session or db,
        shop.org_id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=date.today(),
        allocation_id=allocation_id,
    )


def test_a_xero_sale_with_a_return_is_suspected_but_says_both_count(db, shop, xero):
    draft = _xero_first(db, shop, xero)
    _return_one(db, shop)
    db.commit()
    _approve(shop, draft["id"])
    body = _pairs(shop)
    (pair,) = body["items"]
    assert (pair["held"], pair["stock_tied"]) == (False, True)
    assert (body["held"]["count"], body["held"]["counted_twice"]) == (0, 1)
    assert _stock(db, shop) == 20  # 3 out and 1 back in Xero's sale, 3 out in biz-e's
    resp = _decide(shop, pair["id"], True)
    assert (resp.status_code, resp.get_json()["code"]) == (409, "stock_tied")
    assert _stock(db, shop) == 20


def test_approving_does_not_deadlock_with_a_return_on_the_xero_sale(db, shop, xero):
    draft = _xero_first(db, shop, xero)
    allocation_id = db.query(SalesFifoAllocation.id).filter_by(org_id=shop.org_id).scalar()
    result = {}

    def approve():
        with shop.app.app_context():
            result["resp"] = shop.client.post(f"/api/crm/invoices/{draft['id']}/approve")

    worker = threading.Thread(target=approve)
    with Session(engine) as other:
        other.query(SalesFifoAllocation.id).filter_by(id=allocation_id).with_for_update().one()
        worker.start()
        worker.join(15)
        assert not worker.is_alive(), "approving waited on the return's sale line"
        _return_one(db, shop, session=other)
        other.commit()
    assert result["resp"].status_code == 200, result["resp"].get_json()
    assert _pairs(shop)["held"]["counted_twice"] == 1


def _lines_by_id(db, shop):
    """The organisation's sale lines in id order, the order every writer locks them in."""
    return db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id).order_by(SalesFifoAllocation.id).all()


def _lock_line(session, allocation_id):
    session.query(SalesFifoAllocation.id).filter_by(id=allocation_id).with_for_update().one()


def test_saying_two_sales_does_not_deadlock_with_a_return(db, shop, xero):
    """The Xero sale counts all along, and its line has changed since it was matched. Deciding must not undo
    its stock (the batch) and then wait for the sale line a return already holds."""
    draft = _xero_first(db, shop, xero)
    (line,) = _lines_by_id(db, shop)
    with Session(engine) as other:
        _lock_line(other, line.id)  # so approving can't hold the Xero sale
        _approve(shop, draft["id"])
    (pair,) = _pairs(shop)["items"]
    assert pair["held"] is False and _stock(db, shop) == 19
    xero.invoices[0].line_items[0].quantity = 2
    row = _xero_row(db, shop.org_id, xero.invoices[0])
    db.query(XeroInvoiceLineItem).filter_by(invoice_id=row.id).one().quantity = 2
    db.commit()
    result = {}

    def decide():
        with shop.app.app_context():
            result["resp"] = _decide(shop, pair["id"], False)

    worker = threading.Thread(target=decide)
    with Session(engine) as other:
        _lock_line(other, line.id)
        worker.start()
        worker.join(15)
        assert not worker.is_alive(), "deciding waited on the return's sale line"
        _return_one(db, shop, session=other, allocation_id=line.id)
        other.commit()
    assert result["resp"].status_code == 200, result["resp"].get_json()
    assert _stock(db, shop) == 20, "nothing moved but the return"
    sync(db, shop.org_id)
    assert _stock(db, shop) == 21, "the next sync matches the line: 3 and 2 out, 1 back"


def _syncing(shop):
    """A full sync on a connection of its own, to start; its errors land in the returned dict."""
    result = {}

    def run():
        with Session(engine) as session:
            try:
                result["errors"] = XeroSyncService(session).full_sync(shop.org_id, triggered_by="test").errors
            except Exception as exc:  # noqa: BLE001 - the test asserts on it
                result["errors"] = [exc]

    return threading.Thread(target=run), result


@pytest.mark.parametrize("returned", [False, True])
def test_a_sync_that_holds_one_sale_and_undoes_another_never_waits_on_both(db, shop, xero, sold, returned):
    """One Xero sale is voided and another now matches the biz-e sale. A credit note return across both locks
    their sale lines in id order. The sync must not hold one while it waits for the other, or each waits for the
    other: it holds the match, saves that, and only then undoes the voided one."""
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices += [remote_invoice(remote, [remote_line(CODE, 1)], invoice_number=f"INV-{n}") for n in (7, 8)]
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    keys = {i.invoice_id: i for i in xero.invoices}
    low, high = [a for a in _lines_by_id(db, shop) if a.xero_invoice_id in keys]
    voided, matching = keys[low.xero_invoice_id], keys[high.xero_invoice_id]
    voided.status = "VOIDED"
    edited = remote_invoice(remote, [remote_line(CODE, 3)])
    edited.line_items[0].line_item_id = matching.line_items[0].line_item_id
    for field in ("line_items", "sub_total", "total_tax", "total", "amount_due"):
        setattr(matching, field, getattr(edited, field))
    low_id, high_id = low.id, high.id
    db.rollback()
    worker, result = _syncing(shop)
    with Session(engine) as other:
        _lock_line(other, low_id)
        if returned:
            _lock_line(other, high_id)
        worker.start()
        _until_blocked_or_done(worker)
        if not returned:  # saved already, so the return finds its sale line gone instead of waiting for it
            with pytest.raises(NoResultFound):
                _lock_line(other, high_id)
        if returned:
            _return_one(db, shop, session=other, allocation_id=high_id)
        other.commit()
    worker.join(15)
    assert not worker.is_alive() and not result["errors"], result
    (pair,) = _pairs(shop)["items"]
    if returned:  # it can't be put back whole any more, so it counts and says so
        assert (pair["held"], pair["stock_tied"]) == (False, True)
        assert _stock(db, shop) == 20
    else:
        assert pair["held"] is True and _figures(db, shop.org_id) == (SOLD, 1, SOLD)
        assert _stock(db, shop) == 22


def test_nothing_is_decided_while_a_sync_runs(db, shop, imported, monkeypatch):
    from app.features.crm.services import sale_overlaps

    monkeypatch.setattr(sale_overlaps, "LOCK_WAIT_MS", 200)
    (pair,) = _pairs(shop)["items"]
    with org_lock(engine, shop.org_id) as taken:
        assert taken
        answers = [_decide(shop, pair["id"], True), _decide(shop, pair["id"], False), _undo(shop, pair["id"])]
    assert [(r.status_code, r.get_json()["code"]) for r in answers] == [(409, "sync_running")] * 3
    assert _stock(db, shop) == 22


# --- credits and returns ------------------------------------------------------------------------


def _remote_credit(remote, invoice, quantity=1):
    line = remote_line(CODE, quantity)
    note = remote_invoice(remote, [line])
    return SimpleNamespace(
        credit_note_id=str(uuid4()),
        credit_note_number="CN-X1",
        type="ACCRECCREDIT",
        status="AUTHORISED",
        contact=invoice.contact,
        date=sales_today(),
        sub_total=note.sub_total,
        total_tax=note.total_tax,
        total=note.total,
        currency_code=None,
        updated_date_utc=note.updated_date_utc,
        line_items=[line],
        allocations=[SimpleNamespace(invoice=SimpleNamespace(invoice_id=invoice.invoice_id), amount=note.total)],
        reference=None,
        remaining_credit=0,
        applied_amount=None,
        fully_paid_on_date=None,
    )


def _revenue(db, org_id):
    db.expire_all()
    day = sales_today()
    return float(XeroInvoiceRepository(db).sales_totals_for_period(org_id, day, day + timedelta(days=1))["total"])


def test_a_xero_credit_on_a_held_sale_counts_and_its_return_is_on_the_biz_e_sale(db, shop, xero, imported):
    xero.credit_notes.append(_remote_credit(imported.contact, imported.invoice))
    sync(db, shop.org_id)
    assert _revenue(db, shop.org_id) == 20.0  # 30 sold, 10 credited
    line = shop.client.get("/api/crm/returns/pending").get_json()["items"][0]["line_id"]
    ret = sales_returns.record_return(
        db,
        shop.org_id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=date.today(),
        credit_note_line_id=UUID(line),
        contact_id=shop.contact.id,
    )
    db.commit()
    assert ret.xero_invoice_id == imported.bize["xero_invoice_id"]
    assert _stock(db, shop) == 23


def _credit_in_biz_e(shop, invoice_id):
    note = shop.client.post(
        f"/api/crm/invoices/{invoice_id}/credit-notes",
        json={"line_items": [_line(shop, quantity=1)], "reason": "Broken"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert note.status_code == 201, note.get_json()
    note_id = note.get_json()["credit_note"]["id"]
    assert shop.client.post(f"/api/crm/credit-notes/{note_id}/approve").status_code == 200


def test_a_credit_counts_with_its_sale_when_a_return_is_saved_while_matching_waits(db, shop, xero):
    """Re-running matching was about to hold the sale and its credit. The return means the sale counts, so the
    credit does. (A sync looks at credits again after its sales; this has no such second look.)"""
    draft = _xero_first(db, shop, xero)
    xero.credit_notes.append(_remote_credit(xero.contacts[0], xero.invoices[0]))
    sync(db, shop.org_id)
    (line,) = _lines_by_id(db, shop)
    line_id = line.id
    with Session(engine) as other:
        _lock_line(other, line_id)  # so approving can't hold the Xero sale
        _approve(shop, draft["id"])
    _credit_in_biz_e(shop, draft["id"])
    assert _revenue(db, shop.org_id) == 40.0, "both sales and both credits"
    db.rollback()
    result = {}

    def match():
        with shop.app.app_context():
            result["resp"] = shop.client.post("/api/crm/matching/run")

    worker = threading.Thread(target=match)
    with Session(engine) as other:
        _lock_line(other, line_id)
        worker.start()
        _until_blocked_or_done(worker)
        _return_one(db, shop, session=other, allocation_id=line_id)
        other.commit()
    worker.join(15)
    assert not worker.is_alive() and result["resp"].status_code == 200, result
    assert _revenue(db, shop.org_id) == 40.0
    (pair,) = _pairs(shop)["items"]
    assert (pair["kind"], pair["held"], pair["stock_tied"]) == ("invoice", False, True)
    assert db.query(XeroCreditNote).filter_by(org_id=shop.org_id, source="xero").one().overlap is None


def test_the_same_credit_in_both_counts_once_until_decided(db, shop, xero, imported):
    _credit_in_biz_e(shop, imported.bize["id"])
    xero.credit_notes.append(_remote_credit(imported.contact, imported.invoice))
    sync(db, shop.org_id)
    assert _revenue(db, shop.org_id) == 20.0
    credit = next(p for p in _pairs(shop)["items"] if p["kind"] == "credit_note")
    assert credit["held"] is True
    assert _decide(shop, credit["id"], False).status_code == 200
    sync(db, shop.org_id)
    assert _revenue(db, shop.org_id) == 10.0, "two credits, each counted"
    assert _decide(shop, credit["id"], True).status_code == 200

    # A matched credit whose total changes in Xero is asked about again, and held meanwhile.
    bigger = _remote_credit(imported.contact, imported.invoice, quantity=2)
    bigger.credit_note_id = xero.credit_notes[0].credit_note_id
    xero.credit_notes[:] = [bigger]
    sync(db, shop.org_id)
    again = next(p for p in _pairs(shop)["items"] if p["kind"] == "credit_note")
    assert (again["id"], again["held"], again["changed"]) == (
        credit["id"],
        True,
        [{"source": "xero", "before": 11.5, "after": 23.0}],
    )
    assert _revenue(db, shop.org_id) == 20.0


def test_a_renamed_customer_and_a_cent_of_gst_still_ask(db, shop, xero, sold):
    renamed = remote_contact("Corner Store 2026 Limited")
    xero.contacts.append(renamed)
    remote = remote_invoice(renamed, [remote_line(CODE, 3)], invoice_number="BZ-0001", date=sales_today())
    remote.total = float(remote.total) + 0.01
    xero.invoices.append(remote)
    xero.connect(db, shop.org_id)
    for full in (True, False):
        sync(db, shop.org_id, full=full)
        (pair,) = _pairs(shop)["items"]
        assert (pair["held"], pair["against"]) == (True, ["Different customers", "Totals a few cents apart"])
        assert _revenue(db, shop.org_id) == 30.0
        assert _stock(db, shop) == 22
    assert _decide(shop, pair["id"], False).status_code == 200
    assert _revenue(db, shop.org_id) == 60.0
    assert _stock(db, shop) == 19


def test_saying_the_sales_are_two_makes_their_credits_two(db, shop, xero, imported):
    """One credit, then two sales: the second sale counts, so the credit on it has to as well."""
    _credit_in_biz_e(shop, imported.bize["id"])
    xero.credit_notes.append(_remote_credit(imported.contact, imported.invoice))
    sync(db, shop.org_id)
    pairs = {p["kind"]: p["id"] for p in _pairs(shop)["items"]}
    assert _decide(shop, pairs["credit_note"], True).status_code == 200
    assert _revenue(db, shop.org_id) == 20.0
    assert _decide(shop, pairs["invoice"], False).status_code == 200
    assert _revenue(db, shop.org_id) == 40.0, "two sales of 30, a credit of 10 on each"
    sync(db, shop.org_id)
    assert _revenue(db, shop.org_id) == 40.0

    # One sale after all: the credits are asked about again, and count once meanwhile.
    assert _decide(shop, pairs["invoice"], True).status_code == 200
    assert _revenue(db, shop.org_id) == 20.0
    credit = next(p for p in _pairs(shop)["items"] if p["kind"] == "credit_note")
    assert credit["held"] is True and credit["id"] != pairs["credit_note"]


# --- linking by hand ----------------------------------------------------------------------------


def _link(shop, xero_id, bize_id, client=None):
    return (client or shop.client).post(
        "/api/crm/sale-overlaps", json={"xero_invoice_id": str(xero_id), "bize_invoice_id": str(bize_id)}
    )


def test_two_sales_nothing_suspected_can_be_linked_and_unlinked(db, shop, xero, sold):
    remote = remote_contact("Someone Else")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 2)], invoice_number="INV-7"))
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert (_stock(db, shop), _pairs(shop)["total"]) == (20, 0)
    row = _xero_row(db, shop.org_id, xero.invoices[0]).id
    for _ in range(2):
        resp = _link(shop, row, sold["id"])
        assert resp.status_code == 200, resp.get_json()
    assert _stock(db, shop) == 22
    sync(db, shop.org_id)
    assert (_stock(db, shop), _figures(db, shop.org_id)[1]) == (22, 1)
    resp = _undo(shop, resp.get_json()["overlap"]["id"])
    assert resp.status_code == 200 and resp.get_json()["overlap"]["status"] == "closed"
    assert (_stock(db, shop), _figures(db, shop.org_id)[1]) == (20, 2)
    assert _link(shop, sold["id"], row).status_code == 400


# --- who, and whose -----------------------------------------------------------------------------


def test_another_organisation_sees_and_changes_nothing(db, shop, imported):
    (pair,) = _pairs(shop)["items"]
    row = _xero_row(db, shop.org_id, imported.invoice).id
    other = OrganisationFactory()
    db.commit()
    stranger = user_client(db, shop.app, other)
    assert _pairs(shop, client=stranger)["items"] == []
    assert _decide(shop, pair["id"], False, client=stranger).status_code == 404
    assert _undo(shop, pair["id"], client=stranger).status_code == 404
    assert _link(shop, row, imported.bize["id"], client=stranger).status_code == 404
    assert _stock(db, shop) == 22


@pytest.mark.parametrize(("role", "decides"), [(UserRole.MEMBER, 403), (UserRole.AUDITOR, 403), (UserRole.SALES, 200)])
def test_deciding_needs_the_right_to_approve_invoices(db, shop, imported, role, decides):
    (pair,) = _pairs(shop)["items"]
    client = user_client(db, shop.app, shop.org, role=role)
    assert _decide(shop, pair["id"], True, client=client).status_code == decides


def test_an_organisation_with_no_biz_e_sale_is_left_exactly_as_it_was(db, shop, xero):
    """Whistlebird: every sale came from Xero, equal ones included."""
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices += [remote_invoice(remote, [remote_line(CODE, 3)], invoice_number=f"INV-{n}") for n in (7, 8)]
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _stock(db, shop) == 19
    assert _figures(db, shop.org_id) == (2 * SOLD, 2, 2 * SOLD)
    assert db.query(SaleOverlap).filter_by(org_id=shop.org_id).count() == 0
    assert SaleOverlapService(db).stage(shop.org_id) == []


# --- what the pages say -------------------------------------------------------------------------


def _held(shop, client=None, **query):
    resp = (client or shop.client).get("/api/crm/sale-overlaps/held", query_string=query)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_what_is_held_is_told_for_everyone_and_for_one_customer(db, shop, imported):
    held = {
        "count": 1,
        "amounts": [{"currency": "NZD", "total": SOLD}],
        "counted_twice": 0,
        "credit_notes": 0,
        "stock_to_put_back": 0,
        "changed": [],
        "earlier": [],
    }
    copy = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=imported.contact.contact_id).one().id
    assert _held(shop) == _held(shop, contact_id=shop.contact.id) == _held(shop, contact_id=copy) == held
    assert _held(shop, contact_id=uuid4())["count"] == 0
    other = OrganisationFactory()
    db.commit()
    assert _held(shop, client=user_client(db, shop.app, other))["count"] == 0


@pytest.mark.parametrize(
    "path",
    ["/crm", "/crm/customers", "/crm/analytics", "/crm/matching", "/core/dashboard", "/crm/customers/{customer}"],
)
def test_every_page_with_a_sales_total_says_what_it_leaves_out(shop, path):
    resp = shop.client.get(path.format(customer=shop.contact.id))
    assert resp.status_code == 200
    assert b"<crm-held-sales" in resp.data


def test_invoices_to_link_are_this_organisations_and_not_paired_yet(db, shop, xero, imported):
    def find(client=shop.client, **query):
        return client.get("/api/crm/sale-overlaps/invoices", query_string=query)

    assert find(source="xero").get_json()["items"] == []
    xero.invoices.append(remote_invoice(imported.contact, [remote_line(CODE, 1)], invoice_number="INV-9"))
    sync(db, shop.org_id)
    assert [i["number"] for i in find(source="xero", search="corner").get_json()["items"]] == ["INV-9"]
    assert find(source="xero", search="nobody").get_json()["items"] == []
    assert find(source="other").status_code == 400
    other = OrganisationFactory()
    db.commit()
    assert find(user_client(db, shop.app, other), source="xero").get_json()["items"] == []
