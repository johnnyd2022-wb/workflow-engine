"""wb INVENTORY-EDIT-OVERWRITES-SALE: editing a batch saves what the person changed and nothing else.

The edit sheet used to send every field back, so changing a supplier put the quantity back to what it
was when the page loaded, and a sale made since came off the books.
"""

import threading
import time
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.core.db import SessionLocal, db_session, engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from tests import test_sales_bize_invoices as invoices
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls


@pytest.fixture
def batch(db, shop):  # noqa: F811
    """A batch of 5 the page was opened on, before a sale took 3 of it."""
    lot_id = shop.lots[0].id
    InventoryRepository(db).consume_final_product_lot(shop.org_id, lot_id, "3")

    def now():
        db.expire_all()
        return db.get(InventoryItem, lot_id)

    now.url = f"/api/core/inventory/{lot_id}"
    now.id = lot_id
    return now


def while_a_sale_is_open(org_id, lot_id, act):
    """``act`` on its own connection while a sale of 1 from the lot is still open; then the sale is saved."""
    outcome = {}

    def run():
        try:
            outcome["value"] = act()
        finally:
            db_session.remove()

    with SessionLocal() as sale:
        InventoryRepository(sale).consume_final_product_lot(org_id, lot_id, "1", commit=False)
        pid = sale.execute(text("SELECT pg_backend_pid()")).scalar()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        waiting = text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))")
        deadline = time.monotonic() + 20
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as watch:
            while not watch.execute(waiting, {"pid": pid}).scalar():
                assert thread.is_alive() and time.monotonic() < deadline, "the edit never waited for the sale"
                time.sleep(0.02)
        sale.commit()
    thread.join(20)
    return outcome["value"]


def _edits(db, lot_id):  # noqa: F811
    return (
        db.query(EntityEvent)
        .filter(EntityEvent.entity_id == lot_id, EntityEvent.event_type == "inventory_item.updated")
        .all()
    )


def test_changing_the_supplier_leaves_the_stock_and_everything_else_alone(db, shop, batch):  # noqa: F811
    before = batch()
    kept = (before.name, before.unit, before.inventory_type, dict(before.extra_data), before.supplier_batch_number)
    resp = shop.client.put(batch.url, json={"supplier": "New supplier"})
    assert resp.status_code == 200 and resp.get_json()["quantity"] == "2"
    lot = batch()
    assert (lot.supplier, lot.quantity) == ("New supplier", 2)
    assert (lot.name, lot.unit, lot.inventory_type, dict(lot.extra_data), lot.supplier_batch_number) == kept
    (edit,) = _edits(db, batch.id)
    assert set(edit.diff) == {"supplier"}


def test_a_typed_quantity_is_refused_when_the_stock_moved_and_nothing_is_saved(db, shop, batch):  # noqa: F811
    body = {"quantity": "4", "quantity_seen": "5", "unit_seen": "units", "supplier": "New supplier"}
    resp = shop.client.put(batch.url, json=body)
    said = resp.get_json()
    assert resp.status_code == 409 and (said["code"], said["quantity"]) == ("quantity_changed", "2")
    assert "had 5 units when you opened it and has 2 units now" in said["error"]
    lot = batch()
    assert (lot.quantity, lot.supplier) == (2, None) and not _edits(db, batch.id)
    # They have seen the 2 now, and still say 4.
    assert shop.client.put(batch.url, json={**body, "quantity_seen": "2", "unit_seen": "units"}).status_code == 200
    lot = batch()
    assert (lot.quantity, lot.supplier) == (4, "New supplier")


@pytest.mark.parametrize(("quantity", "status", "left"), [("5", 409, 2), ("4", 409, 2), ("2", 200, 2)])
def test_a_page_from_before_this_never_moves_the_stock(shop, batch, quantity, status, left):  # noqa: F811
    lot = batch()
    whole = {"name": lot.name, "inventory_type": lot.inventory_type, "unit": lot.unit, "supplier": "New supplier"}
    resp = shop.client.put(batch.url, json={**whole, "quantity": quantity})
    assert resp.status_code == status and ("Reload the page" in resp.get_data(as_text=True)) is (status == 409)
    lot = batch()
    assert (lot.quantity, lot.supplier) == (left, "New supplier" if status == 200 else None)


@pytest.mark.parametrize(
    ("body", "status", "left"),
    [
        ({"new_quantity": "4", "quantity_seen": "5", "unit_seen": "units"}, 409, 2),
        ({"new_quantity": "4"}, 409, 2),
        ({"new_quantity": "4", "quantity_seen": "2", "unit_seen": "units"}, 200, 4),
    ],
)
def test_correcting_the_count_checks_what_the_page_showed(shop, batch, body, status, left):  # noqa: F811
    resp = shop.client.post(f"{batch.url}/adjust", json=body)
    assert (resp.status_code, batch().quantity) == (status, left), resp.get_json()


def test_metadata_is_added_to_what_the_batch_holds(shop, batch):  # noqa: F811
    number = batch().extra_data["batch_number"]
    assert shop.client.put(batch.url, json={"metadata": {"notes": "Top shelf"}}).status_code == 200
    assert batch().extra_data == {"batch_number": number, "notes": "Top shelf"}


@pytest.mark.parametrize("route", ["edit", "count"])
@pytest.mark.parametrize("seen", ["1", "2"])
def test_an_edit_waiting_for_a_sale_checks_what_the_sale_left(shop, batch, route, seen):  # noqa: F811
    """The sale is still open when the edit arrives, and commits 1 left of the 2 the page showed."""

    def act():
        if route == "edit":
            return shop.client.put(batch.url, json={"quantity": "4", "quantity_seen": seen, "unit_seen": "units"})
        return shop.client.post(
            f"{batch.url}/adjust", json={"new_quantity": "4", "quantity_seen": seen, "unit_seen": "units"}
        )

    resp = while_a_sale_is_open(shop.org_id, batch.id, act)
    if seen == "2":
        assert resp.status_code == 409 and resp.get_json()["quantity"] == "1"
    assert batch().quantity == Decimal(1 if seen == "2" else 4)


def test_a_supplier_change_waiting_for_a_sale_keeps_both(shop, batch):  # noqa: F811
    resp = while_a_sale_is_open(
        shop.org_id, batch.id, lambda: shop.client.put(batch.url, json={"supplier": "New supplier"})
    )
    lot = batch()
    assert (resp.status_code, lot.quantity, lot.supplier) == (200, 1, "New supplier")


# --- the unit is part of what the page showed ---------------------------------------------------------------


@pytest.fixture
def grams(db, shop, batch):  # noqa: F811
    """Two people open 5 g; one of them corrects the unit to kg and leaves the 5."""
    lot = batch()
    opened = {"quantity_seen": "5", "unit_seen": "g"}
    lot.unit = "g"
    InventoryRepository(db).set_inventory_item_quantity(lot.id, shop.org_id, "5")
    return opened


@pytest.mark.parametrize("route", ["edit", "count"])
def test_a_number_typed_beside_grams_is_not_saved_as_kilograms(shop, batch, grams, route):  # noqa: F811
    assert shop.client.put(batch.url, json={"unit": "kg", **grams}).status_code == 200
    if route == "edit":
        resp = shop.client.put(batch.url, json={"quantity": "4", "supplier": "New supplier", **grams})
    else:
        resp = shop.client.post(f"{batch.url}/adjust", json={"new_quantity": "4", **grams})
    said = resp.get_json()
    assert resp.status_code == 409 and (said["quantity"], said["unit"]) == ("5", "kg")
    assert "This had 5 g when you opened it and has 5 kg now." in said["error"]
    lot = batch()
    assert (lot.quantity, lot.unit, lot.supplier) == (5, "kg", None)


def test_a_new_unit_is_not_put_on_a_quantity_the_page_never_showed(shop, batch, grams, db):  # noqa: F811
    InventoryRepository(db).consume_final_product_lot(shop.org_id, batch.id, "3")
    resp = shop.client.put(batch.url, json={"unit": "kg", **grams})
    assert resp.status_code == 409 and "had 5 g when you opened it and has 2 g now" in resp.get_json()["error"]
    lot = batch()
    assert (lot.quantity, lot.unit) == (2, "g")


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"unit": "kg"}, 409),
        ({"quantity": "4", "quantity_seen": "5"}, 409),
        ({"unit": "kg", "quantity_seen": "5"}, 409),
        ({"unit": "g", "quantity": "5", "supplier": "New supplier"}, 200),
        ({"supplier": "New supplier"}, 200),
    ],
)
def test_a_page_that_does_not_say_both_changes_neither(shop, batch, grams, body, status):  # noqa: F811
    resp = shop.client.put(batch.url, json=body)
    lot = batch()
    assert (resp.status_code, lot.quantity, lot.unit) == (status, 5, "g"), resp.get_json()


def test_the_refusal_shows_whole_numbers_in_full(shop, batch, db):  # noqa: F811
    InventoryRepository(db).set_inventory_item_quantity(batch.id, shop.org_id, "60")
    seen = {"quantity_seen": "100", "unit_seen": "units"}
    said = shop.client.put(batch.url, json={"quantity": "40", **seen}).get_json()
    assert "This had 100 units when you opened it and has 60 units now." in said["error"]
    old = shop.client.put(batch.url, json={"quantity": "40"}).get_json()
    assert "This has 60 units now, and this page would set it to 40." in old["error"]
