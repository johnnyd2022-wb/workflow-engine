"""S2S 7.2b: when a contract order says its customer owns the finished goods, the producer's own sales
and planning never take them. Orders that don't say so keep working exactly as before."""

from datetime import date
from uuid import uuid4

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.site import Site
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.services import stock_availability
from app.features.contract_manufacturing.models import ContractOrder, ContractOrderExecution
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.planning import lot_links
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_contract_material_ownership import batch, complete, lot, owned, receipt  # noqa: F401
from tests.test_contract_orders import API, _order, world  # noqa: F401


def _finished(db, w, **order):
    """A batch made for a contract order whose fields are ``order``, and the lot it made."""
    execution, step = batch(db, w)
    org_id = w["orgs"][0].id
    link = db.query(ContractOrderExecution).filter_by(org_id=org_id, execution_id=execution.id).one()
    db.query(ContractOrder).filter_by(org_id=org_id, id=link.order_id).update(order)
    db.commit()
    assert complete(w["clients"][0], execution, step, lot(db, w, receipt(w))).status_code == 200
    db.expire_all()
    made = db.query(InventoryItem).filter_by(org_id=org_id, source_execution_id=execution.id).one()
    made.source_output_id = made.source_output_id or uuid4()
    db.commit()
    return made, link.order_id


def _offered(db, made):
    """Which of the producer's own readers offer this lot."""
    org_id, output = made.org_id, made.source_output_id
    found, _ = stock_availability.lots(
        db,
        org_id,
        stock_availability.SELLABLE,
        InventoryItem.source_output_id == output,
        unit="kg",
        as_of=date.today(),
    )
    choices = SalesTraceabilityService(db).lot_candidates(org_id, output)
    return {
        "sellable": bool(found),
        "choose a batch": str(made.id) in {row["inventory_item_id"] for row in choices},
        "planner": db.query(
            lot_links._lots(db, org_id, db.get(Site, made.site_id) if made.site_id else None)
            .filter(InventoryItem.id == made.id)
            .exists()
        ).scalar(),
    }


def test_a_customers_goods_are_never_sold_or_planned_as_the_producers(owned, db):  # noqa: F811
    made, _ = _finished(db, owned, finished_goods_owner="customer")
    assert not any(_offered(db, made).values())
    repo = InventoryRepository(db)
    with pytest.raises(ValueError):
        repo.consume_final_product_lot(made.org_id, made.id, "1")
    db.rollback()
    with pytest.raises(ValueError, match="available 0"):
        repo.consume_final_product_fifo(made.org_id, made.source_output_id, "1")
    db.rollback()
    db.expire_all()
    assert made.quantity == 2


@pytest.mark.parametrize("order", [{}, {"finished_goods_owner": "customer", "status": "cancelled"}])
def test_the_producers_goods_still_sell(owned, db, order):  # noqa: F811
    made, _ = _finished(db, owned)
    if order:
        link = db.query(ContractOrderExecution).filter_by(org_id=made.org_id, execution_id=made.source_execution_id)
        db.query(ContractOrder).filter_by(org_id=made.org_id, id=link.one().order_id).update(order)
        db.commit()
    assert all(_offered(db, made).values())
    InventoryRepository(db).consume_final_product_fifo(made.org_id, made.source_output_id, "0.5")
    db.expire_all()
    assert str(made.quantity.normalize()) == "1.5"


def test_the_customers_goods_can_still_be_dispatched_to_them(owned, db):  # noqa: F811
    made, order_id = _finished(db, owned, finished_goods_owner="customer")
    lots = owned["clients"][0].get(f"{API}/{order_id}/dispatches").get_json()["dispatchable"]
    assert [row["inventory_item_id"] for row in lots] == [str(made.id)]


def test_a_sale_made_before_the_goods_were_the_customers_can_be_undone(owned, db):  # noqa: F811
    made, order_id = _finished(db, owned)
    repo = InventoryRepository(db)
    repo.consume_final_product_fifo(made.org_id, made.source_output_id, "0.5")
    db.query(ContractOrder).filter_by(org_id=made.org_id, id=order_id).update({"finished_goods_owner": "customer"})
    db.commit()
    repo.reverse_final_product_fifo_consumption(made.org_id, made.id, "0.5")
    db.expire_all()
    assert made.quantity == 2


def test_the_choice_is_the_producers_by_default_and_fixed_once_a_batch_is_linked(owned, db):  # noqa: F811
    client, customer = owned["clients"][0], owned["customers"][0]["id"]
    order = _order(client, customer)
    assert order["finished_goods_owner"] == "producer"
    changed = client.patch(f"{API}/{order['id']}", json={"finished_goods_owner": "customer"})
    assert changed.get_json()["order"]["finished_goods_owner"] == "customer"
    for wrong in ("us", None, ["customer"]):
        assert client.patch(f"{API}/{order['id']}", json={"finished_goods_owner": wrong}).status_code == 400
    assert _order(client, customer, finished_goods_owner="customer")["finished_goods_owner"] == "customer"

    execution, _ = batch(db, owned)
    link = db.query(ContractOrderExecution).filter_by(org_id=owned["orgs"][0].id, execution_id=execution.id).one()
    refused = client.patch(f"{API}/{link.order_id}", json={"finished_goods_owner": "customer"})
    assert refused.status_code == 409
    page = client.get(f"/core/contracts/{link.order_id}").get_data(as_text=True)
    assert 'data-goods-owner="producer"' in page and 'name="finished_goods_owner"' not in page
