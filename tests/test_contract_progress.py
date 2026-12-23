"""S2S 7.2b, d: a contract order's materials totals and milestones come from what was recorded, on the
staff page and, only when the producer chooses it, live in the customer's portal."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.site_transfer import SiteStockTransfer
from app.features.contract_manufacturing.models import (
    ContractDispatch,
    ContractDispatchLine,
    PortalInvite,
    PortalPrincipal,
    PortalPublication,
    PortalSession,
)
from app.features.contract_manufacturing.services import order_facts
from app.features.contract_manufacturing.services.orders import ContractOrderService
from app.features.site_transfers import routes as transfer_routes
from tests.factories import grant_multi_site
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_contract_material_ownership import (  # noqa: F401
    Decision,
    batch,
    complete,
    lot,
    owned,
    receipt,
)
from tests.test_contract_orders import _order, world  # noqa: F401
from tests.test_contract_portal import _accept, _portal_limiters


@pytest.fixture
def contract(owned, db):  # noqa: F811
    limiters = [(limiter, limiter.enabled) for limiter in _portal_limiters(owned["app"])]
    for limiter, _ in limiters:
        limiter.enabled = False
    yield owned
    for limiter, was_enabled in limiters:
        limiter.enabled = was_enabled
    db.rollback()
    ids = [org.id for org in owned["orgs"]]
    db.execute(delete(ContractDispatchLine).where(ContractDispatchLine.org_id.in_(ids)))
    db.execute(delete(ContractDispatch).where(ContractDispatch.org_id.in_(ids)))
    db.execute(delete(PortalSession).where(PortalSession.org_id.in_(ids)))
    db.execute(delete(PortalInvite).where(PortalInvite.org_id.in_(ids)))
    db.execute(delete(PortalPublication).where(PortalPublication.org_id.in_(ids)))
    db.execute(delete(PortalPrincipal).where(PortalPrincipal.org_id.in_(ids)))
    db.execute(delete(LotHold).where(LotHold.org_id.in_(ids)))
    db.commit()


def _facts(db, w, order_id):
    db.expire_all()
    org_id = w["orgs"][0].id
    order = ContractOrderService(db, org_id).order(order_id)
    return order_facts.facts_for(db, org_id, [order])[order.id]


def _order_of(db, w, execution):
    from app.features.contract_manufacturing.models import ContractOrderExecution

    link = db.query(ContractOrderExecution).filter_by(org_id=w["orgs"][0].id, execution_id=execution.id).one()
    return str(link.order_id)


def _made(db, w, execution):
    db.expire_all()
    return db.query(InventoryItem).filter_by(org_id=w["orgs"][0].id, source_execution_id=execution.id).one()


def _dispatch(w, order_id, item, quantity):
    response = w["clients"][0].post(
        f"/api/core/contract-orders/{order_id}/dispatches",
        json={
            "moved_at": "2026-10-12T10:00",
            "carrier": "Mainfreight",
            "lines": [{"inventory_item_id": str(item.id), "quantity": quantity}],
        },
    )
    assert response.status_code == 201, response.get_json()


def _publish(w, order_id, **data):
    return w["clients"][0].post(f"/api/core/contract-orders/{order_id}/portal-publications", json=data)


def test_every_milestone_follows_the_records(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    seen = [_facts(db, w, order_id).statuses]
    assert seen[0] == {
        "materials_received": "pending",
        "scheduled": "completed",  # it has a batch
        "in_production": "in_progress",  # and the batch is started
        "packed": "pending",
        "quality_cleared": "pending",
        "ready": "pending",
        "dispatched": "pending",
    }
    material = lot(db, w, receipt(w))
    assert _facts(db, w, order_id).statuses["materials_received"] == "completed"

    response = complete(w["clients"][0], execution, step, material)
    assert response.status_code == 200, response.get_json()
    made = _made(db, w, execution)
    now = _facts(db, w, order_id)
    assert [now.statuses[k] for k in ("in_production", "packed", "quality_cleared", "ready", "dispatched")] == [
        "completed",
        "completed",
        "completed",
        "completed",
        "pending",
    ]
    line_id = next(iter(now.lines))
    assert order_facts.quantities_dto(now, line_id) == {"finished": "2", "dispatched": "0", "unit": "kg"}

    hold = w["clients"][0].post(f"/api/core/inventory/{made.id}/holds", json={"reason": "Haze"})
    assert hold.status_code in (200, 201), hold.get_json()
    held = _facts(db, w, order_id).statuses
    assert held["quality_cleared"] == "in_progress"
    assert held["ready"] == "pending"
    db.query(LotHold).filter_by(org_id=w["orgs"][0].id).update(
        {"released_at": datetime.now(UTC), "release_note": "Clear after filtering"}
    )
    db.commit()

    _dispatch(w, order_id, made, "0.5")
    partly = _facts(db, w, order_id)
    assert partly.statuses["dispatched"] == "in_progress"
    assert order_facts.quantities_dto(partly, line_id) == {"finished": "2", "dispatched": "0.5", "unit": "kg"}
    _dispatch(w, order_id, _made(db, w, execution), "1.5")
    gone = _facts(db, w, order_id)
    assert set(gone.statuses.values()) == {"completed"}
    assert order_facts.quantities_dto(gone, line_id)["finished"] == "2"


def test_a_resting_lot_is_packed_but_not_ready(contract, db, monkeypatch):
    execution, step = batch(db, contract)
    complete(contract["clients"][0], execution, step, lot(db, contract, receipt(contract)))
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(
        order_facts.stock_availability, "ready_dates", lambda db, org, items: {i.id: (tomorrow, True) for i in items}
    )
    statuses = _facts(db, contract, _order_of(db, contract, execution)).statuses
    assert statuses["quality_cleared"] == "completed"
    assert statuses["ready"] == "pending"


def _producer_supplies(w):
    return _order(
        w["clients"][0],
        w["customers"][0]["id"],
        lines=[{"product_name": "Gin", "quantity": "600", "unit": "bottles", "materials_source": "producer"}],
    )


def test_an_order_the_producer_supplies_has_no_materials_milestone(contract, db):
    receipt(contract)  # the customer has materials here, for some other order
    order = _producer_supplies(contract)
    facts = _facts(db, contract, order["id"])
    assert facts.uses_customer_materials is False
    assert "materials_received" not in facts.statuses
    assert facts.materials == []


def test_materials_add_up_and_belong_to_one_customer(contract, db):
    w = contract
    first, first_step = batch(db, w)
    other, other_step = batch(db, w)
    mine = receipt(w, quantity="10")
    receipt(w, 1, name="Another brand's juniper")
    item = lot(db, w, mine)
    assert complete(w["clients"][0], first, first_step, item).status_code == 200
    assert complete(w["clients"][0], other, other_step, lot(db, w, mine)).status_code == 200
    wasted = w["clients"][0].post(
        "/api/core/inventory/wastage",
        json={"entries": [{"inventory_item_id": str(item.id), "quantity_wasted": "1", "reason": "Spilled"}]},
    )
    assert wasted.status_code in (200, 201), wasted.get_json()

    (row,) = order_facts.materials_dto(_facts(db, w, _order_of(db, w, first)))
    assert row == {
        "name": "Botanicals",
        "batch": "BATCH",
        "unit": "kg",
        "received": "10",
        "used": "2",
        "used_elsewhere": "2",
        "lost": "1",
        "left": "5",
    }


def _send_to_another_site(db, w, monkeypatch, item, quantity):
    client = w["clients"][0]
    grant_multi_site(db, item.org_id)
    assert client.put("/api/core/sites/settings", json={"enabled": True}).status_code == 200
    remote = client.post("/api/core/sites", json={"name": "Remote", "kind": "warehouse"}).get_json()
    monkeypatch.setattr(transfer_routes, "_policy", lambda *_: Decision())
    monkeypatch.setattr(transfer_routes, "_requirements", lambda: {"fields": [], "authority_permission": None})
    sent = client.post(
        "/api/core/site-transfers",
        json={
            "source_item_id": str(item.id),
            "destination_site_id": remote["id"],
            "quantity": quantity,
            "carrier": "Van",
            "consignment_reference": "Docket",
            "occurred_on": str(date.today()),
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert sent.status_code == 201, sent.get_json()
    return sent.get_json()["transfer"]["id"]


def _arrive(w, transfer_id, quantity):
    arrived = w["clients"][0].post(
        f"/api/core/site-transfers/{transfer_id}/receipts",
        json={"quantity": quantity},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert arrived.status_code == 201, arrived.get_json()


def test_finished_stock_on_the_way_between_sites_is_neither_lost_nor_dispatched(contract, db, monkeypatch):
    w = contract
    execution, step = batch(db, w)
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    order_id, item = _order_of(db, w, execution), _made(db, w, execution)
    org_id, lot_id = item.org_id, item.id
    transfer = _send_to_another_site(db, w, monkeypatch, item, "1.5")
    _dispatch(w, order_id, db.get(InventoryItem, lot_id), "0.5")

    def now():
        facts = _facts(db, w, order_id)
        (line_id,) = facts.lines
        return facts.statuses["dispatched"], order_facts.quantities_dto(facts, line_id)["finished"]

    assert db.query(InventoryItem.quantity).filter_by(org_id=org_id, id=lot_id).scalar() == 0
    assert now() == ("in_progress", "2")
    _arrive(w, transfer, "0.5")  # counted once: some at the other site, the rest still on the way
    assert now() == ("in_progress", "2")
    db.query(SiteStockTransfer).filter_by(org_id=org_id).update({"loss_quantity": 1})
    db.commit()
    assert now() == ("in_progress", "1")
    there = db.query(InventoryItem).filter_by(org_id=org_id, source_execution_id=execution.id)
    _dispatch(w, order_id, there.filter(InventoryItem.quantity > 0).one(), "0.5")
    assert now() == ("completed", "1")


def test_a_lot_still_resting_on_the_way_between_sites_is_not_ready(contract, db, monkeypatch):
    w = contract
    execution, step = batch(db, w)
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    _send_to_another_site(db, w, monkeypatch, _made(db, w, execution), "2")
    order_id = _order_of(db, w, execution)
    assert _facts(db, w, order_id).statuses["ready"] == "completed"
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(
        order_facts.stock_availability, "ready_dates", lambda db, org, items: {i.id: (tomorrow, True) for i in items}
    )
    assert _facts(db, w, order_id).statuses["ready"] == "pending"


def test_materials_on_the_way_between_sites_are_still_theirs(contract, db, monkeypatch):
    w = contract
    execution, _ = batch(db, w)
    item = lot(db, w, receipt(w))
    transfer = _send_to_another_site(db, w, monkeypatch, item, "6")

    def totals():
        (row,) = order_facts.materials_dto(_facts(db, w, _order_of(db, w, execution)))
        return row["left"], row["lost"], row["used_elsewhere"]

    assert totals() == ("10", "0", "0")
    _arrive(w, transfer, "2")
    assert totals() == ("10", "0", "0")


def test_a_use_in_another_unit_is_converted_and_an_unknown_one_is_not_guessed(contract, db):
    w = contract
    execution, step = batch(db, w)
    item = lot(db, w, receipt(w))
    assert complete(w["clients"][0], execution, step, item).status_code == 200
    order_id = _order_of(db, w, execution)

    def recorded(quantity, unit):
        db.query(ExecutionStep).filter_by(org_id=w["orgs"][0].id, id=step.id).update(
            {"actual_inputs": [{"inventory_item_id": str(item.id), "quantity": quantity, "unit": unit}]}
        )
        db.commit()
        return _facts(db, w, order_id).materials[0]["used"]

    assert recorded(500, "g") == Decimal("0.5")
    assert recorded(3, "bottles") is None


def test_the_staff_page_shows_progress_and_materials(contract, db):
    w = contract
    execution, step = batch(db, w)
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    page = w["clients"][0].get(f"/core/contracts/{_order_of(db, w, execution)}").get_data(as_text=True)
    assert 'data-milestone="packed" data-status="completed"' in page
    assert "2 of 2 kg finished · 0 dispatched" in page
    assert page.count("<tr data-material>") == 1


# ── The customer's portal ──────────────────────────────────────────────────────


def test_nothing_is_shared_until_the_producer_chooses_it(contract, db):
    w = contract
    execution, _ = batch(db, w)
    receipt(w)
    order_id = _order_of(db, w, execution)
    assert _publish(w, order_id).status_code == 201
    shared = _accept(w).get(f"/portal/api/orders/{order_id}").get_json()["order"]
    assert shared["progress"]["live_milestones"] == []
    assert shared["materials"] == {"available": False, "reason": "Not shared yet", "items": []}


def test_chosen_milestones_and_materials_move_without_publishing_again(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    published = _publish(
        w,
        order_id,
        live_milestones=[{"key": "packed", "label": "Bottled"}, {"key": "materials_received", "label": "Got it all"}],
        share_materials=True,
    )
    assert published.status_code == 201, published.get_json()
    customer = _accept(w)

    def shared():
        return customer.get(f"/portal/api/orders/{order_id}").get_json()["order"]

    before = shared()
    assert [(m["label"], m["status"]) for m in before["progress"]["live_milestones"]] == [
        ("Got it all", "pending"),  # the order they happen in, not the order they were sent in
        ("Bottled", "pending"),
    ]
    assert before["progress"]["stage_label"] == "Not started yet"
    assert before["materials"] == {"available": True, "reason": "No materials received yet", "items": []}

    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    after = shared()
    assert [m["status"] for m in after["progress"]["live_milestones"]] == ["completed", "completed"]
    assert after["progress"]["stage_label"] == "Bottled"
    (item,) = after["materials"]["items"]
    assert (item["received"], item["used"], item["left"]) == ("10", "2", "8")
    assert after["revision"] == before["revision"]
    # Only what was chosen, and nothing about how it was worked out.
    assert set(item) == {"name", "batch", "unit", "received", "used", "used_elsewhere", "lost", "left"}
    (listed,) = customer.get("/portal/api/orders").get_json()["orders"]
    assert listed["progress"]["stage_label"] == "Bottled"
    page = customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert "Bottled" in page and "Used on this order" in page

    assert w["clients"][0].delete(f"/api/core/contract-orders/{order_id}/portal-publications").status_code == 204
    assert customer.get(f"/portal/api/orders/{order_id}").status_code == 404


def test_part_way_is_never_called_done(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    _dispatch(w, order_id, _made(db, w, execution), "0.5")
    chosen = [{"key": "dispatched", "label": "Sent to you"}]
    assert _publish(w, order_id, live_milestones=chosen).status_code == 201
    shared = _accept(w).get(f"/portal/api/orders/{order_id}").get_json()["order"]
    assert shared["progress"]["stage_label"] == "Sent to you (under way)"


def _shared_steps(*steps):
    return [{"execution_step_id": str(step.id), "label": "Make it"} for step in steps]


def _seen(customer, order_id):
    """The headline on the order, the one in the list, and what sits beside it."""
    order = customer.get(f"/portal/api/orders/{order_id}").get_json()["order"]
    (listed,) = customer.get("/portal/api/orders").get_json()["orders"]
    assert order["progress"]["stage_label"] in customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert order["progress"]["stage_label"] in customer.get("/portal").get_data(as_text=True)
    beside = (order["progress"]["step_label"], order["progress"]["percent"])
    return order["progress"]["stage_label"], listed["progress"]["stage_label"], beside


def test_the_live_headline_beats_the_one_frozen_at_publishing(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    chosen = [{"key": "in_production", "label": "Making it"}, {"key": "dispatched", "label": "Sent"}]
    published = _publish(w, order_id, shared_steps=_shared_steps(step), live_milestones=chosen)
    assert published.status_code == 201, published.get_json()
    customer = _accept(w)
    assert _seen(customer, order_id) == ("Making it (under way)", "Making it (under way)", (None, None))

    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    assert _seen(customer, order_id) == ("Making it", "Making it", (None, None))
    _dispatch(w, order_id, _made(db, w, execution), "2")
    assert _seen(customer, order_id) == ("Sent", "Sent", (None, None))


def test_needs_attention_stays_only_while_it_is_true(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)

    def now(status):
        db.query(ExecutionStep).filter_by(org_id=w["orgs"][0].id, id=step.id).update({"status": status})
        db.commit()

    now(ExecutionStepStatus.FAILED)
    chosen = [{"key": "in_production", "label": "Making it"}]
    assert _publish(w, order_id, shared_steps=_shared_steps(step), live_milestones=chosen).status_code == 201
    customer = _accept(w)
    assert _seen(customer, order_id)[:2] == ("Production needs attention", "Production needs attention")
    now(ExecutionStepStatus.IN_PROGRESS)
    assert _seen(customer, order_id)[:2] == ("Making it (under way)", "Making it (under way)")


def test_another_customer_never_sees_these_materials(contract, db):
    w = contract
    receipt(w)  # customer 0's
    order = _order(
        w["clients"][0],
        w["customers"][1]["id"],
        lines=[{"product_name": "Finished", "quantity": "2", "unit": "kg", "materials_source": "customer"}],
    )
    assert _publish(w, order["id"], share_materials=True).status_code == 201
    shared = _accept(w, 1).get(f"/portal/api/orders/{order['id']}").get_json()["order"]
    assert shared["materials"]["items"] == []


@pytest.mark.parametrize(
    "chosen",
    [
        "packed",
        [{"key": "packed"}],
        [{"key": "profit", "label": "Profit"}],
        [{"key": ["packed"], "label": "Packed"}],
        [{"key": "packed", "label": " "}],
        [{"key": "packed", "label": "A"}, {"key": "packed", "label": "B"}],
        [{"key": "materials_received", "label": "Materials"}],  # the producer supplies this order
    ],
)
def test_a_choice_that_makes_no_sense_is_refused(contract, chosen):
    order = _producer_supplies(contract)
    assert _publish(contract, order["id"], live_milestones=chosen).status_code == 400
    assert _publish(contract, order["id"], share_materials="yes").status_code == 400


# ── Dates, quantities and deliveries that keep themselves up to date ───────────


def _order_seen(customer, order_id):
    return customer.get(f"/portal/api/orders/{order_id}").get_json()["order"]


def _planner_says(monkeypatch, planned, forecast=None):
    from app.features.planning import promise

    monkeypatch.setattr(
        promise,
        "dates_for_orders",
        lambda db, org_id, orders: {
            str(order.id): {
                "planned_ready_date": planned,
                "forecast_ready_date": forecast,
                "ready_reason": "Still 40 kg juniper short",
            }
            for order in orders
        },
    )


def test_live_facts_are_off_unless_chosen(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    _dispatch(w, order_id, _made(db, w, execution), "0.5")
    assert _publish(w, order_id).status_code == 201
    customer = _accept(w)
    order = _order_seen(customer, order_id)
    (line,) = order["quantities"]["lines"]
    assert (line["finished"], line["dispatched"], line["still_to_come"]) == (None, None, None)
    assert order["quantities"]["reason"] == "Production and dispatch quantities have not been shared"
    assert (order["delivery"]["available"], order["delivery"]["items"]) == (False, [])
    assert "Mainfreight" not in customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert [event["kind"] for event in order["timeline"]["events"]] == ["shared_update"]


def test_quantities_and_deliveries_follow_the_records(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    assert _publish(w, order_id, share_quantities=True, share_delivery=True).status_code == 201
    customer = _accept(w)
    before = _order_seen(customer, order_id)
    (line,) = before["quantities"]["lines"]
    ordered = Decimal(line["ordered"])
    assert (line["finished"], line["dispatched"], line["still_to_come"]) == ("0", "0", line["ordered"])
    assert (before["delivery"]["items"], before["delivery"]["reason"]) == ([], "Nothing has left yet")

    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    _dispatch(w, order_id, _made(db, w, execution), "0.5")
    after = _order_seen(customer, order_id)
    assert after["revision"] == before["revision"]
    (line,) = after["quantities"]["lines"]
    assert (line["finished"], line["dispatched"]) == ("2", "0.5")
    assert Decimal(line["still_to_come"]) == max(ordered - 2, 0)
    (delivery,) = after["delivery"]["items"]
    assert (delivery["left_on"], delivery["carrier"], delivery["treatment"]) == (
        "2026-10-12",
        "Mainfreight",
        "removal",
    )
    assert delivery["lines"] == [{"product_name": line["product_name"], "quantity": "0.5", "unit": "kg"}]
    assert after["delivery"]["reason"].endswith("Duty and payment aren't confirmed here.")
    assert "dispatched" in [event["kind"] for event in after["timeline"]["events"]]
    # Nothing internal: no line, lot or staff id, and no address.
    assert "line_id" not in line and "live" not in after["quantities"]
    assert not {"destination_name", "recorded_by_user_id", "order_id"} & set(delivery)
    page = customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert "Left 2026-10-12 with Mainfreight" in page and "Still to make" in page

    from app.features.contract_manufacturing.models import ContractOrder

    db.query(ContractOrder).filter_by(org_id=w["orgs"][0].id, id=UUID(order_id)).update({"status": "completed"})
    db.commit()
    (line,) = _order_seen(customer, order_id)["quantities"]["lines"]
    assert (line["finished"], line["still_to_come"]) == ("2", None)  # finished with: nothing more is coming


def test_an_amount_that_cannot_be_worked_out_is_not_known(contract, db):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    db.query(InventoryItem).filter_by(org_id=w["orgs"][0].id, source_execution_id=execution.id).update(
        {"unit": "bottles"}
    )
    db.commit()
    assert _publish(w, order_id, share_quantities=True).status_code == 201
    customer = _accept(w)
    (line,) = _order_seen(customer, order_id)["quantities"]["lines"]
    assert (line["finished"], line["still_to_come"]) == (None, None)
    assert "Made <strong>Not known" in customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)


def test_a_live_ready_date_moves_and_says_what_it_was(contract, db, monkeypatch):
    w = contract
    execution, step = batch(db, w)
    order_id = _order_of(db, w, execution)
    _planner_says(monkeypatch, "2027-02-01", "2027-02-01")
    assert _publish(w, order_id, live_ready_dates=True).status_code == 201
    customer = _accept(w)
    said = lambda: _order_seen(customer, order_id)["timing"]["reason"]  # noqa: E731
    assert said().startswith("Expected ready 2027-02-01") and "It was" not in said()
    _planner_says(monkeypatch, "2027-02-08")
    assert said().startswith("Planned for 2027-02-08, not yet confirmed")
    assert said().endswith("It was 2027-02-01 when this update was shared")
    assert "juniper" not in said()  # the planner's own reason stays inside
    _planner_says(monkeypatch, None)
    assert said() == "No ready date at the moment. It was 2027-02-01 when this update was shared"
    complete(w["clients"][0], execution, step, lot(db, w, receipt(w)))
    assert said() == "Everything is made"


def test_a_copied_ready_date_stays_as_it_was_shared(contract, db, monkeypatch):
    w = contract
    execution, _ = batch(db, w)
    order_id = _order_of(db, w, execution)
    _planner_says(monkeypatch, "2027-02-01", "2027-02-01")
    assert _publish(w, order_id).status_code == 201
    _planner_says(monkeypatch, "2027-02-08")
    assert _order_seen(_accept(w), order_id)["timing"]["forecast_ready_date"] == "2027-02-01"


@pytest.mark.parametrize(
    "chosen",
    [
        {"live_ready_dates": "yes"},
        {"share_quantities": 1},
        {"share_delivery": None},
        {"live_ready_dates": True, "share_ready_dates": False},
    ],
)
def test_a_live_fact_must_be_a_plain_yes_or_no(contract, chosen):
    order = _producer_supplies(contract)
    assert _publish(contract, order["id"], **chosen).status_code == 400
