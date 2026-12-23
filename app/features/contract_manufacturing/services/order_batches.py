"""What each of a contract order's batches made, lost and sent: the customer's quality, yield and trace.

Read from the records like ``order_facts``; nothing here writes. It is worked out only for an order whose
producer shares one of the three. What leaves here is about the customer's own order: never another customer,
a supplier, the producer's own ingredients, how much of anything went in, or an internal id.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func

from app.core.db.models.execution import ExecutionStatus
from app.core.db.models.execution_step import ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.site_transfer import SiteStockTransfer
from app.core.services import lot_holds, stock_availability
from app.core.utils.inventory_quantity import parse_stored_quantity_to_decimal
from app.features.contract_manufacturing.models.dispatch import ContractDispatch, ContractDispatchLine
from app.features.contract_manufacturing.models.material_receipt import ContractMaterialReceipt
from app.features.contract_manufacturing.services.order_facts import (
    NZ,
    _converted,
    _inputs,
    _plus,
    _receipt_of,
    number,
    on_the_way,
)
from app.features.contract_manufacturing.services.orders import batch_view
from app.features.planning.batch_models import PlanningBatch
from app.features.traceability.dagtraversal import index_recorded_outputs, recorded_output_row

CLEARED, ON_HOLD, BEING_MADE, NONE_LEFT = "cleared", "on_hold", "being_made", "none_left"


@dataclass
class BatchFacts:
    """Amounts are in the order line's unit. None is unknown, never zero."""

    name: str
    product_name: str
    unit: str
    started: datetime | None
    finished: datetime | None
    done: bool
    planned: Decimal | None = None
    made: Decimal | None = None
    lost: Decimal | None = Decimal(0)
    here: Decimal | None = Decimal(0)
    failed: bool = False
    has_lots: bool = False
    held: bool = False
    some_here: bool = False  # in stock or between sites, in any unit
    use_by: set[date] = field(default_factory=set)
    sent: list[tuple[date, Decimal | None]] = field(default_factory=list)
    materials: list[tuple[str, str | None]] = field(default_factory=list)

    @property
    def quality(self) -> str:
        if self.held:
            return ON_HOLD
        if not self.done or not self.has_lots or self.failed:
            return BEING_MADE
        # Written off before any reached the customer: never cleared, whatever became of its hold.
        return CLEARED if self.some_here or self.sent else NONE_LEFT


def batches_for(db, org_id: UUID, orders) -> dict[UUID, list[BatchFacts]]:
    """{order id: its batches, oldest first}. ``orders`` have their lines, batches and executions loaded."""
    owners, found = {}, {}
    for order in orders:
        for line in order.lines:
            for link in line.batches:
                run = link.execution
                if run.status == ExecutionStatus.CANCELLED:
                    continue
                owners[run.id] = (order, line, run)
                found[run.id] = BatchFacts(
                    name=batch_view(run)["customer_name"],
                    product_name=line.product_name,
                    unit=line.unit,
                    started=run.started_at,
                    finished=run.completed_at,
                    done=run.status == ExecutionStatus.COMPLETED,
                    failed=any(step.status == ExecutionStepStatus.FAILED for step in run.execution_steps),
                )
    if found:
        _add_plan(db, org_id, owners, found)
        lots = _add_lots(db, org_id, owners, found)
        _add_losses(db, org_id, lots, found)
        _add_dispatches(db, org_id, owners, lots, found)
        _add_materials(db, org_id, owners, found)
    result = {order.id: [] for order in orders}
    for run_id in sorted(found, key=lambda key: (owners[key][2].created_at, str(key))):
        result[owners[run_id][0].id].append(found[run_id])
    return result


def _add_plan(db, org_id, owners, found) -> None:
    planned = (
        db.query(PlanningBatch.execution_id, PlanningBatch.source_output_id, PlanningBatch.quantity, PlanningBatch.unit)
        .filter(PlanningBatch.org_id == org_id, PlanningBatch.execution_id.in_(owners))
        .all()
    )
    for run_id, output_id, quantity, unit in planned:
        line, batch = owners[run_id][1], found[run_id]
        if line.source_output_id in (None, output_id):
            batch.planned = _converted(quantity, unit, batch.unit)


def _add_lots(db, org_id, owners, found) -> dict[UUID, InventoryItem]:
    lots = {
        item.id: item
        for item in db.query(InventoryItem).filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_execution_id.in_(owners),
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
        )
        if not (item.extra_data or {}).get("library_stock")
        # Anything else the batch made isn't this order's.
        and owners[item.source_execution_id][1].source_output_id in (None, item.source_output_id)
    }
    holds = lot_holds.open_holds(db, org_id, lots)
    moving = on_the_way(db, org_id, lots)
    recorded = {
        step.id: index_recorded_outputs(step.actual_outputs)
        for _order, _line, run in owners.values()
        for step in run.execution_steps
    }
    outputs = defaultdict(set)  # a lot split between sites is still one recorded output
    for item in lots.values():
        batch = found[item.source_execution_id]
        batch.has_lots = True
        quantity = parse_stored_quantity_to_decimal(item.quantity) + moving.get(item.id, 0)
        if quantity > 0:
            batch.some_here = True
            batch.here = _plus(batch.here, _converted(quantity, item.unit, batch.unit))
            batch.held = batch.held or item.id in holds or stock_availability.flagged(item)
        if item.expiry_date:
            batch.use_by.add(item.expiry_date)
        outputs[item.source_execution_id].add((item.source_execution_step_id, item.source_output_id))
    for run_id, made in outputs.items():
        total = Decimal(0)
        for step_id, output_id in made:
            row = recorded_output_row(output_id, recorded.get(step_id) or {})
            total = _plus(total, _converted(row.get("quantity"), row.get("unit"), found[run_id].unit) if row else None)
        found[run_id].made = total
    return lots


def _add_losses(db, org_id, lots, found) -> None:
    wasted = (
        db.query(InventoryWastage.inventory_item_id, InventoryWastage.quantity_wasted, InventoryWastage.unit)
        .filter(InventoryWastage.org_id == org_id, InventoryWastage.inventory_item_id.in_(lots))
        .all()
    )
    moved = (
        db.query(SiteStockTransfer.source_item_id, func.sum(SiteStockTransfer.loss_quantity))
        .filter(SiteStockTransfer.org_id == org_id, SiteStockTransfer.source_item_id.in_(lots))
        .group_by(SiteStockTransfer.source_item_id)
        .all()
    )
    short = [(item_id, quantity, lots[item_id].unit) for item_id, quantity in moved if quantity]
    for item_id, quantity, unit in [*wasted, *short]:
        batch = found[lots[item_id].source_execution_id]
        batch.lost = _plus(batch.lost, _converted(quantity, unit, batch.unit))


def _add_dispatches(db, org_id, owners, lots, found) -> None:
    left = (
        db.query(
            ContractDispatchLine.inventory_item_id,
            ContractDispatchLine.quantity,
            ContractDispatchLine.unit,
            ContractDispatch.order_id,
            ContractDispatch.moved_at,
        )
        .join(ContractDispatch, ContractDispatch.id == ContractDispatchLine.dispatch_id)
        .filter(
            ContractDispatch.org_id == org_id,
            ContractDispatchLine.org_id == org_id,
            ContractDispatchLine.inventory_item_id.in_(lots),
        )
        .order_by(ContractDispatch.moved_at, ContractDispatchLine.id)
        .all()
    )
    for item_id, quantity, unit, order_id, moved_at in left:
        run_id = lots[item_id].source_execution_id
        if owners[run_id][0].id == order_id:
            found[run_id].sent.append((moved_at.astimezone(NZ).date(), _converted(quantity, unit, found[run_id].unit)))


def _add_materials(db, org_id, owners, found) -> None:
    """Which of the customer's own deliveries went into each batch: the name and their batch, no amounts."""
    steps = [
        step
        for _order, _line, run in owners.values()
        for step in run.execution_steps
        if step.status == ExecutionStepStatus.COMPLETED
    ]
    used = {(run_id, item_id) for run_id, item_id, _quantity, _unit in _inputs(steps)}
    customers = {order.customer_id for order, _line, _run in owners.values()}
    items = {
        str(item.id): item
        for item in db.query(InventoryItem).filter(
            InventoryItem.org_id == org_id, InventoryItem.contract_customer_id.in_(customers)
        )
    }
    receipts = {
        str(receipt.id): receipt
        for receipt in db.query(ContractMaterialReceipt).filter(
            ContractMaterialReceipt.org_id == org_id, ContractMaterialReceipt.customer_id.in_(customers)
        )
    }
    seen = defaultdict(set)
    for run_id, item_id in used:
        receipt = receipts.get(_receipt_of(items[item_id])) if item_id in items else None
        if receipt is not None and receipt.customer_id == owners[run_id][0].customer_id:
            seen[run_id].add((receipt.stock_snapshot.get("name"), receipt.stock_snapshot.get("supplier_batch_number")))
    for run_id, materials in seen.items():
        found[run_id].materials = sorted(materials, key=lambda row: (row[0] or "", row[1] or ""))


# ── What the customer sees ─────────────────────────────────────────────────────


def _day(value: datetime | None) -> str | None:
    return value.astimezone(NZ).date().isoformat() if value else None


def quality_dto(batches: list[BatchFacts]) -> list[dict]:
    """Whether anything from a batch is on hold. Never why: the reason is the producer's own note."""
    return [{"batch_name": b.name, "product_name": b.product_name, "status": b.quality} for b in batches]


def yield_dto(batches: list[BatchFacts]) -> list[dict]:
    """Finished batches only: half a batch would look like a bad one."""
    return [
        {
            "batch_name": b.name,
            "product_name": b.product_name,
            "unit": b.unit,
            "planned": number(b.planned),
            "made": number(b.made),
            "lost": number(b.lost),
        }
        for b in batches
        if b.done and b.has_lots
    ]


def trace_dto(batches: list[BatchFacts]) -> list[dict]:
    return [
        {
            "batch_name": b.name,
            "product_name": b.product_name,
            "unit": b.unit,
            "started_on": _day(b.started),
            "finished_on": _day(b.finished) if b.done else None,
            "made": number(b.made),
            "use_by": [day.isoformat() for day in sorted(b.use_by)],
            "your_materials": [{"name": name, "batch": code} for name, code in b.materials],
            "sent": [{"left_on": day.isoformat(), "quantity": number(quantity)} for day, quantity in b.sent],
            "here": number(b.here),
        }
        for b in batches
        if b.has_lots or b.started
    ]
