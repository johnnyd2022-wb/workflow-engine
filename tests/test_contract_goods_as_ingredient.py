"""CONTRACT-GOODS-AS-INGREDIENT: finished goods a contract order says belong to its customer go into
that customer's batches only. The producer's own goods, and batches begun before the rule, work as before."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.db.models.execution import Execution
from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.features.contract_manufacturing.models import ContractOrder, ContractOrderExecution
from app.features.contract_manufacturing.services.materials import MaterialScopeError
from app.features.contract_manufacturing.services.orders import ContractOrderService
from tests.factories import ProcessFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_contract_goods_owner import _finished
from tests.test_contract_material_ownership import complete, owned  # noqa: F401
from tests.test_contract_orders import _order, world  # noqa: F401

REFUSED = "Brand A owns Finished, so only a batch for their order can use it."


def _batch(db, w, customer=None):
    """A batch of another workflow, for customer number ``customer``'s order or the producer's own."""
    org_id = w["orgs"][0].id
    process = ProcessFactory(org_id=org_id)
    ProcessRepository(db).add_step(
        process.id,
        org_id,
        step_number=1,
        position=1000,
        name="Blend",
        inputs=[{"name": "Finished", "quantity": 2, "unit": "kg"}],
        outputs=[{"name": "Gift box", "quantity": 2, "unit": "kg"}],
    )
    execution = ExecutionRepository(db).create_execution(org_id, process.id)
    if customer is not None:
        line = {"product_name": "Gift box", "quantity": "2", "unit": "kg", "materials_source": "mixed"}
        order = _order(w["clients"][0], w["customers"][customer]["id"], lines=[line])
        ContractOrderService(db, org_id).link_batch(order["id"], order["lines"][0]["id"], execution.id)
    db.commit()
    return execution, execution.execution_steps[0]


def _use(w, batch, made):
    return complete(w["clients"][0], *batch, made, outputs=[{"name": "Gift box", "quantity": 2, "unit": "kg"}])


def _reason(w, made, for_batch="new"):
    """What the input picker is told about the lot."""
    rows = w["clients"][0].get(f"/api/core/inventory?for_batch={for_batch}").get_json()["inventory_items"]
    return next(row["input_block_reason"] for row in rows if row["id"] == str(made.id))


@pytest.mark.parametrize("customer", [None, 1])
def test_a_customers_goods_are_refused_in_anyone_elses_batch(owned, db, customer):  # noqa: F811
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    execution, step = _batch(db, owned, customer)
    assert _reason(owned, made, execution.id) == REFUSED
    response = _use(owned, (execution, step), made)
    assert response.status_code == 400
    assert response.get_json()["error"] == REFUSED
    db.expire_all()
    assert made.quantity == 2
    assert db.get(ExecutionStep, step.id).status == ExecutionStepStatus.READY
    assert db.query(InventoryItem).filter_by(org_id=made.org_id, source_execution_id=execution.id).count() == 0


def test_they_can_go_into_the_same_customers_next_order(owned, db):  # noqa: F811
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    batch = _batch(db, owned, 0)
    assert _reason(owned, made, batch[0].id) is None
    assert _use(owned, batch, made).status_code == 200
    db.expire_all()
    assert made.quantity == 0


@pytest.mark.parametrize("order", [{}, {"finished_goods_owner": "customer", "status": "cancelled"}])
@pytest.mark.parametrize("customer", [None, 1])
def test_the_producers_goods_go_into_any_batch(owned, db, order, customer):  # noqa: F811
    made, order_id = _finished(db, owned)
    if order:
        db.query(ContractOrder).filter_by(org_id=made.org_id, id=order_id).update(order)
        db.commit()
    batch = _batch(db, owned, customer)
    assert _reason(owned, made, batch[0].id) is None
    assert _use(owned, batch, made).status_code == 200


def test_a_batch_begun_before_the_rule_carries_on_as_it_was(owned, db):  # noqa: F811
    from app.features.contract_manufacturing.services.goods_as_input import APPLIES_FROM

    made, _ = _finished(db, owned, finished_goods_owner="customer")
    execution, step = _batch(db, owned)
    db.query(Execution).filter_by(org_id=made.org_id, id=execution.id).update(
        {"created_at": APPLIES_FROM - timedelta(seconds=1)}
    )
    db.commit()
    assert _reason(owned, made, execution.id) is None
    assert _use(owned, (execution, step), made).status_code == 200


def test_reconciling_an_output_against_them_is_refused_too(owned, db):  # noqa: F811
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    execution, step = _batch(db, owned)
    with pytest.raises(MaterialScopeError, match="Brand A owns Finished"):
        ExecutionRepository(db).complete_step(
            step.id,
            made.org_id,
            actual_inputs=[],
            actual_outputs=[{"name": "Gift box", "quantity": 2, "unit": "kg", "untracked_item_id": str(made.id)}],
        )
    db.rollback()


def test_one_refused_lot_stops_the_whole_step(owned, db):  # noqa: F811
    """Nothing is taken from the lot that was allowed."""
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    own, _ = _finished(db, owned)
    execution, step = _batch(db, owned)
    rows = [{"inventory_item_id": str(i.id), "name": "Finished", "quantity": 1, "unit": "kg"} for i in (own, made)]
    response = owned["clients"][0].post(
        f"/api/core/executions/{execution.id}/steps/{step.id}/complete",
        json={"actual_inputs": rows, "actual_outputs": [], "allow_consumption_override": True},
    )
    assert (response.status_code, response.get_json()["error"]) == (400, REFUSED)
    db.expire_all()
    assert (own.quantity, made.quantity) == (2, 2)


def test_the_picker_treats_a_batch_not_saved_yet_as_the_producers(owned, db):  # noqa: F811
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    assert _reason(owned, made) == REFUSED
    rows = owned["clients"][0].get("/api/core/inventory").get_json()["inventory_items"]
    assert not any("input_block_reason" in row for row in rows)  # only the picker asks, so only it pays


def test_the_picker_refuses_a_bad_batch_id_and_ignores_another_businesss(owned, db):  # noqa: F811
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    client = owned["clients"][0]
    assert client.get("/api/core/inventory?for_batch=nope").status_code == 400
    assert _reason(owned, made, uuid4()) == REFUSED
    others = ExecutionRepository(db).create_execution(
        owned["orgs"][1].id, ProcessFactory(org_id=owned["orgs"][1].id).id
    )
    assert _reason(owned, made, others.id) == REFUSED


def test_a_lot_is_the_customers_by_its_batch_not_its_name(owned, db):  # noqa: F811
    """The producer's own lot of the same name stays usable beside it."""
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    own, _ = _finished(db, owned)
    assert own.name == made.name
    assert db.query(ContractOrderExecution).filter_by(org_id=own.org_id).count() == 2
    assert (_reason(owned, own), _reason(owned, made)) == (None, REFUSED)
    assert _use(owned, _batch(db, owned), own).status_code == 200
