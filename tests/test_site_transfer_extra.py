"""More arriving than was sent (S2S-SITES-MOVES, plan 7.1d): the extra comes off the source's books, never from nothing."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.db import SessionLocal
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.security.tenant_scope import unscoped
from app.features.site_transfers import routes, service
from tests.test_site_operations import released  # noqa: F401
from tests.test_site_transfers import Decision, payload, permit, post, start, transfers  # noqa: F401
from tests.test_sites import flask_app, world  # noqa: F401

EXTRA = {"confirm_extra": True, "extra_reason": "Miscounted when loading"}


def _path(transfer):
    return f"/api/core/site-transfers/{transfer['id']}/receipts"


def _books(db, fixture):
    """(left at the source, on the shelf at the destination, transfers, receipts)"""
    org_id = fixture[0].id
    with unscoped():
        db.expire_all()
        shelf = db.query(InventoryItem).filter(
            InventoryItem.org_id == org_id, InventoryItem.transfer_receipt_id.is_not(None)
        )
        return (
            db.get(InventoryItem, fixture[6]).quantity,
            sum((row.quantity for row in shelf), Decimal(0)),
            db.query(SiteStockTransfer).filter(SiteStockTransfer.org_id == org_id).count(),
            db.query(SiteStockReceipt).filter(SiteStockReceipt.org_id == org_id).count(),
        )


def test_the_extra_moves_from_the_source_and_nothing_is_created(transfers, db):
    transfer = start(transfers)
    answer = post(transfers[1], _path(transfer), {"quantity": "12", **EXTRA})
    assert answer.status_code == 201, answer.get_json()
    assert _books(db, transfers) == (8, 12, 2, 2)
    listed = transfers[1].get("/api/core/site-transfers").get_json()["transfers"]
    assert {(row["quantity"], row["status"], row["extra_reason"]) for row in listed} == {
        ("10.0000", "received", None),
        ("2.0000", "received", "Miscounted when loading"),
    }
    assert {row["consignment_reference"] for row in listed} == {"DOCKET-123"}
    with unscoped():
        extra = db.query(SiteStockTransfer).filter(SiteStockTransfer.quantity == 2).one()
        assert extra.source_snapshot["extra_on_arrival"]["transfer_id"] == transfer["id"]
        fragments = db.query(InventoryItem).filter(InventoryItem.transfer_receipt_id.is_not(None)).all()
        assert {row.supplier_batch_number for row in fragments} == {"ORIGINAL-BATCH"}
    assert transfers[1].get(f"/core/site-transfers/{extra.id}/docket").status_code == 200


def test_extra_after_part_of_the_delivery_was_received(transfers, db):
    transfer = start(transfers)
    assert post(transfers[1], _path(transfer), {"quantity": "4"}).status_code == 201
    assert post(transfers[1], _path(transfer), {"quantity": "7", **EXTRA}).status_code == 201
    assert _books(db, transfers) == (9, 11, 2, 3)


@pytest.mark.parametrize(
    "change",
    [
        {"confirm_extra": False},
        {"confirm_extra": None},
        {"confirm_extra": "true"},
        {"extra_reason": " "},
        {"quantity": "10"},
        {"quantity": "9"},
        {"quantity": "10.5"},
        {"quantity": "NaN"},
        {"quantity": "21"},  # one more than the source has left on its books
        {"short_quantity": "1"},
        {"source_item_id": str(uuid4())},
        {"occurred_on": "2020-01-01"},
    ],
)
def test_a_refusal_changes_nothing(transfers, db, change):
    transfer = start(transfers)
    answer = post(transfers[1], _path(transfer), {"quantity": "12", **EXTRA, **change})
    assert answer.status_code == 400, answer.get_json()
    assert _books(db, transfers) == (10, 0, 1, 0)


def test_the_books_running_short_says_what_to_do(transfers, db):
    transfer = start(transfers, quantity="19")
    error = post(transfers[1], _path(transfer), {"quantity": "21", **EXTRA}).get_json()["error"]
    assert "only 1 bottles left" in error and "Count that stock first" in error


def test_a_delivery_already_received_is_not_reopened(transfers, db):
    transfer = start(transfers)
    assert post(transfers[1], _path(transfer), {"quantity": "10"}).status_code == 201
    assert post(transfers[1], _path(transfer), {"quantity": "2", **EXTRA}).status_code == 400
    assert _books(db, transfers) == (10, 10, 1, 1)


def _wait_until_blocked(db, pid):
    for _ in range(100):
        blockers = db.execute(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}).scalar()
        db.rollback()
        if blockers:
            return
        time.sleep(0.05)
    pytest.fail("The second person never waited for the first")


SENT, MORE = {"quantity": "10"}, {"quantity": "12", **EXTRA}


@pytest.mark.parametrize(
    ("first", "second", "books"),
    [(MORE, MORE, (8, 12, 2, 2)), (MORE, SENT, (8, 12, 2, 2)), (SENT, MORE, (10, 10, 1, 1))],
    ids=["both-extra", "extra-first", "extra-second"],
)
def test_two_people_receiving_the_same_delivery_at_once(transfers, db, first, second, books):
    """Both have read ten in transit. The one who waits is refused whole, so nothing leaves the source twice."""
    org_id, actor, transfer = transfers[0].id, transfers[7], start(transfers)

    def receive(session, body):
        record = service.receive_with_extra if "confirm_extra" in body else service.receive
        with unscoped():
            return record(session, org_id, actor, transfer["id"], str(uuid4()), body, permit)

    with SessionLocal() as mine, SessionLocal() as theirs, unscoped(), ThreadPoolExecutor(1) as pool:
        stale = service.get_transfer(theirs, org_id, transfer["id"])  # held, so a plain read would keep it
        assert stale.received_quantity == 0
        pid = theirs.execute(text("SELECT pg_backend_pid()")).scalar()
        receive(mine, first)
        waiting = pool.submit(receive, theirs, second)
        try:
            _wait_until_blocked(db, pid)
        finally:
            mine.commit()
        with pytest.raises(service.TransferError, match="remaining transit"):
            waiting.result(timeout=20)
        theirs.rollback()
    assert _books(db, transfers) == books


def test_repeating_the_request_records_it_once(transfers, db):
    transfer, key = start(transfers), str(uuid4())
    body = {"quantity": "12", **EXTRA}
    first = post(transfers[1], _path(transfer), body, key)
    again = post(transfers[1], _path(transfer), body, key)
    assert again.status_code == 200 and again.get_json()["idempotent_replay"]
    assert again.get_json()["receipt_id"] == first.get_json()["receipt_id"]
    assert post(transfers[1], _path(transfer), {**body, "quantity": "13"}, key).status_code == 400
    assert post(transfers[1], _path(transfer), {"quantity": "12"}, key).status_code == 400
    assert _books(db, transfers) == (8, 12, 2, 2)


def test_the_module_decides_the_extra_and_a_refusal_undoes_all_of_it(transfers, db, monkeypatch):
    transfer, seen = start(transfers), []

    def refuse_second_dispatch(session, org_id, context):
        seen.append((context.operation, context.quantity, dict(context.approval)))
        return Decision(context.operation != "receipt" or context.quantity != 2, "Not covered")

    monkeypatch.setattr(routes, "_policy", refuse_second_dispatch)
    body = {"quantity": "12", **EXTRA, "approval": {"authority": "same_legal_entity"}}
    answer = post(transfers[1], _path(transfer), body)
    assert answer.status_code == 400 and answer.get_json()["error"] == "Not covered"
    assert seen == [("dispatch", 2, {"authority": "same_legal_entity"}), ("receipt", 10, {}), ("receipt", 2, {})]
    assert _books(db, transfers) == (10, 0, 1, 0)


def test_it_needs_the_permission_a_dispatch_needs(transfers, db, monkeypatch):
    transfer = start(transfers)
    monkeypatch.setattr(routes, "_requirements", lambda: {"fields": [], "authority_permission": "nobody.has_this"})
    assert post(transfers[1], _path(transfer), {"quantity": "12", **EXTRA}).status_code == 400
    assert _books(db, transfers) == (10, 0, 1, 0)
    assert post(transfers[1], _path(transfer), {"quantity": "10"}).status_code == 201


def test_stock_moved_since_is_not_guessed_at(transfers, db):
    from app.core.db.models.stock_location import StockLocation

    transfer = start(transfers)
    with unscoped():
        bay = StockLocation(org_id=transfers[0].id, name="Bay", site_id=UUID(transfer["source_site_id"]))
        db.add(bay)
        db.flush()
        db.query(InventoryItem).filter(InventoryItem.id == transfers[6]).update(
            {"location_id": bay.id}, synchronize_session=False
        )
        db.commit()
    answer = post(transfers[1], _path(transfer), {"quantity": "12", **EXTRA})
    assert answer.status_code == 400 and "moved since" in answer.get_json()["error"]


def test_another_business_cannot_use_it(transfers):
    transfer = start(transfers)
    assert post(transfers[3], _path(transfer), {"quantity": "12", **EXTRA}).status_code == 404
