"""Who paid for stock, and the Xero purchase that did (wb LIVE-COGS-PAIDBY).

Both optional on every way of adding stock; neither may stop stock being added or count a cost twice.
"""

# ruff: noqa: F811 -- fixtures are re-exported and used as test arguments

from __future__ import annotations

import importlib
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import inspect

from app.core.db.models.user import UserRole
from app.features.costing import paid_for
from app.features.costing.models import LotCostEntry, PaidForChoice, PurchaseLine, StockReceiptPayer
from tests.costing_helpers import lot, new_org, purge, user_client
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_costing_allocations import _allocations, _link, _record, _row, _sync_purchase
from tests.test_costing_purchases import FakeXero, connect

D = Decimal
API = "/api/core/costing"
CHOICES = f"{API}/paid-for-choices"


@pytest.fixture
def plain(db, flask_app):
    """A business with no accounting connected."""
    org = new_org(db)
    yield org, user_client(db, flask_app, org)
    purge(db, org)


@pytest.fixture
def connected(db, flask_app, monkeypatch):
    """A business connected to a pretend Xero. The org is kept as its id: requests end its session."""
    org = new_org(db)
    org_id = SimpleNamespace(id=org.id)
    connect(db, org.id)
    client = user_client(db, flask_app, org)
    yield {"org": org_id, "fake": FakeXero().install(monkeypatch)}, client
    purge(db, org_id)


def lot_cost(client, item_id):
    response = client.get(f"{API}/lots/{item_id}/cost")
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _add(client, **body):
    payload = {"name": "Kawakawa", "quantity": "5", "unit": "kg", "inventory_type": "raw_material", **body}
    response = client.post("/api/core/inventory", json=payload, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code in (200, 201), response.get_json()
    return response.get_json()


def _choices(client):
    return {c["name"]: c for c in client.get(CHOICES).get_json()["choices"]}


def _payers(client, item_id):
    receipts = lot_cost(client, item_id)["paid_for"]
    return [(r["quantity"], r["choice"] and r["choice"]["name"]) for r in receipts]


def _typed(db, item_id):
    db.expire_all()
    rows = db.query(LotCostEntry).filter(LotCostEntry.inventory_item_id == UUID(item_id), LotCostEntry.is_active)
    return [row.amount for row in rows]


# --- the list ------------------------------------------------------------------------------------------------


def test_every_business_starts_with_three_choices_and_reading_them_writes_nothing(plain, db):
    org, client = plain
    first = client.get(CHOICES).get_json()["choices"]
    assert [(c["name"], c["is_active"]) for c in first] == [
        ("Business account", True),
        ("Credit card", True),
        ("Owner personally", True),
    ]
    assert client.get(CHOICES).get_json()["choices"] == first, "the ids hold still"
    assert db.query(PaidForChoice).filter(PaidForChoice.org_id == org.id).count() == 0


def test_a_business_adds_renames_retires_and_brings_back_a_choice(plain):
    _org, client = plain
    made = client.post(CHOICES, json={"name": "  Sam’s   card "})
    assert (made.status_code, made.get_json()["name"]) == (201, "Sam’s card")
    mine = f"{CHOICES}/{made.get_json()['id']}"
    assert client.put(mine, json={"name": "Visa"}).get_json()["name"] == "Visa"
    assert client.put(mine, json={"is_active": False}).get_json()["is_active"] is False
    assert client.post(CHOICES, json={"name": "visa"}).status_code == 201, "a retired name is free"
    taken = client.put(mine, json={"is_active": True})
    assert (taken.status_code, taken.get_json()["error"]) == (409, "Visa is already on the list")
    assert client.put(mine, json={"name": "Visa 2", "is_active": True}).status_code == 200


@pytest.mark.parametrize("name", ["credit CARD", " Owner  personally "])
def test_a_name_in_use_is_refused_even_before_a_starter_is_stored(plain, name):
    _org, client = plain
    assert client.post(CHOICES, json={"name": name}).status_code == 409


@pytest.mark.parametrize("body", [{}, {"name": " "}, {"name": "x" * 61}, {"name": 5}, {"name": "A", "id": "b"}])
def test_a_bad_choice_is_refused(plain, body):
    _org, client = plain
    assert client.post(CHOICES, json=body).status_code == 400


def test_the_list_stays_short(plain):
    _org, client = plain
    for number in range(paid_for.MAX_CHOICES - 3):
        assert client.post(CHOICES, json={"name": f"Card {number}"}).status_code == 201
    assert client.post(CHOICES, json={"name": "One more"}).status_code == 400


# --- who paid, with no accounting connected --------------------------------------------------------------------


def test_who_paid_is_kept_and_changes_no_cost(plain, db):
    _org, client = plain
    owner = _choices(client)["Owner personally"]["id"]
    noted = _add(client, total_paid="50", paid_for_choice_id=owner)
    assert "paid_for_problems" not in noted
    assert _payers(client, noted["id"]) == [("5", "Owner personally")]
    assert D(lot_cost(client, noted["id"])["unit_cost"]) == 10

    unpriced = _add(client, name="Horopito", paid_for_choice_id=owner)
    assert _payers(client, unpriced["id"]) == [("5", "Owner personally")]
    assert _typed(db, unpriced["id"]) == []

    silent = _add(client, name="Manuka", total_paid="20")
    assert _payers(client, silent["id"]) == [("5", None)]


def test_a_renamed_or_retired_choice_still_reads_on_old_stock(plain):
    _org, client = plain
    card = _choices(client)["Credit card"]["id"]
    added = _add(client, paid_for_choice_id=card)
    client.put(f"{CHOICES}/{card}", json={"name": "ANZ Visa"})
    assert _payers(client, added["id"]) == [("5", "ANZ Visa")]
    client.put(f"{CHOICES}/{card}", json={"is_active": False})
    assert _payers(client, added["id"]) == [("5", "ANZ Visa")]
    # A form opened before it was retired still saves what the person chose.
    late = _add(client, name="Horopito", paid_for_choice_id=card)
    assert _payers(client, late["id"]) == [("5", "ANZ Visa")]


def test_each_scanned_delivery_keeps_its_own_payer(plain):
    _org, client = plain
    choices = _choices(client)
    first = _add(client, barcode="9400000000017", paid_for_choice_id=choices["Credit card"]["id"])
    _add(client, barcode="9400000000017", quantity="2", paid_for_choice_id=choices["Owner personally"]["id"])
    _add(client, barcode="9400000000017", quantity="1")
    assert _payers(client, first["id"]) == [("5", "Credit card"), ("2", "Owner personally"), ("1", None)]


def test_a_file_takes_one_payer_for_every_row(plain):
    _org, client = plain
    owner = _choices(client)["Owner personally"]["id"]
    rows = [
        {"row_index": 2, "name": "Orris root", "quantity": "2", "unit": "kg", "total_paid": "30"},
        {"row_index": 3, "name": "Angelica", "quantity": "1", "unit": "kg"},
    ]
    body = client.post("/api/core/inventory/csv-commit", json={"rows": rows, "paid_for_choice_id": owner}).get_json()
    assert [_payers(client, made["id"]) for made in body["created"]] == [
        [("2", "Owner personally")],
        [("1", "Owner personally")],
    ]
    assert D(lot_cost(client, body["created"][0]["id"])["unit_cost"]) == 15


def test_who_paid_can_be_said_changed_and_cleared_later(plain, db):
    org, client = plain
    choices = _choices(client)
    item = _add(client)
    (receipt,) = lot_cost(client, item["id"])["paid_for"]
    url = f"{API}/lots/{item['id']}/receipts/{receipt['receipt_id']}/paid-for"
    for name in ("Credit card", "Business account"):
        body = client.put(url, json={"choice_id": choices[name]["id"]}).get_json()
        assert body["paid_for"][0]["choice"]["name"] == name
    assert db.query(StockReceiptPayer).filter(StockReceiptPayer.org_id == org.id).count() == 1
    assert client.put(url, json={"choice_id": None}).get_json()["paid_for"][0]["choice"] is None
    assert client.put(url, json={"choice_id": str(uuid4())}).status_code == 404
    other = _add(client, name="Horopito")
    assert client.put(url.replace(item["id"], other["id"]), json={"choice_id": None}).status_code == 404


def test_a_choice_that_isnt_ours_never_stops_the_stock(plain, db, flask_app):
    _org, client = plain
    other = new_org(db)
    try:
        theirs = _choices(user_client(db, flask_app, other))["Credit card"]["id"]
        added = _add(client, total_paid="50", paid_for_choice_id=theirs)
        assert added["paid_for_problems"] == ["Who paid wasn’t saved, because that choice isn’t on your list."]
        assert _payers(client, added["id"]) == [("5", None)]
        assert D(lot_cost(client, added["id"])["unit_cost"]) == 10
        assert client.put(f"{CHOICES}/{theirs}", json={"name": "Mine now"}).status_code == 404
    finally:
        purge(db, other)


def test_someone_who_may_not_enter_costs_adds_stock_and_sets_nothing(plain, db, flask_app):
    org, client = plain
    owner = _choices(client)["Owner personally"]["id"]
    production = user_client(db, flask_app, org, role=UserRole.PRODUCTION)
    added = _add(production, paid_for_choice_id=owner)
    assert _payers(client, added["id"]) == [("5", None)]
    assert production.get(CHOICES).status_code == 403
    viewer = user_client(db, flask_app, org, permissions=["inventory.view", "costs.view"])
    assert viewer.get(CHOICES).status_code == 200
    assert viewer.post(CHOICES, json={"name": "Mine"}).status_code == 403


# --- the purchase that paid ---------------------------------------------------------------------------------------


def test_with_no_xero_there_are_no_purchases_to_link(plain):
    _org, client = plain
    assert client.get(f"{API}/purchases/open").get_json() == {"purchases": []}


def test_the_purchase_is_the_price_so_the_cost_counts_once(connected, db):
    world, client = connected
    _doc, line, *_ = _sync_purchase(world, db, "90")
    (offered,) = client.get(f"{API}/purchases/open").get_json()["purchases"]
    assert (offered["line_id"], offered["payee"], D(offered["open"])) == (str(line.id), "Botanical Supply Co", 90)

    card = _choices(client)["Credit card"]["id"]
    added = _add(client, quantity="9", total_paid="90", paid_for_choice_id=card, purchase_line_id=str(line.id))
    assert "paid_for_problems" not in added
    cost = lot_cost(client, added["id"])
    assert (D(cost["unit_cost"]), cost["source"], cost["provenance"]["kind"]) == (10, "purchase", "purchase")
    assert _typed(db, added["id"]) == [], "the typed total isn't kept beside the purchase"
    assert _payers(client, added["id"]) == [("9", "Credit card")]
    assert db.get(PurchaseLine, line.id).state == "recorded"
    assert client.get(f"{API}/purchases/open").get_json() == {"purchases": []}


def test_a_blank_total_takes_all_that_is_left_and_a_part_leaves_the_rest(connected, db):
    world, client = connected
    _doc, line, *_ = _sync_purchase(world, db, "90")
    _add(client, total_paid="60", purchase_line_id=str(line.id))
    (offered,) = client.get(f"{API}/purchases/open").get_json()["purchases"]
    assert D(offered["open"]) == 30
    rest = _add(client, name="Horopito", purchase_line_id=str(line.id))
    assert D(lot_cost(client, rest["id"])["unit_cost"]) == 6
    assert sum(a.amount for a in _allocations(db, world["org"].id, line.id)) == 90


@pytest.mark.parametrize(
    ("spent_first", "reason"),
    [("40", "That purchase has only $50.00 left on it"), ("90", "That purchase is no longer waiting to be recorded")],
)
def test_a_purchase_that_cant_pay_never_stops_the_stock(connected, db, spent_first, reason):
    world, client = connected
    _doc, line, *_ = _sync_purchase(world, db, "90")
    assert _record(client, line.id, [_row("Juniper", 1, spent_first)]).status_code == 200
    added = _add(client, total_paid="60", purchase_line_id=str(line.id))
    assert added["paid_for_problems"] == [
        f"It isn’t linked to the Xero purchase. {reason}. The total you typed is its cost instead."
    ]
    assert D(lot_cost(client, added["id"])["unit_cost"]) == 12
    assert sum(a.amount for a in _allocations(db, world["org"].id, line.id)) == D(spent_first)


def test_a_free_delivery_leaves_the_purchase_alone(connected, db):
    world, client = connected
    _doc, line, *_ = _sync_purchase(world, db, "90")
    free = _add(client, total_paid="0", purchase_line_id=str(line.id))
    assert "You typed $0.00" in free["paid_for_problems"][0]
    assert D(lot_cost(client, free["id"])["unit_cost"]) == 0
    assert _allocations(db, world["org"].id, line.id) == []


def test_another_businesss_purchase_is_never_linked(connected, plain, db):
    world, _client = connected
    _org, client = plain
    _doc, line, *_ = _sync_purchase(world, db, "90")
    added = _add(client, purchase_line_id=str(line.id))
    assert added["paid_for_problems"] == ["It isn’t linked to the Xero purchase. Purchase not found."]
    assert _allocations(db, world["org"].id, line.id) == []


def test_a_later_delivery_has_its_own_purchase_and_price(connected, db):
    """Lot of 5 kg for $90 from Xero; 5 kg more scanned in for $10 typed, then 2 kg from another purchase for $20."""
    world, client = connected
    _doc, first, *_ = _sync_purchase(world, db, "90")
    code = {"barcode": "9400000000024"}
    item = _add(client, **code, purchase_line_id=str(first.id))
    typed = _add(client, **code, total_paid="10")
    assert typed["id"] == item["id"]
    assert D(lot_cost(client, item["id"])["unit_cost"]) == 10

    _doc, second, *_ = _sync_purchase(world, db, "20", description="More juniper")
    _add(client, **code, quantity="2", total_paid="20", purchase_line_id=str(second.id))
    cost = lot_cost(client, item["id"])
    assert (D(cost["unit_cost"]), D(cost["priced_quantity"])) == (10, 12)
    assert _typed(db, item["id"]) == [10]

    again = _add(client, **code, quantity="1", purchase_line_id=str(second.id))
    assert "no longer waiting" in again["paid_for_problems"][0]


def test_the_purchases_page_still_replaces_a_typed_price_and_keeps_who_paid(connected, db):
    world, client = connected
    owner = _choices(client)["Owner personally"]["id"]
    added = _add(client, total_paid="50", paid_for_choice_id=owner)
    _doc, line, *_ = _sync_purchase(world, db, "90")
    linked = _link(client, line.id, [{"inventory_item_id": added["id"], "amount": "90"}])
    assert linked.status_code == 200, linked.get_json()
    cost = lot_cost(client, added["id"])
    assert (D(cost["unit_cost"]), cost["source"]) == (18, "purchase")
    assert _payers(client, added["id"]) == [("5", "Owner personally")]


def test_only_stock_you_bought_can_be_linked(connected, db):
    world, client = connected
    _doc, line, *_ = _sync_purchase(world, db, "90")
    added = _add(
        client, inventory_type="work_in_progress", untracked=True, notes="Found", purchase_line_id=str(line.id)
    )
    assert "Only raw materials and finished goods" in added["paid_for_problems"][0]
    assert _allocations(db, world["org"].id, line.id) == []


# --- the tables ---------------------------------------------------------------------------------------------------


def test_deleting_stock_takes_its_payer_with_it_but_never_the_choice(plain, db):
    org, client = plain
    item = lot(db, org.id, "Kawakawa", 5, "kg")
    db.commit()
    (receipt,) = lot_cost(client, item.id)["paid_for"]
    card = _choices(client)["Credit card"]["id"]
    url = f"{API}/lots/{item.id}/receipts/{receipt['receipt_id']}/paid-for"
    assert client.put(url, json={"choice_id": card}).status_code == 200
    db.expire_all()
    from app.features.costing.models import CostFlow

    db.query(CostFlow).filter(CostFlow.inventory_item_id == item.id).delete(synchronize_session=False)
    db.commit()
    assert db.query(StockReceiptPayer).filter(StockReceiptPayer.org_id == org.id).count() == 0
    assert db.query(PaidForChoice).filter(PaidForChoice.org_id == org.id).count() == 1


def test_the_migration_only_adds_and_its_downgrade_refuses_to_lose_rows(plain, db, monkeypatch):
    _org, client = plain
    migration = importlib.import_module("app.core.db.migrations.versions.paid_for_by_001")
    tables = set(inspect(db.get_bind()).get_table_names())
    assert {"paid_for_choices", "stock_receipt_payers"} <= tables
    assert client.post(CHOICES, json={"name": "Sam’s card"}).status_code == 201

    dropped = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: db.connection())
    monkeypatch.setattr(migration.op, "drop_table", dropped.append)
    monkeypatch.setattr(migration.op, "drop_index", lambda *_a, **_k: None)
    with pytest.raises(RuntimeError, match="contains rows"):
        migration.downgrade()
    assert dropped == []
