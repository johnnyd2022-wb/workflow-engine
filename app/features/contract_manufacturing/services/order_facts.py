"""Where a contract order has got to, worked out from what production, stock and dispatch recorded.

Nobody types these in: each milestone and each materials total is read from the order's own batches,
the lots they made, the dispatches, and the lots the customer supplied. Nothing here writes.

A lot is the order's only when a linked batch made it, and the customer's only when it was received
as theirs, both by id. A quantity in a unit that can't be converted to the order's is unknown, not
zero, and an unknown never completes a milestone.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func

from app.core.db.models.execution import ExecutionStatus
from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.site_transfer import SiteStockTransfer
from app.core.services import lot_holds, stock_availability
from app.core.utils.inventory_quantity import parse_stored_quantity_to_decimal
from app.core.utils.unit_conversion import convert_quantity_decimal
from app.features.contract_manufacturing.models.dispatch import ContractDispatch, ContractDispatchLine
from app.features.contract_manufacturing.models.material_receipt import ContractMaterialReceipt

PENDING, IN_PROGRESS, COMPLETED = "pending", "in_progress", "completed"

# In the order they happen. The label is the default; the producer can word it their own way.
MILESTONES = {
    "materials_received": ("Materials received", "Their materials are on hand or already used on this order."),
    "scheduled": ("Scheduled", "Every product is planned or has a batch."),
    "in_production": ("In production", "Starts with the first batch; done when every batch is finished."),
    "packed": ("Packed", "Starts with the first finished stock; done when every batch is finished."),
    "quality_cleared": (
        "Quality cleared",
        "Everything is packed, none of it is on quality hold, and it isn't all written off.",
    ),
    "ready": ("Ready", "Cleared, and past any resting time."),
    "dispatched": ("Dispatched", "Starts with the first dispatch; done when none is left here."),
}
SUPPLIED = ("customer", "mixed")
NZ = ZoneInfo("Pacific/Auckland")


@dataclass
class LineFacts:
    ordered: Decimal
    unit: str
    has_batch: bool = False
    batches_finished: bool = False
    planned: bool = False
    has_lots: bool = False
    any_good: bool = False  # some of it is still here or went to the customer
    on_hand: Decimal | None = Decimal(0)
    dispatched: Decimal | None = Decimal(0)

    @property
    def finished(self) -> Decimal | None:
        """Finished and not lost: what is here plus what has gone to the customer."""
        return None if self.on_hand is None or self.dispatched is None else self.on_hand + self.dispatched


@dataclass
class OrderFacts:
    lines: dict[UUID, LineFacts]
    uses_customer_materials: bool
    materials_arrived: bool = False
    production_started: bool = False
    failed_steps: set[str] = field(default_factory=set)
    held: bool = False
    resting: bool = False
    lots_left: bool = False
    dispatched_any: bool = False
    materials: list[dict] = field(default_factory=list)
    dispatches: list[dict] = field(default_factory=list)

    @property
    def statuses(self) -> dict[str, str]:
        lines = list(self.lines.values())
        every = lambda test: bool(lines) and all(test(line) for line in lines)  # noqa: E731
        scheduled = [line.planned or line.has_batch for line in lines]
        made_all = every(lambda line: line.batches_finished)
        packed = made_all and every(lambda line: line.has_lots)
        started = any(line.has_lots for line in lines)
        # Stock that was all written off was never cleared, whatever became of its hold.
        cleared = packed and not self.held and every(lambda line: line.any_good)

        def state(done, begun):
            return COMPLETED if done else IN_PROGRESS if begun else PENDING

        result = {
            "scheduled": state(bool(lines) and all(scheduled), any(scheduled)),
            "in_production": state(made_all, self.production_started),
            "packed": state(packed, started),
            "quality_cleared": state(cleared, any(line.any_good for line in lines)),
            "ready": state(cleared and not self.resting, False),
            "dispatched": state(packed and self.dispatched_any and not self.lots_left, self.dispatched_any),
        }
        if self.uses_customer_materials:
            result["materials_received"] = state(self.materials_arrived, False)
        return {key: result[key] for key in MILESTONES if key in result}


def facts_for(db, org_id: UUID, orders, *, now: datetime | None = None) -> dict[UUID, OrderFacts]:
    """{order id: its facts}. ``orders`` have their lines, batches and executions loaded."""
    now = now or datetime.now(UTC)
    orders = list(orders)
    facts, line_of = {}, {}
    for order in orders:
        facts[order.id] = OrderFacts(
            lines={line.id: LineFacts(Decimal(line.quantity), line.unit) for line in order.lines},
            uses_customer_materials=any(line.materials_source in SUPPLIED for line in order.lines),
        )
        for line in order.lines:
            runs = [link.execution for link in line.batches if link.execution.status != ExecutionStatus.CANCELLED]
            row = facts[order.id].lines[line.id]
            row.has_batch = bool(runs)
            row.batches_finished = bool(runs) and all(run.status == ExecutionStatus.COMPLETED for run in runs)
            for link in line.batches:
                line_of[link.execution_id] = (order, line)
            facts[order.id].failed_steps.update(
                str(step.id)
                for run in runs
                for step in run.execution_steps
                if step.status == ExecutionStepStatus.FAILED
            )
            if any(run.status != ExecutionStatus.PENDING for run in runs):
                facts[order.id].production_started = True
    if not facts:
        return {}
    _add_plan(db, org_id, orders, facts)
    _add_finished_goods(db, org_id, facts, line_of, now)
    _add_materials(db, org_id, orders, facts, line_of)
    return facts


def _add_plan(db, org_id, orders, facts) -> None:
    from app.features.planning.promise import line_dates

    planned = line_dates(db, org_id, [line.id for order in orders for line in order.lines])
    for order in orders:
        for line in order.lines:
            dates = planned.get(str(line.id)) or {}
            facts[order.id].lines[line.id].planned = bool(dates.get("planned") or dates.get("done") == "fulfilled")


def _converted(quantity, unit, wanted) -> Decimal | None:
    try:
        return convert_quantity_decimal(Decimal(quantity), unit, wanted)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _plus(total, amount):
    return None if total is None or amount is None else total + amount


def on_the_way(db, org_id, lot_ids) -> dict[UUID, Decimal]:
    """{lot id: how much of it is between sites}. It has left the lot's quantity but isn't lost."""
    waiting = SiteStockTransfer.quantity - SiteStockTransfer.received_quantity - SiteStockTransfer.loss_quantity
    return dict(
        db.query(SiteStockTransfer.source_item_id, func.sum(waiting))
        .filter(SiteStockTransfer.org_id == org_id, SiteStockTransfer.source_item_id.in_(lot_ids), waiting > 0)
        .group_by(SiteStockTransfer.source_item_id)
        .all()
    )


def _add_finished_goods(db, org_id, facts, line_of, now) -> None:
    if not line_of:
        return
    lots = {
        item.id: item
        for item in db.query(InventoryItem).filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_execution_id.in_(line_of),
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
        )
        if not (item.extra_data or {}).get("library_stock")
        # A batch can make more than the order's product; only that product counts towards it.
        and line_of[item.source_execution_id][1].source_output_id in (None, item.source_output_id)
    }
    held = lot_holds.open_holds(db, org_id, lots)
    here = {key: item for key, item in lots.items() if parse_stored_quantity_to_decimal(item.quantity) > 0}
    moving = on_the_way(db, org_id, lots)
    ready = stock_availability.ready_dates(db, org_id, list(here.values()))
    for key, item in lots.items():
        order, line = line_of[item.source_execution_id]
        order_facts, row = facts[order.id], facts[order.id].lines[line.id]
        row.has_lots = True
        if key in here or key in moving:  # a hold on stock that's been written off has nothing left to stop
            row.any_good = True
            order_facts.held = order_facts.held or key in held or stock_availability.flagged(item)
        if key not in here:
            continue
        row.on_hand = _plus(
            row.on_hand, _converted(parse_stored_quantity_to_decimal(item.quantity), item.unit, row.unit)
        )
        order_facts.lots_left = True
        ready_at, _known = ready[key]
        order_facts.resting = order_facts.resting or (ready_at is not None and ready_at > now)
    left = (
        db.query(ContractDispatchLine, ContractDispatch)
        .join(ContractDispatch, ContractDispatch.id == ContractDispatchLine.dispatch_id)
        .filter(
            ContractDispatch.org_id == org_id,
            ContractDispatchLine.org_id == org_id,
            ContractDispatch.order_id.in_(facts),
        )
        .order_by(ContractDispatch.moved_at, ContractDispatch.id, ContractDispatchLine.id)
        .all()
    )
    trips = {}
    for gone, dispatch in left:
        item = lots.get(gone.inventory_item_id)
        if dispatch.id not in trips:
            trips[dispatch.id] = {"dispatch": dispatch, "lines": []}
            facts[dispatch.order_id].dispatches.append(trips[dispatch.id])
        trips[dispatch.id]["lines"].append(
            {
                "product_name": line_of[item.source_execution_id][1].product_name if item else gone.product_name,
                "quantity": Decimal(gone.quantity),
                "unit": gone.unit,
            }
        )
        if item is None:
            continue
        order, line = line_of[item.source_execution_id]
        row = facts[order.id].lines[line.id]
        row.dispatched = _plus(row.dispatched, _converted(gone.quantity, gone.unit, row.unit))
        facts[order.id].dispatched_any = True
        row.any_good = row.any_good or dispatch.order_id == order.id


# ── The customer's own materials ───────────────────────────────────────────────


def _receipt_of(item) -> str | None:
    """The delivery a lot came from; a lot moved between sites still names it."""
    if item.material_receipt_id:
        return str(item.material_receipt_id)
    return (item.extra_data or {}).get("origin_material_receipt_id")


def _inputs(steps):
    for step in steps:
        for entry in step.actual_inputs if isinstance(step.actual_inputs, list) else []:
            if isinstance(entry, dict) and entry.get("inventory_item_id"):
                yield step.execution_id, str(entry["inventory_item_id"]), entry.get("quantity"), entry.get("unit")


def _add_materials(db, org_id, orders, facts, line_of) -> None:
    """Received = used here + used on their other orders + lost + left, for each delivery."""
    supplied = [order for order in orders if facts[order.id].uses_customer_materials]
    customers = {order.customer_id for order in supplied}
    if not customers:
        return
    receipts = (
        db.query(ContractMaterialReceipt)
        .filter(ContractMaterialReceipt.org_id == org_id, ContractMaterialReceipt.customer_id.in_(customers))
        .order_by(ContractMaterialReceipt.created_at, ContractMaterialReceipt.id)
        .all()
    )
    if not receipts:
        return
    unit_of = {str(receipt.id): receipt.unit for receipt in receipts}
    receipt_of = {}
    left = defaultdict(Decimal)
    owned = (
        db.query(InventoryItem)
        .filter(InventoryItem.org_id == org_id, InventoryItem.contract_customer_id.in_(customers))
        .all()
    )
    for item in owned:
        receipt_id = _receipt_of(item)
        if receipt_id in unit_of:
            receipt_of[str(item.id)] = receipt_id
            left[receipt_id] += parse_stored_quantity_to_decimal(item.quantity)
    lot_ids = [UUID(item_id) for item_id in receipt_of]
    lost = defaultdict(Decimal)
    wasted = (
        db.query(InventoryWastage.inventory_item_id, InventoryWastage.quantity_wasted)
        .filter(InventoryWastage.org_id == org_id, InventoryWastage.inventory_item_id.in_(lot_ids))
        .all()
    )
    for item_id, quantity in wasted:
        lost[receipt_of[str(item_id)]] += Decimal(quantity)
    moved = (
        db.query(
            SiteStockTransfer.source_item_id,
            func.sum(SiteStockTransfer.quantity),
            func.sum(SiteStockTransfer.received_quantity),
            func.sum(SiteStockTransfer.loss_quantity),
        )
        .filter(SiteStockTransfer.org_id == org_id, SiteStockTransfer.source_item_id.in_(lot_ids))
        .group_by(SiteStockTransfer.source_item_id)
        .all()
    )
    for item_id, sent, received, short in moved:
        left[receipt_of[str(item_id)]] += sent - received - short  # still on the way between sites
        lost[receipt_of[str(item_id)]] += short
    used = defaultdict(Decimal)  # (order id, receipt id) -> quantity, None when a unit can't be converted
    steps = (
        db.query(ExecutionStep)
        .filter(
            ExecutionStep.org_id == org_id,
            ExecutionStep.execution_id.in_(line_of),
            ExecutionStep.status == ExecutionStepStatus.COMPLETED,
        )
        .all()
        if line_of
        else []
    )
    for execution_id, item_id, quantity, unit in _inputs(steps):
        receipt_id = receipt_of.get(item_id)
        if receipt_id:
            key = (line_of[execution_id][0].id, receipt_id)
            used[key] = _plus(used[key], _converted(quantity, unit or unit_of[receipt_id], unit_of[receipt_id]))
    for order in supplied:
        for receipt in receipts:
            key = str(receipt.id)
            here = used.get((order.id, key), Decimal(0))
            if receipt.customer_id != order.customer_id or (here == 0 and left[key] <= 0):
                continue  # another customer's, or finished with before this order
            received = Decimal(receipt.quantity)
            facts[order.id].materials_arrived = True
            facts[order.id].materials.append(
                {
                    "name": receipt.stock_snapshot.get("name"),
                    "batch": receipt.stock_snapshot.get("supplier_batch_number"),
                    "unit": receipt.unit,
                    "received": received,
                    "used": here,
                    "used_elsewhere": None
                    if here is None
                    else max(received - here - lost[key] - left[key], Decimal(0)),
                    "lost": lost[key],
                    "left": left[key],
                }
            )


# ── What a page shows ──────────────────────────────────────────────────────────


def number(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def materials_dto(facts: OrderFacts) -> list[dict]:
    return [
        {key: number(value) if isinstance(value, Decimal) else value for key, value in row.items()}
        for row in facts.materials
    ]


def quantities_dto(facts: OrderFacts, line_id: UUID) -> dict:
    line = facts.lines[line_id]
    return {"finished": number(line.finished), "dispatched": number(line.dispatched), "unit": line.unit}


def deliveries_dto(facts: OrderFacts) -> list[dict]:
    """What has left for the customer. Says how it moved, never that duty was paid."""
    return [
        {
            "id": str(trip["dispatch"].id),
            "left_at": trip["dispatch"].moved_at.isoformat(),
            "left_on": trip["dispatch"].moved_at.astimezone(NZ).date().isoformat(),
            "carrier": trip["dispatch"].carrier,
            "consignment_note": trip["dispatch"].consignment_note,
            "treatment": trip["dispatch"].treatment,
            "destination_cca": trip["dispatch"].destination_cca,
            "received_on": trip["dispatch"].received_on.isoformat() if trip["dispatch"].received_on else None,
            "lines": [{**line, "quantity": number(line["quantity"])} for line in trip["lines"]],
        }
        for trip in facts.dispatches
    ]


def milestones_dto(facts: OrderFacts) -> list[dict]:
    return [
        {"key": key, "label": MILESTONES[key][0], "meaning": MILESTONES[key][1], "status": status}
        for key, status in facts.statuses.items()
    ]
