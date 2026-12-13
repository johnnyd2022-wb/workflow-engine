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
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import String as SAString
from sqlalchemy import and_, cast, or_, select

from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.utils.unit_conversion import convert_quantity_decimal
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.engine import StockKey, Supply
from app.features.planning.models import PlanningDemand, PlanningLotLink

HOLD_FLAGS = ("on_hold", "quarantined", "in_transit")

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
LIVE_EXECUTION = (ExecutionStatus.PENDING, ExecutionStatus.IN_PROGRESS)


def stock_key(output_id, unit, site, owner_id=None) -> StockKey:
    return StockKey(str(output_id), unit, str(site.id) if site else None, str(owner_id) if owner_id else None)


def _at_site(column, site):
    """A single-site business keeps NULL sites; with sites on, default-site rows were backfilled,
    but a NULL row is still treated as the default site's rather than dropped."""
    if site is None:
        return column.is_(None)
    if site.is_default:
        return or_(column == site.id, column.is_(None))
    return column == site.id


def _held(item) -> bool:
    extra = item.extra_data
    if extra is None:
        return False
    if not isinstance(extra, dict):
        return True
    return any(extra.get(flag) for flag in HOLD_FLAGS) or "contract_customer_id" in extra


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


def _ready_dates(db, org_id: UUID, items) -> dict:
    """{lot id: (ready instant or None (usable now), known)}."""
    from sqlalchemy.orm import joinedload

    from app.core.db.models.execution_step import ExecutionStep
    from app.features.compliance_checks.checks.output_ready_date_check import resolve_lot_ready_instant

    step_ids = {item.source_execution_step_id for item in items if item.source_execution_step_id}
    steps = {}
    if step_ids:
        steps = {
            row.id: row
            for row in db.query(ExecutionStep)
            .filter(ExecutionStep.org_id == org_id, ExecutionStep.id.in_(step_ids))
            .options(joinedload(ExecutionStep.step))
            .all()
        }
    ready = {}
    for item in items:
        ready[item.id] = resolve_lot_ready_instant(db, item, execution_step=steps.get(item.source_execution_step_id))
    return ready


def on_hand(db, org_id: UUID, output_id: UUID, unit: str, site, owner_id, *, today: date):
    """(supplies, reasons). Each lot is one supply, ready on its Ready Date (today if it has
    none or it has passed), expiring on its expiry date."""
    from app.core.services.lot_holds import held_lot_ids_subquery
    from app.features.planning.material_adapter import _pending_inputs

    query = db.query(InventoryItem).filter(
        InventoryItem.org_id == org_id,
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
        InventoryItem.quantity > 0,
        _at_site(InventoryItem.site_id, site),
        # A lot under a quality hold (GL-P02) can't be sold or used until it is released.
        InventoryItem.id.notin_(held_lot_ids_subquery(org_id)),
    )
    query = query.filter(
        InventoryItem.contract_customer_id == owner_id
        if owner_id is not None
        else InventoryItem.contract_customer_id.is_(None)
    )
    items = [
        item
        for item in query.order_by(InventoryItem.id).all()
        if not _held(item)
        and (item.expiry_date is None or item.expiry_date >= today)
        and not (item.source_output_id is None and (item.extra_data or {}).get("library_stock"))
    ]
    pending = _pending_inputs(db, org_id, [item.id for item in items])
    ready_at = _ready_dates(db, org_id, items)
    key = stock_key(output_id, unit, site, owner_id)
    supplies, reasons = [], []
    for item in items:
        try:
            quantity = convert_quantity_decimal(Decimal(item.quantity), item.unit, unit)
            for used, used_unit in pending.get(str(item.id), ()):
                quantity -= convert_quantity_decimal(Decimal(str(used)), used_unit, unit)
        except (TypeError, ValueError, InvalidOperation):
            reasons.append(f"{item.name} is recorded in {item.unit}, which can't be counted as {unit}")
            continue
        if quantity <= 0:
            continue
        instant, known = ready_at[item.id]
        if not known:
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
    sources=("manual", "contract", "forecast"),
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
            PlanningDemand.status == "open",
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
