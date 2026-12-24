"""Which finished goods can't go into a batch, because a contract order says its customer owns them.

They can go into that same customer's batches only, as with the customer's raw materials
(``materials.validate_material_owner``). The step completion check and the input picker both ask here,
so the page never offers a lot the server will refuse.
"""

from datetime import UTC, datetime
from uuid import UUID

from app.core.db.models.execution import Execution
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import order_goods_predicate
from app.features.contract_manufacturing.models.orders import (
    ContractCustomer,
    ContractOrder,
    ContractOrderExecution,
)

# A batch created before this was already under way when the rule arrived, so it carries on as it was.
APPLIES_FROM = datetime(2026, 12, 24, tzinfo=UTC)

_OF_ORDER = (ContractOrderExecution.org_id == ContractOrder.org_id) & (
    ContractOrderExecution.order_id == ContractOrder.id
)


def refused_goods(db, org_id: UUID, item_ids, execution_id: UUID | None) -> dict[UUID, str]:
    """{lot id: why it can't go into this batch}. No batch, or one not found, is the producer's own."""
    item_ids = list(item_ids)
    owned = (
        [
            row.id
            for row in db.query(InventoryItem.id).filter(
                InventoryItem.org_id == org_id, InventoryItem.id.in_(item_ids), order_goods_predicate()
            )
        ]
        if item_ids
        else []
    )
    if not owned:
        return {}
    begun = customer_id = None
    if execution_id is not None:
        begun = db.query(Execution.created_at).filter(Execution.org_id == org_id, Execution.id == execution_id).scalar()
        customer_id = (
            db.query(ContractOrder.customer_id)
            .join(ContractOrderExecution, _OF_ORDER)
            .filter(ContractOrder.org_id == org_id, ContractOrderExecution.execution_id == execution_id)
            .scalar()
        )
    if begun is not None and begun < APPLIES_FROM:
        return {}
    owners = (
        db.query(InventoryItem.id, InventoryItem.name, ContractCustomer.id, ContractCustomer.name)
        .join(
            ContractOrderExecution,
            (ContractOrderExecution.org_id == InventoryItem.org_id)
            & (ContractOrderExecution.execution_id == InventoryItem.source_execution_id),
        )
        .join(ContractOrder, _OF_ORDER)
        .join(
            ContractCustomer,
            (ContractCustomer.org_id == ContractOrder.org_id) & (ContractCustomer.id == ContractOrder.customer_id),
        )
        .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(owned))
        .all()
    )
    return {
        item_id: f"{customer} owns {name}, so only a batch for their order can use it."
        for item_id, name, owner_id, customer in owners
        if owner_id != customer_id
    }
