"""A sale credited before it took any stock waits for a person to say whether the goods went out
(CRM-MATCH-CREDITED-SALE). A credit alone can't tell: goods never sent and a price refund look the same."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.features.crm.models.credited_sale_answer import CreditedSaleAnswer
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests.sale_alerts import sale_alerts
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_sales_matching import PRODUCT, world  # noqa: F401

SOLD, MADE = date(2026, 8, 3), date(2026, 8, 20)


@pytest.fixture
def shop(world):
    yield world
    db, org = world["db"], world["org"]
    db.rollback()
    for model in (CreditedSaleAnswer, XeroCreditNoteLine, XeroCreditNote):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _credit(shop, invoice, units, **note):
    db, org = shop["db"], shop["org"]
    row = XeroCreditNote(
        org_id=org.id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        date=date(2026, 8, 5),
        total=Decimal(1),
        **{"status": "AUTHORISED", "allocated_invoice_ids": [invoice.xero_invoice_id], **note},
    )
    db.add(row)
    db.flush()
    db.add(
        XeroCreditNoteLine(
            org_id=org.id,
            credit_note_id=row.id,
            line_key="c1",
            quantity=Decimal(units),
            units_per_line=1,
            product_mapping_id=db.query(ProductMapping).filter_by(org_id=org.id).first().id,
        )
    )
    db.commit()
    return row


def _run(shop):
    summary = SalesTraceabilityService(shop["db"]).reconcile_org(shop["org"].id)
    shop["db"].commit()
    return summary


def _left(shop):
    shop["db"].expire_all()
    return sum(Decimal(str(i.quantity)) for i in shop["db"].query(InventoryItem).filter_by(org_id=shop["org"].id))


def _taken(shop, invoice):
    rows = (
        shop["db"].query(SalesFifoAllocation).filter_by(org_id=shop["org"].id, xero_invoice_id=invoice.xero_invoice_id)
    )
    return sum((Decimal(a.quantity) for a in rows), Decimal(0))


@pytest.mark.parametrize("credited", [100, 40], ids=["fully", "partly"])
def test_a_sale_credited_before_any_stock_existed_takes_none_on_its_own(shop, credited):
    invoice, _line = shop["invoice"](SOLD, 100)
    assert _run(shop)["insufficient_stock"] == 1
    _credit(shop, invoice, credited)
    shop["lot"]("B1", 500, MADE)
    _run(shop)
    assert (_taken(shop, invoice), _left(shop)) == (0, 500)


def _queue(shop):
    return shop["client"].get("/api/crm/matching").get_json()


def _answer(shop, invoice, line, went_out, client=None):
    return (client or shop["client"]).post(
        "/api/crm/matching/credited",
        json={"invoice_id": invoice.xero_invoice_id, "line_key": line.xero_line_item_id, "went_out": went_out},
    )


@pytest.fixture
def waiting(shop):
    """``waiting(credited)``: a sale of 100, that many credited before any stock existed, then 500 made."""

    def make(credited):
        invoice, line = shop["invoice"](SOLD, 100)
        note = _credit(shop, invoice, credited)
        shop["lot"]("B1", 500, MADE)
        _run(shop)
        return invoice, line, note

    return make


def test_the_sale_is_listed_and_asked_about(shop, waiting):
    invoice, line, _note = waiting(40)
    (row,) = _queue(shop)["unmatched"]
    assert (row["reason"], row["quantity"], row["credited"]) == ("credited", "100", "40")
    assert (row["invoice_id"], row["line_key"]) == (invoice.xero_invoice_id, line.xero_line_item_id)


@pytest.mark.parametrize(
    ("credited", "went_out", "taken"), [(100, True, 100), (100, False, 0), (40, True, 100), (40, False, 60)]
)
def test_the_answer_decides_what_comes_off_stock_and_a_later_run_leaves_it(shop, waiting, credited, went_out, taken):
    invoice, line, _note = waiting(credited)
    assert _answer(shop, invoice, line, went_out).status_code == 200
    for _ in range(2):
        assert (_taken(shop, invoice), _left(shop)) == (taken, 500 - taken)
        assert _queue(shop)["unmatched"] == []
        _run(shop)
    (answered,) = _queue(shop)["answered_credits"]
    assert (answered["credited"], answered["not_sent"]) == (str(credited), "0" if went_out else str(credited))


def _go_live(shop, day):
    response = shop["client"].put("/api/core/go-live", json={"go_live_date": day.isoformat()})
    assert response.status_code == 200, response.get_json()


def test_notifications_stop_asking_once_the_answer_is_that_nothing_went_out(shop, waiting):
    """An answer that takes no stock writes no event, so the cached findings were never marked old."""
    _go_live(shop, date(2026, 8, 1))
    invoice, line, _note = waiting(100)
    assert sale_alerts(shop["client"]) == [
        (f"Sale {invoice.invoice_number} needs a batch match", "Reason: credited. Match or correct this sale line.")
    ]

    assert _answer(shop, invoice, line, False).status_code == 200
    assert _taken(shop, invoice) == 0
    assert sale_alerts(shop["client"]) == []


def test_notifications_follow_the_go_live_date(shop):
    """Sales before the go-live date need no match, so moving it past a sale ends that alert."""
    _go_live(shop, date(2026, 8, 1))
    shop["invoice"](SOLD, 100)
    assert len(sale_alerts(shop["client"])) == 1

    _go_live(shop, MADE)
    assert sale_alerts(shop["client"]) == []


def test_notifications_follow_a_new_product_mapping(shop):
    """Saving a mapping moves no stock but changes why the sale waits."""
    _go_live(shop, date(2026, 8, 1))
    shop["invoice"](SOLD, 100, description="Solstice 700ml")
    ((_title, before),) = sale_alerts(shop["client"])
    assert before == "Reason: unmapped. Match or correct this sale line."

    saved = shop["client"].post(
        "/api/crm/product-mappings",
        json={
            "biz_e_product_name": PRODUCT,
            "biz_e_source_output_id": shop["output_id"],
            "xero_description_pattern": "Solstice 700ml",
            "match_type": "exact",
        },
    )
    assert saved.status_code == 201, saved.get_json()
    ((_title, after),) = sale_alerts(shop["client"])
    assert after == "Reason: no_stock. Match or correct this sale line."


def test_an_answer_can_be_changed(shop, waiting):
    invoice, line, _note = waiting(100)
    for went_out, taken in ((False, 0), (True, 100), (False, 0)):
        assert _answer(shop, invoice, line, went_out).status_code == 200
        assert (_taken(shop, invoice), _left(shop)) == (taken, 500 - taken)


def test_a_match_already_made_is_never_undone_or_asked_about(shop):
    shop["lot"]("B1", 500, MADE)
    invoice, line = shop["invoice"](SOLD, 100)
    _run(shop)
    _credit(shop, invoice, 100)
    _run(shop)
    assert (_taken(shop, invoice), _left(shop)) == (100, 400)
    queue = _queue(shop)
    assert (queue["unmatched"], queue["answered_credits"]) == ([], [])
    assert _answer(shop, invoice, line, False).status_code == 400
    assert _left(shop) == 400


def test_a_voided_credit_stops_counting_and_so_does_the_answer(shop, waiting):
    invoice, line, note = waiting(100)
    _answer(shop, invoice, line, False)
    note.status = "VOIDED"
    shop["db"].commit()
    _run(shop)
    assert (_taken(shop, invoice), _left(shop)) == (100, 400)


def test_more_credited_before_any_stock_was_taken_is_asked_again(shop, waiting):
    invoice, line, _note = waiting(40)
    shop["mode"]("manual")
    _answer(shop, invoice, line, False)
    assert _queue(shop)["to_assign"][0]["quantity"] == "60"
    _credit(shop, invoice, 60)
    queue = _queue(shop)
    assert queue["to_assign"] == []
    assert [(r["reason"], r["credited"]) for r in queue["unmatched"]] == [("credited", "100")]


def test_more_credited_after_the_rest_was_taken_changes_nothing(shop, waiting):
    invoice, line, _note = waiting(40)
    _answer(shop, invoice, line, False)
    _credit(shop, invoice, 20)
    _run(shop)
    assert (_taken(shop, invoice), _queue(shop)["unmatched"]) == (60, [])


def test_choosing_batches_by_hand_waits_for_the_answer_and_then_asks_for_what_went_out(shop, waiting):
    shop["mode"]("manual")
    invoice, line, _note = waiting(40)
    lot = shop["db"].query(InventoryItem).filter_by(org_id=shop["org"].id).one()

    def assign(quantity):
        picks = [{"inventory_item_id": str(lot.id), "quantity": quantity}]
        body = {"invoice_id": invoice.xero_invoice_id, "line_key": line.xero_line_item_id, "picks": picks}
        return shop["client"].post("/api/crm/matching/assign", json=body)

    assert "went out" in assign("100").get_json()["error"]
    _answer(shop, invoice, line, False)
    assert assign("100").status_code == 400
    assert assign("60").status_code == 200
    _run(shop)
    assert (_taken(shop, invoice), _left(shop)) == (60, 440)


def test_a_waiting_credited_sale_does_not_hold_stock_from_the_next_sale(shop):
    credited, _line = shop["invoice"](SOLD, 100)
    _credit(shop, credited, 100)
    later, _ = shop["invoice"](date(2026, 8, 10), 80)
    shop["lot"]("B1", 90, MADE)
    _run(shop)
    assert (_taken(shop, credited), _taken(shop, later), _left(shop)) == (0, 80, 10)


def test_a_pack_size_changed_since_leaves_a_part_sent_sale_alone(shop, waiting):
    """100 sold in singles, 40 never sent: 60 taken. The product later sells in cases of 6."""
    invoice, line, _note = waiting(40)
    _answer(shop, invoice, line, False)
    shop["db"].query(ProductMapping).filter_by(org_id=shop["org"].id).update({"units_per_line": 6})
    shop["db"].commit()
    _run(shop)
    assert (_taken(shop, invoice), _left(shop)) == (60, 440)


@pytest.mark.parametrize(
    "note", [{"overlap": "duplicate"}, {"allocated_invoice_ids": []}, {"status": "DRAFT"}], ids=str
)
def test_a_credit_that_does_not_count_asks_nothing(shop, note):
    invoice, _line = shop["invoice"](SOLD, 100)
    _credit(shop, invoice, 100, **note)
    shop["lot"]("B1", 500, MADE)
    _run(shop)
    assert _taken(shop, invoice) == 100


def test_the_answer_moves_stock_so_it_needs_inventory_adjust(shop, waiting):
    invoice, line, _note = waiting(100)
    denied = _answer(shop, invoice, line, True, client=shop["login_as"]("sales"))
    assert (denied.status_code, _left(shop)) == (403, 500)


def test_another_businesss_sale_cannot_be_answered(shop, waiting):
    invoice, line, _note = waiting(100)
    with pytest.raises(ValueError, match="no credit to ask about"):
        SalesTraceabilityService(shop["db"]).answer_credited(
            uuid4(), invoice.xero_invoice_id, line.xero_line_item_id, went_out=True, user_id=None
        )
    assert _left(shop) == 500


@pytest.mark.parametrize(("went_out", "needed"), [(None, 60), (True, 100), (False, 60)])
def test_the_planner_makes_what_the_customer_is_still_owed(shop, went_out, needed):
    """100 sold with none made yet, 40 credited: 60 to make, unless somebody says all 100 went out."""
    db, org = shop["db"], shop["org"]
    db.get(Organisation, org.id).go_live_date = date(2026, 7, 1)
    invoice, line = shop["invoice"](SOLD, 100)
    _credit(shop, invoice, 40)
    if went_out is not None:
        assert _answer(shop, invoice, line, went_out).status_code == 200
    (row,) = SalesTraceabilityService(db).sales_without_stock(org.id, since=date(2026, 7, 1))
    assert row["units"] == needed


def test_a_credited_sale_can_still_be_linked_to_the_event_it_sold_at(shop, waiting):
    """Its bottles left with the event, whatever was credited since: the link takes the whole line, unasked."""
    invoice, line, _note = waiting(100)
    service, where = SalesTraceabilityService(shop["db"]), (invoice.xero_invoice_id, line.xero_line_item_id)
    assert service._line_and_match(shop["org"].id, *where, at_outing=True)[3] == 100
    with pytest.raises(ValueError, match="went out"):
        service._line_and_match(shop["org"].id, *where)
