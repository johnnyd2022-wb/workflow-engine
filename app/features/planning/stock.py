"""Stock on hand and output already planned for one product, as engine supplies (GL-P07 B3).

Netting, the stock-cover forecast and promise dates all read stock through here, so they agree
on what counts (AVAILABILITY_RULE): stock of exactly that workflow output, at the planning site,
owned by the same party, not expired, not under an open quality hold (lot_holds) or flagged on
hold / quarantined / in transit, less what an unfinished batch has already recorded using and what
an open contract order still needs of the goods its own batches made (``set_aside``). Each lot is supply from its Ready Date (the output's ready-date rule, read through
``output_ready_date_check.resolve_lot_ready_instant``), not before. A lot whose ready date can't
be worked out yet counts from today, with a reason, as the execution consumption guard and the
inventory list treat it as usable now. Planned output is every live batch of that output at that
site.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import String as SAString
from sqlalchemy import and_, cast, exists, or_, select

from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.services import lot_holds, stock_availability
from app.core.utils.unit_conversion import convert_quantity_decimal
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.engine import StockKey, Supply
from app.features.planning.models import PlanningDemand, PlanningLotLink

# Which availability rule planning counts stock by (design review X3: each response says which
# rule it used). "Usable": the lot can be used for this demand, from its Ready Date on.
AVAILABILITY_RULE = {
    "id": "planning.usable",
    "description": (
        "Lots made or linked to this product at this site and owned by the same party; not expired, "
        "under a quality hold, on hold, quarantined or in transit; less inputs already recorded "
        "on unfinished steps and goods an open contract order's own batches made for it, up to what "
        "it still needs. Each lot counts from its Ready Date; a lot whose Ready Date "
        "isn't known counts from today, as it can be used now."
    ),
}
# The same rule by its shared name (app/core/services/stock_availability.py). Responses send both;
# ``availability_rule`` is the older one.
STILL_COUNTING = (stock_availability.WRITE_OFF_PLACES,)
STOCK_RULE = stock_availability.describe(stock_availability.USABLE, still_counting=STILL_COUNTING)
# Demand worked out from what is still waiting: finished batches have already come off it.
FILLED_BY_STOCK = ("sale", "input")
LIVE_EXECUTION = (ExecutionStatus.PENDING, ExecutionStatus.IN_PROGRESS)


def stock_key(output_id, unit, site, owner_id=None) -> StockKey:
    return StockKey(str(output_id), unit, str(site.id) if site else None, str(owner_id) if owner_id else None)


def demand_owners(db, org_id: UUID, demands) -> dict[UUID, UUID | None]:
    """Who the stock for each demand belongs to: a contract order's customer, otherwise the
    producer (None). Contract demand is never met from the producer's own stock."""
    from app.features.contract_manufacturing.models.orders import ContractOrder, ContractOrderLine

    refs = {row.source_ref for row in demands if row.source == "contract" and row.source_ref}
    customers = {}
    if refs:
        customers = dict(
            db.query(cast(ContractOrderLine.id, SAString), ContractOrder.customer_id)
            .join(
                ContractOrder,
                (ContractOrder.org_id == ContractOrderLine.org_id) & (ContractOrder.id == ContractOrderLine.order_id),
            )
            .filter(ContractOrderLine.org_id == org_id, cast(ContractOrderLine.id, SAString).in_(refs))
            .all()
        )
    return {row.id: customers.get(row.source_ref) if row.source == "contract" else None for row in demands}


def _order_lots(db, org_id: UUID, demands, unit: str, *, today: date):
    """What the batches linked to these contract demands' order lines have made: ({execution id: demand},
    those the planner started that are still running, the lots still here, {execution id: quantity sent}).

    Whoever owns the finished goods. Goods here count at any site, and while on hold or resting: a batch
    waiting for its checks isn't a reason to make the order again. Written-off goods don't, nor goods out
    of date before the order is due, or by today if it is overdue, nor anything else the batch made.
    What was sent counts whatever its expiry."""
    from app.features.contract_manufacturing.models import ContractDispatchLine
    from app.features.contract_manufacturing.models.orders import ContractOrder, ContractOrderExecution

    lines = {row.source_ref: row for row in demands if row.source == "contract" and row.source_ref}
    if not lines:
        return {}, set(), [], {}
    running = exists().where(
        PlanningBatch.org_id == ContractOrderExecution.org_id,
        PlanningBatch.execution_id == ContractOrderExecution.execution_id,
        PlanningBatch.status == "started",
        Execution.status.in_(LIVE_EXECUTION),
    )
    linked = (
        db.query(ContractOrderExecution.execution_id, ContractOrderExecution.line_id, running)
        .join(
            ContractOrder,
            (ContractOrder.org_id == ContractOrderExecution.org_id)
            & (ContractOrder.id == ContractOrderExecution.order_id),
        )
        .join(
            Execution,
            (Execution.org_id == ContractOrderExecution.org_id) & (Execution.id == ContractOrderExecution.execution_id),
        )
        .filter(
            ContractOrderExecution.org_id == org_id,
            cast(ContractOrderExecution.line_id, SAString).in_(lines),
            ContractOrder.status != "cancelled",
        )
        .all()
    )
    if not linked:
        return {}, set(), [], {}
    made_by = {execution_id: lines[str(line_id)] for execution_id, line_id, _ in linked}
    goods = (
        InventoryItem.source_execution_id.in_(made_by),
        InventoryItem.source_output_id.in_({row.source_output_id for row in lines.values()}),
    )
    found, _ = stock_availability.lots(
        db, org_id, stock_availability.ON_HAND, *goods, unit=unit, as_of=date.min, order_goods=True
    )

    def its_own(item):
        return item.source_output_id == made_by[item.source_execution_id].source_output_id

    here = [
        lot
        for lot in found
        if its_own(lot.item)
        and (
            lot.item.expiry_date is None
            or lot.item.expiry_date >= max(made_by[lot.item.source_execution_id].due_date, today)
        )
    ]
    sent: dict[UUID, Decimal] = {}
    dispatched = (
        db.query(ContractDispatchLine, InventoryItem)
        .join(
            InventoryItem,
            (InventoryItem.org_id == ContractDispatchLine.org_id)
            & (InventoryItem.id == ContractDispatchLine.inventory_item_id),
        )
        .filter(ContractDispatchLine.org_id == org_id, *goods)
        .all()
    )
    for line, item in dispatched:
        if not its_own(item):
            continue
        try:
            quantity = convert_quantity_decimal(line.quantity, line.unit, unit)
        except (TypeError, ValueError, InvalidOperation):
            continue  # not countable in this unit, as for a lot still here
        sent[item.source_execution_id] = sent.get(item.source_execution_id, Decimal(0)) + quantity
    return made_by, {execution_id for execution_id, _, live in linked if live}, here, sent


def order_goods(db, org_id: UUID, demands, unit: str, *, today: date):
    """({demand id: how much of it its own order has already made}, the finished batches that made it).

    A contract order's goods cover the order line their batch is linked to, whether still here or
    dispatched, and no other contract order, surplus included. A batch the planner started that is still
    running counts as planned, not made: never both."""
    made_by, running, here, sent = _order_lots(db, org_id, demands, unit, today=today)
    made: dict[UUID, Decimal] = {}
    for execution_id, quantity in [*((lot.item.source_execution_id, lot.quantity) for lot in here), *sent.items()]:
        if execution_id not in running:
            demand = made_by[execution_id]
            made[demand.id] = made.get(demand.id, Decimal(0)) + quantity
    return made, set(made_by) - running


def set_aside(db, org_id: UUID, output_id: UUID, unit: str, *, today: date) -> dict[UUID, Decimal]:
    """{lot id: how much of it an open contract order still needs}, for goods the order's own batches made.

    Those goods cover the order (``order_goods``), so they can't be the producer's spare stock as well.
    Only what the order hasn't been sent yet is kept back: anything made beyond it stays spare. Lots that
    can be used now are kept for the order before ones on hold."""
    demands = (
        db.query(PlanningDemand)
        .filter(
            PlanningDemand.org_id == org_id,
            PlanningDemand.source_output_id == output_id,
            PlanningDemand.source == "contract",
            PlanningDemand.status == "open",
        )
        .all()
    )
    made_by, _, here, sent = _order_lots(db, org_id, demands, unit, today=today)
    needed: dict[UUID, Decimal] = {}
    for demand in {row.id: row for row in made_by.values()}.values():
        try:
            needed[demand.id] = convert_quantity_decimal(demand.quantity, demand.unit, unit)
        except (TypeError, ValueError, InvalidOperation):
            continue
    for execution_id, quantity in sent.items():
        if made_by[execution_id].id in needed:
            needed[made_by[execution_id].id] -= quantity
    held = lot_holds.open_holds(db, org_id, [lot.item.id for lot in here])
    kept = {}
    for lot in sorted(
        here,
        key=lambda lot: (
            lot.item.id in held or stock_availability.flagged(lot.item),
            lot.item.created_at,
            str(lot.item.id),
        ),
    ):
        demand_id = made_by[lot.item.source_execution_id].id
        take = min(lot.quantity, needed.get(demand_id, Decimal(0)))
        if take > 0:
            kept[lot.item.id] = take
            needed[demand_id] -= take
    return kept


def _ready_day(instant: datetime) -> date:
    """The planning day a lot becomes usable: the server's local calendar day of its ready
    instant, the same clock as ``today`` (``date.today()``). A lot ready at any time that day
    counts from that day, as a batch does."""
    return instant.astimezone().date()


def on_hand(db, org_id: UUID, output_id: UUID, unit: str, site, owner_id, *, today: date):
    """(supplies, reasons). Each lot is one supply, ready on its Ready Date (today if it has
    none or it has passed), expiring on its expiry date."""
    lots, reasons = stock_availability.lots(
        db,
        org_id,
        stock_availability.USABLE,
        or_(
            InventoryItem.source_output_id == output_id,
            and_(
                InventoryItem.source_output_id.is_(None),
                InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
                InventoryItem.contract_customer_id.is_(None),
                InventoryItem.id.in_(
                    select(PlanningLotLink.lot_id).where(
                        PlanningLotLink.org_id == org_id, PlanningLotLink.source_output_id == output_id
                    )
                ),
            ),
        ),
        stock_availability.at_site(InventoryItem.site_id, site),
        unit=unit,
        as_of=today,
        owner_id=owner_id,
        still_counting=STILL_COUNTING,
        # A lot linked by hand is dropped if it was set aside as library stock afterwards.
        leave_out=lambda item: item.source_output_id is None and (item.extra_data or {}).get("library_stock"),
    )
    key = stock_key(output_id, unit, site, owner_id)
    kept = set_aside(db, org_id, output_id, unit, today=today) if owner_id is None and lots else {}
    aside = Decimal(0)
    supplies = []
    for lot in lots:
        item, instant = lot.item, lot.ready_at
        take = min(kept.get(item.id, Decimal(0)), lot.quantity)
        aside += take
        quantity = lot.quantity - take
        if quantity <= 0:
            continue
        if not lot.ready_known:
            # The output has a ready-date rule but this lot's date isn't known. Execution lets it be
            # used now and the inventory list shows it as usable, so it counts from today, and says so.
            shown = format(quantity.normalize(), "f")
            reasons.append(f"{shown} {unit} of {item.name} have no Ready Date recorded, so they count as ready now")
        ready = max(_ready_day(instant), today) if instant is not None else today
        if item.expiry_date is not None and item.expiry_date < ready:
            continue  # out of date before it can be used
        supplies.append(Supply(f"lot:{item.id}", key, quantity, ready, item.expiry_date))
    if aside:
        shown = format(aside.normalize(), "f")
        reasons.append(f"{shown} {unit} made for contract orders aren't counted as spare stock")
    return supplies, list(dict.fromkeys(reasons))


def planned_output(
    db,
    org_id: UUID,
    output_id: UUID,
    unit: str,
    site,
    owner_id,
    *,
    today: date,
    exclude_demand_ids=(),
    sources=("manual", "contract", "forecast", "sale", "input"),
    blocked: bool | None = None,
):
    """Live batches of this output at this site: not started yet, or started and still being
    made (their output isn't in stock yet). Each is a supply on its ready date.

    ``blocked`` narrows to blocked batches only (True) or leaves them out (False): stock cover
    doesn't count a batch that can't start. Netting (None) plans against every live batch."""
    waiting = {None: ("blocked", "planned"), True: ("blocked",), False: ("planned",)}[blocked]
    started = (PlanningBatch.status == "started") & Execution.status.in_(LIVE_EXECUTION)
    rows = (
        db.query(PlanningBatch, PlanningDemand)
        .join(
            PlanningDemand,
            (PlanningDemand.org_id == PlanningBatch.org_id) & (PlanningDemand.id == PlanningBatch.demand_id),
        )
        .outerjoin(Execution, (Execution.org_id == PlanningBatch.org_id) & (Execution.id == PlanningBatch.execution_id))
        .filter(
            PlanningBatch.org_id == org_id,
            PlanningBatch.source_output_id == output_id,
            PlanningBatch.unit == unit,
            PlanningBatch.site_id.is_(None) if site is None else PlanningBatch.site_id == site.id,
            PlanningBatch.status.in_(waiting) if blocked else or_(PlanningBatch.status.in_(waiting), started),
            PlanningDemand.source.in_(sources),
            # Sales and inputs can all be filled while a batch for them is still being made: it is still supply.
            or_(PlanningDemand.status == "open", PlanningDemand.source.in_(FILLED_BY_STOCK) & started),
        )
        .order_by(PlanningBatch.proposed_start_date, PlanningBatch.id)
        .all()
    )
    rows = [(batch, demand) for batch, demand in rows if demand.id not in set(exclude_demand_ids)]
    owners = demand_owners(db, org_id, [demand for _, demand in rows])
    key = stock_key(output_id, unit, site, owner_id)
    supplies = []
    for batch, demand in rows:
        if owners.get(demand.id) != owner_id:
            continue
        ready = batch.theoretical_ready_date or batch.proposed_start_date + timedelta(
            days=int(batch.snapshot.get("elapsed_days") or 0)
        )
        use_by = batch.snapshot.get("use_by_date")
        expiry = date.fromisoformat(use_by) if use_by else None
        if expiry is not None and expiry < max(ready, today):
            continue
        supplies.append(Supply(f"batch:{batch.id}", key, batch.quantity, max(ready, today), expiry))
    return supplies
