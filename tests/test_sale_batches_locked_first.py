"""A sale locks every batch it needs before it changes the first (WB SALE-LINES-LOCK-ONE-BY-ONE).

The first stock event takes a lock the whole business shares until it is saved. A sale that took its second batch
after that could deadlock with somebody changing that batch: they held it, and waited for the event lock. A Xero
sync and "Re-run matching" save each invoice as they go, so nobody waits for a whole backlog.
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
import threading
import time
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

from app.core.db import SessionLocal, engine
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests.product_outputs import link_product
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_sales_bize_invoices import _draft, _line, db, shop, xero_calls  # noqa: F401
from tests.test_xero_void_return_concurrency import _in_thread

WAIT = 20


@pytest.fixture
def two(db, shop):
    """A second product with one batch, and an invoice line of each."""
    rum = InventoryRepository(db).create_inventory_item(
        shop.org_id, name="Rum", quantity="20", unit="units", inventory_type="final_product"
    )
    mapping = ProductMapping(
        org_id=shop.org_id,
        biz_e_product_name="Rum",
        biz_e_source_output_id=link_product(db, shop.org_id, "Rum"),
        xero_description_pattern="Rum bottle",
        match_type="exact",
    )
    db.add(mapping)
    db.commit()
    lots = [shop.lots[0].id, rum.id]

    def lines(quantity):
        return [_line(shop, quantity), {**_line(shop, quantity), "product_mapping_id": str(mapping.id)}]

    return SimpleNamespace(shop=shop, lots=lots, lines=lines, rum=mapping)


def _add_one(org_id, lot_id):
    def work(session):
        repo = InventoryRepository(session)
        lot = repo.get_inventory_item_by_id_for_update(lot_id, org_id)
        repo.set_inventory_item_quantity(lot_id, org_id, str(Decimal(str(lot.quantity)) + 1), commit=False)

    return work


def _while_somebody_changes_each_batch(org_id, lots, first):
    """Run ``first``, stop it at its first stock event, and let somebody else change each batch before it goes on."""
    wrote, go_on = threading.Event(), threading.Event()
    outcome: dict = {}

    def run():
        try:
            outcome["value"] = first()
        except Exception as exc:  # noqa: BLE001 - the test asserts on it
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)

    def pause(conn, cursor, statement, parameters, context, executemany):
        if threading.current_thread() is thread and "INSERT INTO entity_events" in statement and not wrote.is_set():
            wrote.set()
            go_on.wait(WAIT)

    event.listen(engine, "after_cursor_execute", pause)
    try:
        thread.start()
        assert wrote.wait(WAIT), outcome
        others = [_in_thread(_add_one(org_id, lot_id)) for lot_id in lots]
        blocked = text("SELECT count(*) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0")
        until = time.monotonic() + WAIT
        with engine.connect() as watch:
            while watch.scalar(blocked) < len(lots):
                assert time.monotonic() < until, "the others neither finished nor waited"
                watch.rollback()
                time.sleep(0.02)
        go_on.set()
        thread.join(WAIT)
        for other, _result in others:
            other.join(WAIT)
    finally:
        go_on.set()
        event.remove(engine, "after_cursor_execute", pause)
    assert "error" not in outcome, outcome
    assert [result.get("error") for _other, result in others] == [None] * len(lots)
    return outcome["value"]


def _left(db, lots):
    db.expire_all()
    return [Decimal(str(db.get(InventoryItem, lot_id).quantity)) for lot_id in lots]


def _http(shop, method, url, **body):
    def send():
        with shop.app.app_context():
            return getattr(shop.client, method)(url, **({"json": body} if body else {}))

    return send


def test_approving_an_invoice_with_two_products(db, two):
    invoice = _draft(two.shop, two.lines(3))
    approve = _http(two.shop, "post", f"/api/crm/invoices/{invoice['id']}/approve")
    answer = _while_somebody_changes_each_batch(two.shop.org_id, two.lots, approve)
    assert answer.status_code == 200, answer.get_json()
    assert _left(db, two.lots) == [3, 18]


@pytest.mark.parametrize("action", ["edit", "void"])
def test_editing_and_voiding_an_invoice_with_two_products(db, two, action):
    invoice = _draft(two.shop, two.lines(3))
    url = f"/api/crm/invoices/{invoice['id']}"
    approved = two.shop.client.post(f"{url}/approve").get_json()["invoice"]
    if action == "edit":
        lines = [{**new, "id": old["id"]} for new, old in zip(two.lines(2), approved["line_items"], strict=True)]
        work, left = _http(two.shop, "patch", url, line_items=lines), [4, 19]
    else:
        work, left = _http(two.shop, "post", f"{url}/void"), [6, 21]
    answer = _while_somebody_changes_each_batch(two.shop.org_id, two.lots, work)
    assert answer.status_code == 200, answer.get_json()
    assert _left(db, two.lots) == left


def _xero_invoices(db, two, *quantities):
    """One Xero invoice a day, each selling this many of both products."""
    gin = db.query(ProductMapping).filter_by(id=two.shop.mapping.id).one()
    for number, quantity in enumerate(quantities):
        invoice = XeroInvoice(
            org_id=two.shop.org_id,
            xero_invoice_id=f"xi-{number}",
            xero_tenant_id="tenant",
            invoice_number=f"INV-{number}",
            invoice_type="ACCREC",
            status="AUTHORISED",
            date=date(2026, 12, 1) + timedelta(days=number),
        )
        db.add(invoice)
        db.flush()
        for name in (gin.xero_description_pattern, "Rum bottle"):
            db.add(
                XeroInvoiceLineItem(
                    org_id=two.shop.org_id,
                    invoice_id=invoice.id,
                    xero_line_item_id=f"xi-{number}-{name[:3]}",
                    description=name,
                    quantity=quantity,
                )
            )
    db.commit()


@pytest.mark.parametrize("commit", [True, False])
def test_matching_a_xero_invoice_with_two_products(db, two, commit):
    _xero_invoices(db, two, 3)

    def match():
        session = SessionLocal()
        try:
            summary = SalesTraceabilityService(session).reconcile_org(
                two.shop.org_id, **({"commit": True} if commit else {})
            )
            session.commit()
            return summary
        finally:
            session.close()

    assert _while_somebody_changes_each_batch(two.shop.org_id, two.lots, match)["allocated"] == 2
    assert _left(db, two.lots) == [3, 18]


def test_choosing_batches_for_a_line_over_two(db, two):
    _xero_invoices(db, two, 6)
    lots = [lot.id for lot in two.shop.lots]

    def assign():
        session = SessionLocal()
        try:
            picks = [
                {"inventory_item_id": str(lots[1]), "quantity": 3},
                {"inventory_item_id": str(lots[0]), "quantity": 3},
            ]
            SalesTraceabilityService(session).assign_line(two.shop.org_id, "xi-0", "xi-0-WG7", picks)
            session.commit()
        finally:
            session.close()

    _while_somebody_changes_each_batch(two.shop.org_id, lots, assign)
    assert _left(db, lots) == [3, 18]


@pytest.mark.parametrize("person", [True, False])
def test_stock_can_change_between_the_invoices_of_a_backlog(db, two, monkeypatch, person):
    """By the second invoice the first is saved, so another batch can be changed without waiting for the rest."""
    _xero_invoices(db, two, 1, 1, 1)
    spare = (
        InventoryRepository(db)
        .create_inventory_item(two.shop.org_id, name="Juniper", quantity="1", unit="kg", inventory_type="raw_material")
        .id
    )
    db.commit()
    match_lines, seen = SalesTraceabilityService._match_lines, []

    def watched(self, org_id, invoice, **options):
        with SessionLocal() as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            _add_one(org_id, spare)(other)
            seen.append(other.query(SalesFifoAllocation).filter_by(org_id=org_id).count())
            other.commit()
        return match_lines(self, org_id, invoice, **options)

    monkeypatch.setattr(SalesTraceabilityService, "_match_lines", watched)
    if person:
        assert two.shop.client.post("/api/crm/matching/run").status_code == 200
    else:
        SalesTraceabilityService(db).reconcile_org(two.shop.org_id, commit=True)
    assert seen == [0, 2, 4]


def test_a_batch_that_turns_up_part_way_waits_for_the_next_run(db, two):
    """Matched all at once, a run only takes from what it locked: locking more after its first event could deadlock."""
    service = SalesTraceabilityService(db)
    output_id = two.rum.biz_e_source_output_id
    with pytest.raises(ValueError, match="Insufficient stock"):
        service.inventory.consume_final_product_fifo(two.shop.org_id, output_id, "1", commit=False, within=set())
    db.rollback()
    assert service.inventory.consume_final_product_fifo(two.shop.org_id, output_id, "1", within={two.lots[1]})
