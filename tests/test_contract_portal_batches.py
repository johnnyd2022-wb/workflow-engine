"""S2S 7.2e: quality, lab results, yield and the batch trace in the customer's portal. Each is off until the
producer chooses it, and none of them says anything about anybody else."""

import io
import json
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.site_transfer import SiteStockTransfer
from app.core.db.models.step import Step
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.contract_manufacturing.models import (
    ContractDispatch,
    ContractOrder,
    PortalDocument,
    PortalPublication,
)
from app.features.contract_manufacturing.services import order_batches, order_facts
from app.features.contract_manufacturing.services.orders import ContractOrderService
from app.features.planning.batch_models import PlanningBatch, PlanningWorkflowSetting
from app.features.planning.models import PlanningDemand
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
from tests.test_contract_orders import world  # noqa: F401
from tests.test_contract_portal import _accept
from tests.test_contract_progress import _dispatch, _made, _order_of, _publish, contract  # noqa: F401

ALL = {"share_quality": True, "share_yield": True, "share_trace": True}


@pytest.fixture
def made(contract, db):  # noqa: F811
    """One finished batch of 2 kg, made from 2 kg of the customer's botanicals."""
    org_id = contract["orgs"][0].id
    execution, step = batch(db, contract)
    output_id = str(uuid4())
    db.query(Step).filter_by(org_id=org_id, id=step.step_id).update(
        {"outputs": [{"id": output_id, "name": "Finished", "quantity": 2, "unit": "kg"}]}
    )
    db.commit()
    item = lot(db, contract, receipt(contract, supplier="Secret Grower"))
    outputs = [{"output_id": output_id, "name": "Finished", "quantity": 2, "unit": "kg"}]
    response = complete(contract["clients"][0], execution, step, item, outputs)
    assert response.status_code == 200, response.get_json()
    yield execution, step, _order_of(db, contract, execution)
    db.rollback()
    db.execute(delete(PlanningBatch).where(PlanningBatch.org_id == org_id))
    db.execute(delete(PlanningDemand).where(PlanningDemand.org_id == org_id))
    db.execute(delete(PlanningWorkflowSetting).where(PlanningWorkflowSetting.org_id == org_id))
    db.execute(delete(PortalPublication).where(PortalPublication.org_id == org_id))
    db.execute(delete(PortalDocument).where(PortalDocument.org_id == org_id))
    db.commit()


def _shared(client, order_id):
    return client.get(f"/portal/api/orders/{order_id}").get_json()["order"]


def _facts(db, w, order_id):
    db.expire_all()
    org_id = w["orgs"][0].id
    (found,) = order_batches.batches_for(db, org_id, [ContractOrderService(db, org_id).order(order_id)]).values()
    return found


def _upload(w, order_id, title="Certificate"):
    response = w["clients"][0].post(
        f"/api/core/contract-orders/{order_id}/portal-documents",
        data={"title": title, "document": (io.BytesIO(b"%PDF-1.4\nresult"), "result.pdf", "application/pdf")},
    )
    assert response.status_code == 201, response.get_json()
    return response.get_json()["document"]["id"]


def test_nothing_about_the_batches_is_shared_by_default(contract, db, made):  # noqa: F811
    order_id = made[2]
    document = _upload(contract, order_id)
    assert _publish(contract, order_id, document_ids=[document]).status_code == 201
    shared = _shared(_accept(contract), order_id)
    assert shared["batches"]["trace"] == []
    assert (shared["quality"]["items"], shared["quality"]["qc_passed"]) == ([], None)
    assert shared["yield"] == {"available": False, "reason": "Not shared yet", "items": []}
    assert shared["documents"]["items"][0]["lab_batch"] is None
    page = contract["clients"][0].get(f"/core/contracts/{order_id}/portal-sharing").get_data(as_text=True)
    for name in ALL:
        assert f'name="{name}" value="1" >' in page


def test_yield_trace_and_quality_follow_the_records(contract, db, made):  # noqa: F811
    w, (execution, _step, order_id) = contract, made
    assert _publish(w, order_id, **ALL).status_code == 201
    customer = _accept(w)
    first = _shared(customer, order_id)
    (row,) = first["yield"]["items"]
    name = row["batch_name"]
    assert row == {
        "batch_name": name,
        "product_name": "Finished",
        "unit": "kg",
        "planned": None,
        "made": "2",
        "lost": "0",
    }
    assert first["quality"]["items"] == [{"batch_name": name, "product_name": "Finished", "status": "cleared"}]
    assert first["quality"]["qc_passed"] is True

    item = _made(db, w, execution)
    _dispatch(w, order_id, item, "0.5")
    wasted = w["clients"][0].post(
        "/api/core/inventory/wastage",
        json={"entries": [{"inventory_item_id": str(item.id), "quantity_wasted": "0.25", "reason": "Dropped"}]},
    )
    assert wasted.status_code in (200, 201), wasted.get_json()
    now = _shared(customer, order_id)
    assert now["revision"] == first["revision"]
    (row,) = now["yield"]["items"]
    assert (row["made"], row["lost"]) == ("2", "0.25")
    (trace,) = now["batches"]["trace"]
    assert set(trace) == {
        "batch_name",
        "product_name",
        "unit",
        "started_on",
        "finished_on",
        "made",
        "use_by",
        "your_materials",
        "sent",
        "here",
    }
    assert (trace["made"], trace["here"]) == ("2", "1.25")
    assert trace["your_materials"] == [{"name": "Botanicals", "batch": "BATCH"}]
    assert trace["sent"] == [{"left_on": "2026-10-12", "quantity": "0.5"}]
    page = customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert "data-trace" in page and "data-yield" in page and "Cleared" in page


def test_a_hold_shows_but_never_its_reason(contract, db, made):  # noqa: F811
    w, (execution, _step, order_id) = contract, made
    _publish(w, order_id, share_quality=True)
    customer = _accept(w)
    hold = w["clients"][0].post(
        f"/api/core/inventory/{_made(db, w, execution).id}/holds", json={"reason": "Private lab worry"}
    )
    assert hold.status_code in (200, 201), hold.get_json()
    shared = _shared(customer, order_id)
    assert [item["status"] for item in shared["quality"]["items"]] == ["on_hold"]
    assert shared["quality"]["qc_passed"] is False
    assert "Private lab worry" not in json.dumps(shared)
    db.query(LotHold).filter_by(org_id=w["orgs"][0].id).update(
        {"released_at": datetime.now(UTC), "release_note": "Fine"}
    )
    db.commit()
    assert _shared(customer, order_id)["quality"]["qc_passed"] is True


def test_the_trace_never_names_a_supplier_another_customer_an_ingredient_or_an_amount_used(contract, db, made):  # noqa: F811
    w, (execution, step, order_id) = contract, made
    org_id = w["orgs"][0].id
    theirs = lot(db, w, receipt(w, 1, name="Brand B juniper", supplier_batch_number="B-SECRET"))
    own = InventoryRepository(db).create_inventory_item(
        org_id, name="House coriander", quantity="1", unit="kg", inventory_type="raw_material"
    )
    row = db.query(ExecutionStep).filter_by(org_id=org_id, id=step.id).one()
    row.actual_inputs = [
        *row.actual_inputs,
        {"inventory_item_id": str(theirs.id), "name": theirs.name, "quantity": 7.77, "unit": "kg"},
        {"inventory_item_id": str(own.id), "name": own.name, "quantity": 8.88, "unit": "kg"},
    ]
    db.commit()
    _publish(w, order_id, **ALL)
    customer = _accept(w)
    shared = _shared(customer, order_id)
    (trace,) = shared["batches"]["trace"]
    assert trace["your_materials"] == [{"name": "Botanicals", "batch": "BATCH"}]
    facts = json.dumps([trace, shared["yield"], shared["quality"]])
    page = customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    for private in ("Brand B", "B-SECRET", "Secret Grower", "House coriander", "7.77", "8.88"):
        assert private not in facts
        assert private not in page
    for internal in (execution.id, step.id, _made(db, w, execution).id, theirs.id, own.id):
        assert str(internal) not in facts


def test_only_the_order_that_shares_is_shown_and_only_its_own_batches(contract, db, made):  # noqa: F811
    w = contract
    other, other_step = batch(db, w)
    complete(w["clients"][0], other, other_step, lot(db, w, receipt(w)))
    quiet = _order_of(db, w, other)
    _publish(w, made[2], **ALL)
    _publish(w, quiet)
    customer = _accept(w)
    assert len(_shared(customer, made[2])["batches"]["trace"]) == 1
    assert _shared(customer, quiet)["batches"]["trace"] == []


def test_an_unfinished_batch_has_no_yield_and_is_not_cleared(contract, db):  # noqa: F811
    execution, _step = batch(db, contract)
    order_id = _order_of(db, contract, execution)
    (facts,) = _facts(db, contract, order_id)
    assert facts.quality == "being_made"
    assert order_batches.yield_dto([facts]) == []


def _write_off(w, item, quantity):
    response = w["clients"][0].post(
        "/api/core/inventory/wastage",
        json={"entries": [{"inventory_item_id": str(item.id), "quantity_wasted": quantity, "reason": "Failed"}]},
    )
    assert response.status_code in (200, 201), response.get_json()


def _hold(w, item):
    response = w["clients"][0].post(f"/api/core/inventory/{item.id}/holds", json={"reason": "Haze"})
    assert response.status_code in (200, 201), response.get_json()


def _release(db, w):
    db.query(LotHold).filter_by(org_id=w["orgs"][0].id).update({"released_at": datetime.now(UTC), "release_note": "Ok"})
    db.commit()


def _clearance(db, w, order_id):
    """What the customer's quality section and the order's own milestones each say."""
    (item,) = _shared(w["customer"], order_id)["quality"]["items"]
    db.expire_all()
    org_id = w["orgs"][0].id
    order = ContractOrderService(db, org_id).order(order_id)
    statuses = order_facts.facts_for(db, org_id, [order])[order.id].statuses
    passed = _shared(w["customer"], order_id)["quality"]["qc_passed"]
    return item["status"], passed, statuses["quality_cleared"], statuses["ready"]


CLEARED = ("cleared", True, "completed", "completed")
NONE_LEFT = ("none_left", False, "pending", "pending")


@pytest.fixture
def seen(contract, db, made):  # noqa: F811
    """The finished lot, with quality shared and the customer signed in."""
    execution, _step, order_id = made
    assert _publish(contract, order_id, share_quality=True).status_code == 201
    contract["customer"] = _accept(contract)
    assert _clearance(db, contract, order_id) == CLEARED
    return order_id, lambda: _made(db, contract, execution)


@pytest.mark.parametrize("held, released", [(False, False), (True, False), (True, True)])
def test_a_batch_that_was_all_written_off_is_never_called_cleared(contract, db, seen, held, released):  # noqa: F811
    order_id, item = seen
    if held:
        _hold(contract, item())
        assert _clearance(db, contract, order_id) == ("on_hold", False, "in_progress", "pending")
    if released:
        _release(db, contract)
    _write_off(contract, item(), "2")
    assert _clearance(db, contract, order_id) == NONE_LEFT
    page = contract["customer"].get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert "<strong>None left</strong>" in page and "<strong>Cleared</strong>" not in page


@pytest.mark.parametrize("written_off", [None, "0.5"])
def test_a_batch_that_reached_the_customer_stays_cleared(contract, db, seen, written_off):  # noqa: F811
    order_id, item = seen
    if written_off:
        _write_off(contract, item(), written_off)
    _dispatch(contract, order_id, item(), "1.5" if written_off else "2")
    assert item().quantity == 0
    assert _clearance(db, contract, order_id) == CLEARED


def test_a_hold_left_on_a_written_off_part_neither_blocks_nor_clears_the_rest(contract, db, seen):  # noqa: F811
    order_id, item = seen
    first = item()
    second = InventoryRepository(db).create_inventory_item(
        first.org_id, name=first.name, quantity="1", unit="kg", inventory_type=first.inventory_type
    )
    for key in ("source_execution_id", "source_execution_step_id", "source_output_id"):
        setattr(second, key, getattr(first, key))
    db.commit()
    first_id, second_id = first.id, second.id
    _hold(contract, first)
    assert _clearance(db, contract, order_id)[0] == "on_hold"
    _write_off(contract, db.get(InventoryItem, first_id), "2")
    assert db.query(LotHold).filter_by(org_id=first.org_id, released_at=None).count() == 1
    assert _clearance(db, contract, order_id) == CLEARED
    _write_off(contract, db.get(InventoryItem, second_id), "1")
    assert _clearance(db, contract, order_id) == NONE_LEFT


def test_stock_on_its_way_between_sites_is_neither_gone_nor_free_of_its_hold(contract, db, seen, monkeypatch):  # noqa: F811
    order_id, item = seen
    client, org_id, lot_id = contract["clients"][0], item().org_id, item().id
    grant_multi_site(db, org_id)
    assert client.put("/api/core/sites/settings", json={"enabled": True}).status_code == 200
    remote = client.post("/api/core/sites", json={"name": "Remote", "kind": "warehouse"}).get_json()
    monkeypatch.setattr(transfer_routes, "_policy", lambda *_: Decision())
    monkeypatch.setattr(transfer_routes, "_requirements", lambda: {"fields": [], "authority_permission": None})
    sent = client.post(
        "/api/core/site-transfers",
        json={
            "source_item_id": str(lot_id),
            "destination_site_id": remote["id"],
            "quantity": "2",
            "carrier": "Van",
            "consignment_reference": "Docket",
            "occurred_on": str(date.today()),
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert sent.status_code == 201, sent.get_json()
    assert db.query(InventoryItem.quantity).filter_by(org_id=org_id, id=lot_id).scalar() == 0
    assert _clearance(db, contract, order_id) == CLEARED
    assert _facts(db, contract, order_id)[0].here == 2
    db.add(LotHold(org_id=org_id, inventory_item_id=lot_id, reason="Haze"))
    db.commit()
    assert _clearance(db, contract, order_id) == ("on_hold", False, "in_progress", "pending")
    _release(db, contract)
    db.query(SiteStockTransfer).filter_by(org_id=org_id).update({"loss_quantity": 2})
    db.commit()
    assert _clearance(db, contract, order_id) == NONE_LEFT


def test_a_batch_still_running_has_no_yield_even_with_stock_made(contract, db, made):  # noqa: F811
    execution, _step, order_id = made
    assert len(order_batches.yield_dto(_facts(db, contract, order_id))) == 1
    db.query(Execution).filter_by(org_id=contract["orgs"][0].id, id=execution.id).update(
        {"status": ExecutionStatus.IN_PROGRESS}
    )
    db.commit()
    (facts,) = _facts(db, contract, order_id)
    assert facts.has_lots
    assert order_batches.yield_dto([facts]) == []


def test_another_orders_dispatch_is_not_shown_even_from_this_orders_batch(contract, db, made):  # noqa: F811
    w, (execution, _step, order_id) = contract, made
    other, _ = batch(db, w)
    _dispatch(w, order_id, _made(db, w, execution), "0.5")
    assert len(_facts(db, w, order_id)[0].sent) == 1
    db.query(ContractDispatch).filter_by(org_id=w["orgs"][0].id, order_id=order_id).update(
        {"order_id": _order_of(db, w, other)}
    )
    db.commit()
    (facts,) = _facts(db, w, order_id)
    assert facts.sent == []


def test_orders_of_two_customers_worked_out_together_never_mix(contract, db, made):  # noqa: F811
    w, (_execution, step, order_id) = contract, made
    org_id = w["orgs"][0].id
    running, _ = batch(db, w)
    other_id = _order_of(db, w, running)
    db.query(ContractOrder).filter_by(org_id=org_id, id=other_id).update({"customer_id": w["customers"][1]["id"]})
    theirs = lot(db, w, receipt(w, 1, name="Brand B juniper"))
    row = db.query(ExecutionStep).filter_by(org_id=org_id, id=step.id).one()
    row.actual_inputs = [
        *row.actual_inputs,
        {"inventory_item_id": str(theirs.id), "name": theirs.name, "quantity": 1, "unit": "kg"},
    ]
    db.commit()
    service = ContractOrderService(db, org_id)
    found = order_batches.batches_for(db, org_id, [service.order(order_id), service.order(other_id)])
    assert [len(batches) for batches in found.values()] == [1, 1]
    ((mine,), (others,)) = found.values()
    assert mine.materials == [("Botanicals", "BATCH")]
    assert others.materials == []


def test_a_failed_step_is_never_cleared_and_a_cancelled_batch_is_left_out(contract, db, made):  # noqa: F811
    execution, step, order_id = made
    org_id = contract["orgs"][0].id
    db.query(ExecutionStep).filter_by(org_id=org_id, id=step.id).update({"status": ExecutionStepStatus.FAILED})
    db.commit()
    assert _facts(db, contract, order_id)[0].quality == "being_made"
    db.query(Execution).filter_by(org_id=org_id, id=execution.id).update({"status": ExecutionStatus.CANCELLED})
    db.commit()
    assert _facts(db, contract, order_id) == []


@pytest.mark.parametrize(("unit", "made_text"), [("g", "0.002"), ("bottles", None)])
def test_an_amount_in_another_unit_is_converted_or_unknown_never_zero(contract, db, made, unit, made_text):  # noqa: F811
    _execution, step, order_id = made
    row = db.query(ExecutionStep).filter_by(org_id=contract["orgs"][0].id, id=step.id).one()
    row.actual_outputs = [{**output, "unit": unit} for output in row.actual_outputs]
    db.commit()
    (item,) = order_batches.yield_dto(_facts(db, contract, order_id))
    assert item["made"] == made_text


# ── Lab results ────────────────────────────────────────────────────────────────


def test_a_lab_result_names_its_batch_and_is_not_carried_over(contract, db, made):  # noqa: F811
    w, (execution, _step, order_id) = contract, made
    document = _upload(w, order_id, "Methanol test")
    chosen = {
        "document_ids": [document],
        "lab_results": [{"document_id": document, "batch_id": str(execution.id)}],
        "lab_results_final": True,
    }
    response = _publish(w, order_id, **chosen)
    assert response.status_code == 201, response.get_json()
    customer = _accept(w)
    shared = _shared(customer, order_id)
    assert shared["quality"]["available"] is True
    (item,) = shared["documents"]["items"]
    assert item["lab_batch"] == shared["batches"]["items"][0]["batch_name"]
    assert "lab_batch_id" not in item
    page = customer.get(f"/portal/orders/{order_id}").get_data(as_text=True)
    assert f"Lab result for {item['lab_batch']}" in page
    # The next update shows it only if it is chosen again.
    _publish(w, order_id, document_ids=[document])
    assert _shared(customer, order_id)["documents"]["items"][0]["lab_batch"] is None


def test_a_lab_result_needs_a_shared_file_a_batch_and_a_person_saying_it_passed(contract, db, made):  # noqa: F811
    w, (execution, _step, order_id) = contract, made
    elsewhere, _ = batch(db, w)
    document = _upload(w, order_id)
    good = {"document_id": document, "batch_id": str(execution.id)}
    for body, message in (
        ({"document_ids": [document], "lab_results": [good]}, "final and passed"),
        ({"document_ids": [document], "lab_results": [good], "lab_results_final": False}, "final and passed"),
        ({"document_ids": [], "lab_results": [good], "lab_results_final": True}, "Share the document"),
        (
            {"document_ids": [document], "lab_results": [{"document_id": document}], "lab_results_final": True},
            "batch_id must be a UUID",
        ),
        *(
            (
                {"document_ids": [document], "lab_results": [{**good, "batch_id": odd}], "lab_results_final": True},
                "batch_id must be a UUID",
            )
            for odd in ([str(execution.id)], {"id": str(execution.id)}, 7, None)
        ),
        (
            {
                "document_ids": [document],
                "lab_results": [{**good, "batch_id": str(elsewhere.id)}],
                "lab_results_final": True,
            },
            "which of this order's batches",
        ),
        ({"document_ids": [document], "lab_results": [good, good], "lab_results_final": True}, "one batch"),
        (
            {"document_ids": [document], "lab_results": [{**good, "document_id": str(uuid4())}]},
            "Share the document",
        ),
    ):
        response = _publish(w, order_id, **body)
        assert response.status_code == 400, body
        assert message in response.get_json()["error"]
    assert db.query(PortalPublication).filter_by(org_id=w["orgs"][0].id).count() == 0


def test_planned_comes_from_the_planner_batch_that_became_this_one(contract, db, made):  # noqa: F811
    execution, _step, order_id = made
    org_id = contract["orgs"][0].id
    demand = PlanningDemand(
        org_id=org_id, reference="Plan", source_output_id=uuid4(), quantity=5000, unit="g", due_date=date(2026, 12, 1)
    )
    setting = PlanningWorkflowSetting(
        org_id=org_id,
        process_id=execution.process_id,
        source_output_id=demand.source_output_id,
        batch_quantity=2500,
        unit="g",
        workflow_fingerprint="test",
        snapshot={},
    )
    db.add_all([demand, setting])
    db.flush()
    values = {
        "org_id": org_id,
        "demand_id": demand.id,
        "process_id": execution.process_id,
        "setting_id": setting.id,
        "source_output_id": demand.source_output_id,
        "generation": 1,
        "unit": "g",
        "priority": 0,
        "proposed_start_date": date(2026, 11, 1),
        "snapshot": {},
        "blockers": [],
    }
    db.add(PlanningBatch(**values, batch_number=1, quantity=2500, status="started", execution_id=execution.id))
    db.add(PlanningBatch(**values, batch_number=2, quantity=2500, status="planned"))
    db.commit()
    (item,) = order_batches.yield_dto(_facts(db, contract, order_id))
    assert (item["planned"], item["made"], item["unit"]) == ("2.5", "2", "kg")
