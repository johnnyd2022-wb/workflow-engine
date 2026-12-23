"""Stock on hand and output already planned for one product, as engine supplies (GL-P07 B3).

Netting, the stock-cover forecast and promise dates all read stock through here, so they agree
on what counts (AVAILABILITY_RULE): stock of exactly that workflow output, at the planning site,
owned by the same party, not expired, not under an open quality hold (lot_holds) or flagged on
hold / quarantined / in transit, less what an unfinished batch has already recorded using. Each
lot is supply from its Ready Date (the output's ready-date rule, read through
``output_ready_date_check.resolve_lot_ready_instant``), not before. A lot whose ready date can't
be worked out yet counts from today, with a reason, as the execution consumption guard and the
inventory list treat it as usable now. Planned output is every live batch of that output at that
site.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import String as SAString
from sqlalchemy import and_, cast, or_, select

from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.services import stock_availability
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
        "on unfinished steps. Each lot counts from its Ready Date; a lot whose Ready Date "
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
    supplies = []
    for lot in lots:
        item, quantity, instant = lot.item, lot.quantity, lot.ready_at
        if not lot.ready_known:
            # The output has a ready-date rule but this lot's date isn't known. Execution lets it be
            # used now and the inventory list shows it as usable, so it counts from today, and says so.
            shown = format(quantity.normalize(), "f")
            reasons.append(f"{shown} {unit} of {item.name} have no Ready Date recorded, so they count as ready now")
        ready = max(_ready_day(instant), today) if instant is not None else today
        if item.expiry_date is not None and item.expiry_date < ready:
            continue  # out of date before it can be used
        supplies.append(Supply(f"lot:{item.id}", key, quantity, ready, item.expiry_date))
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
