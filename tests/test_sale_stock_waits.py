"""wb SALE-LOT-STALE-QUANTITY, two connections: a sale that waited for a batch counts from what is
there once it has it, never from what it read before it waited.

Each test holds the batch in one open sale while the real caller (a Xero sync, a biz-e invoice, a
batch chosen by hand, a return, a void, the consume-fifo route, a contract dispatch) reaches for it.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.core.db import SessionLocal, engine
from app.core.db import db_session as scoped_session
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from tests import test_sales_bize_invoices as invoices
from tests import test_xero_void_after_return as xero
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_contract_dispatch import API, contract  # noqa: F401 -- fixture re-export
from tests.test_excise import world  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft, _line

D = Decimal
WAIT = 20  # seconds; a lock wait shows within milliseconds, this only bounds a hung test

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls


def _held_by(pid: int) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"), {"pid": pid}
            ).scalar()
        )


def _while_another_sale_is_open(org_id, lot_id, act, *, takes="1"):
    """Run ``act`` on its own connection while another sale of ``takes`` from the lot is still open,
    then finish that sale. Returns what ``act`` returned, or the error it raised."""
    outcome: dict = {}

    def run():
        try:
            outcome["value"] = act()
        except Exception as exc:  # noqa: BLE001 - the test asserts on it
            outcome["value"] = exc
        finally:
            scoped_session.remove()

    with SessionLocal() as other:
        InventoryRepository(other).consume_final_product_lot(org_id, lot_id, takes, commit=False)
        pid = other.execute(text("SELECT pg_backend_pid()")).scalar()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + WAIT
        while thread.is_alive() and not _held_by(pid):
            assert time.monotonic() < deadline, "the caller neither finished nor waited for the other sale"
            time.sleep(0.02)
        assert thread.is_alive(), f"the caller never waited for the other sale: {outcome}"
        other.commit()
    thread.join(WAIT)
    assert not thread.is_alive(), "the caller never finished"
    return outcome["value"]


def _qty(db, lot_id) -> Decimal:  # noqa: F811
    db.expire_all()
    return D(str(db.get(InventoryItem, lot_id).quantity))


def _assert_every_change_is_kept(db, lot_id, expected):  # noqa: F811
    """The lot holds ``expected``, and each recorded change starts from where the last one ended."""
    assert _qty(db, lot_id) == D(expected)
    changes = [
        e.payload
        for e in db.query(EntityEvent)
        .filter(EntityEvent.entity_id == lot_id, EntityEvent.event_type == "inventory_item.quantity_adjusted")
        .order_by(EntityEvent.seq)
    ]
    for earlier, later in zip(changes, changes[1:], strict=False):
        assert D(later["quantity_before"]) == D(earlier["quantity_after"])
    assert D(changes[-1]["quantity_after"]) == D(expected)


def _approved(shop, quantity):  # noqa: F811
    """A biz-e invoice for ``quantity``, approved: it takes from batch 1 (5) first, then batch 2 (20)."""
    draft = _draft(shop, lines=[_line(shop, quantity=quantity)])
    resp = shop.client.post(f"/api/crm/invoices/{draft['id']}/approve")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def _sale_line(db, shop, lot_id):  # noqa: F811
    return (
        db.query(SalesFifoAllocation.id)
        .filter(SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.inventory_item_id == lot_id)
        .scalar()
    )


def test_a_return_that_waits_for_a_sale_keeps_that_sale(db, shop):  # noqa: F811
    """20 bottles, 5 sold (15 left). One comes back while another sells: 15 - 1 + 1 = 15, not 16."""
    empty, lot = (row.id for row in shop.lots)
    _approved(shop, 10)
    assert (_qty(db, empty), _qty(db, lot)) == (D("0"), D("15"))
    line = _sale_line(db, shop, lot)
    resp = _while_another_sale_is_open(
        shop.org_id,
        lot,
        lambda: shop.client.post(
            "/api/crm/returns", json={"allocation_id": str(line), "condition": "resaleable", "quantity": "1"}
        ),
    )
    assert resp.status_code == 201, resp.get_json()
    _assert_every_change_is_kept(db, lot, "15")


def test_a_contract_dispatch_that_waits_for_a_sale_keeps_that_sale(contract):  # noqa: F811
    order, lot = contract["order"]()
    lot_id = lot.id
    body = {
        "moved_at": "2026-08-12T10:00",
        "carrier": "Mainfreight",
        "consignment_note": "MF-1",
        "lines": [{"inventory_item_id": str(lot_id), "quantity": "48"}],
    }
    url = f"{API}/{order.id}/dispatches"
    resp = _while_another_sale_is_open(contract["org"].id, lot_id, lambda: contract["client"].post(url, json=body))
    assert resp.status_code == 201, resp.get_json()
    _assert_every_change_is_kept(contract["db"], lot_id, "71")


def test_approving_a_biz_e_invoice_that_waits_for_a_sale_keeps_that_sale(db, shop):  # noqa: F811
    first, second = (row.id for row in shop.lots)
    draft = _draft(shop, lines=[_line(shop, quantity=7)])
    resp = _while_another_sale_is_open(
        shop.org_id, first, lambda: shop.client.post(f"/api/crm/invoices/{draft['id']}/approve")
    )
    assert resp.status_code == 200, resp.get_json()
    _assert_every_change_is_kept(db, first, "0")
    _assert_every_change_is_kept(db, second, "17")


def test_voiding_a_biz_e_invoice_that_waits_for_a_sale_keeps_that_sale(db, shop):  # noqa: F811
    first = shop.lots[0].id
    sale = _approved(shop, 3)
    resp = _while_another_sale_is_open(
        shop.org_id, first, lambda: shop.client.post(f"/api/crm/invoices/{sale['id']}/void")
    )
    assert resp.status_code == 200, resp.get_json()
    _assert_every_change_is_kept(db, first, "4")


def test_choosing_a_batch_by_hand_that_waits_for_a_sale_keeps_that_sale(db, shop):  # noqa: F811
    first, second = (row.id for row in shop.lots)
    db.add(SalesTraceabilityConfig(org_id=shop.org_id, matching_strategy="manual"))
    db.commit()
    sale = _approved(shop, 3)
    line_key = f"bize:{sale['line_items'][0]['id']}"
    body = {
        "invoice_id": sale["xero_invoice_id"],
        "line_key": line_key,
        "picks": [{"inventory_item_id": str(second), "quantity": "3"}],
    }
    resp = _while_another_sale_is_open(
        shop.org_id, second, lambda: shop.client.post("/api/crm/matching/assign", json=body)
    )
    assert resp.status_code == 200, resp.get_json()
    _assert_every_change_is_kept(db, second, "16")
    assert _qty(db, first) == D("5")


def test_the_consume_fifo_route_that_waits_for_a_sale_keeps_that_sale(db, shop):  # noqa: F811
    first = shop.lots[0].id
    body = {"source_output_id": str(shop.mapping.biz_e_source_output_id), "quantity": "2"}
    resp = _while_another_sale_is_open(
        shop.org_id, first, lambda: shop.client.post("/api/core/inventory/consume-fifo", json=body)
    )
    assert resp.status_code == 200, resp.get_json()
    _assert_every_change_is_kept(db, first, "2")


@pytest.mark.parametrize("status", ["AUTHORISED", "VOIDED"])
def test_a_xero_sync_that_waits_for_a_sale_keeps_that_sale(db, shop, monkeypatch, status):  # noqa: F811
    from app.features.crm.services import xero_api_client as api
    from app.features.crm.services.xero_sync_service import XeroSyncService
    from tests.test_crm_contact_sync import _connect

    monkeypatch.undo()  # the shop refuses any Xero client; this one is faked below
    org_id, first = shop.org_id, shop.lots[0].id
    shop.mapping.xero_description_pattern = "Dry gin"
    db.commit()
    _connect(db, org_id)
    now = {"status": "AUTHORISED"}

    def one_invoice(self, **kw):
        sale = xero._xero_sale(now["status"], 3)
        sale.updated_date_utc = datetime.now(UTC)
        sale.date = date(2026, 12, 1)
        return [sale]

    monkeypatch.setattr(api.XeroAPIClient, "get_all_contacts", lambda self, **kw: [])
    monkeypatch.setattr(api.XeroAPIClient, "get_all_invoices", one_invoice)
    monkeypatch.setattr(api.XeroAPIClient, "fetch_all_credit_notes", lambda self, **kw: [])

    def sync():
        with SessionLocal() as session:
            result = XeroSyncService(session).full_sync(org_id, triggered_by="test")
            return list(result.errors)

    if status == "VOIDED":
        assert sync() == []
        assert _qty(db, first) == D("2")
        now["status"] = "VOIDED"
    assert _while_another_sale_is_open(org_id, first, sync) == []
    _assert_every_change_is_kept(db, first, "1" if status == "AUTHORISED" else "4")


# --- the last bottles --------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["oldest first", "chosen batch"])
def test_two_sales_of_the_last_bottles_never_take_more_than_is_there(db, shop, how):  # noqa: F811
    """Five left, two sales of four at once: one takes four, the other is told only one is left."""
    first, second = (row.id for row in shop.lots)
    InventoryRepository(db).consume_final_product_lot(shop.org_id, second, "20")
    url, body = (
        "/api/core/inventory/consume-fifo",
        {
            "source_output_id": str(shop.mapping.biz_e_source_output_id),
            "quantity": "4",
        },
    )
    if how == "chosen batch":
        db.add(SalesTraceabilityConfig(org_id=shop.org_id, matching_strategy="manual"))
        db.commit()
        sale = _approved(shop, 4)
        url, body = (
            "/api/crm/matching/assign",
            {
                "invoice_id": sale["xero_invoice_id"],
                "line_key": f"bize:{sale['line_items'][0]['id']}",
                "picks": [{"inventory_item_id": str(first), "quantity": "4"}],
            },
        )
    resp = _while_another_sale_is_open(shop.org_id, first, lambda: shop.client.post(url, json=body), takes="4")
    assert resp.status_code == 400 and "1" in resp.get_json()["error"], resp.get_json()
    _assert_every_change_is_kept(db, first, "1")
    assert not db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == shop.org_id).count()


# --- a caller that already holds the batch ------------------------------------------------------


def _fifo(repo, shop, lot_id, quantity):  # noqa: F811
    return repo.consume_final_product_fifo(shop.org_id, shop.mapping.biz_e_source_output_id, quantity, commit=False)


def _chosen(repo, shop, lot_id, quantity):  # noqa: F811
    return repo.consume_final_product_lot(shop.org_id, lot_id, quantity, commit=False)


def _put_back(repo, shop, lot_id, quantity):  # noqa: F811
    return repo.reverse_final_product_fifo_consumption(shop.org_id, lot_id, quantity, commit=False)


@pytest.mark.parametrize(("change", "left"), [(_fifo, "3"), (_chosen, "3"), (_put_back, "5")])
def test_a_caller_holding_the_batch_still_counts_from_what_is_there_now(db, shop, change, left):  # noqa: F811
    first = shop.lots[0].id
    _ = shop.mapping.biz_e_source_output_id  # loaded here, not by the worker

    def act():
        with SessionLocal() as session:
            held = session.get(InventoryItem, first)
            assert held.quantity == 5
            change(InventoryRepository(session), shop, first, "1")
            session.commit()

    assert _while_another_sale_is_open(shop.org_id, first, act) is None
    _assert_every_change_is_kept(db, first, left)


@pytest.mark.parametrize("change", [_fifo, _chosen, _put_back])
def test_reading_the_batch_again_keeps_an_earlier_unsaved_change(db, shop, change):  # noqa: F811
    first = shop.lots[0].id
    with SessionLocal() as session:
        repo = InventoryRepository(session)
        repo.lock_lots(shop.org_id, lambda: sorted(lot.id for lot in shop.lots))  # all of them before any change
        held = session.get(InventoryItem, first)
        held.supplier = "Changed first, not yet written"
        change(repo, shop, first, "1")
        assert held.supplier == "Changed first, not yet written"
        session.commit()
    db.expire_all()
    assert db.get(InventoryItem, first).supplier == "Changed first, not yet written"


@pytest.mark.parametrize("change", [_fifo, _chosen, _put_back])
def test_an_unsaved_quantity_is_refused_never_quietly_dropped(db, shop, change):  # noqa: F811
    """A quantity set outside the guard and not yet written: the sale stops, it doesn't reload over it."""
    first = shop.lots[0].id
    with SessionLocal() as session:
        held = session.get(InventoryItem, first)
        held.quantity = D("2")
        with pytest.raises(Exception, match="(?i)quantity"):
            change(InventoryRepository(session), shop, first, "1")
        session.rollback()
    assert _qty(db, first) == D("5")
