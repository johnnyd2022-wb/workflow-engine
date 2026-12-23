"""Sales waiting for stock become planner demand, and stay in step (S2S-PLAN-DEMAND).

A producer can sell stock before it is made. An approved invoice whose stock hasn't been taken yet is
something to make, so each product gets one demand (source='sale') for all of its waiting sales: a small
producer makes a batch of gin, not a batch per invoice. Its quantity is what is *still* waiting, so it
falls as finished batches fill the sales, and a batch that has finished no longer counts towards it
(``current_batches``): its bottles are stock or already sold.

- Every waiting sale counts, even one stock on hand could fill: netting takes that stock off once, for
  all of them together.
- Nothing waiting: the demand is fulfilled and its unstarted batches are cancelled, each recorded in
  "What the planner changed". New waiting sales open it again.
- A demand a person cancelled stays cancelled until more is waiting than when they did.
- Drafts aren't sales. Nor are sales before the go-live date (none at all until one is set) or older
  than ``WINDOW``: that old, a sale with no stock is history nobody recorded, not an order to make.

It says how many invoices wait, never whose: the planner is open to people who can't see sales.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from app.core.db.models.execution import Execution
from app.core.utils.unit_conversion import is_count_unit
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.demand_service import MAX_QUANTITY, output_catalog
from app.features.planning.models import PlanningDemand
from app.features.planning.stock import LIVE_EXECUTION

SALE = "sale"
WINDOW = timedelta(days=180)


def current_batches(db, org_id: UUID, demand: PlanningDemand, batches: list[PlanningBatch]) -> list[PlanningBatch]:
    """The batches that still count towards a demand. Only a sales demand drops any: those finished or
    abandoned, whose output has already come off what is waiting, or never will."""
    if demand.source != SALE:
        return batches
    started = {row.execution_id for row in batches if row.status == "started"}
    live = {
        execution_id
        for (execution_id,) in db.query(Execution.id)
        .filter(Execution.org_id == org_id, Execution.id.in_(started), Execution.status.in_(LIVE_EXECUTION))
        .all()
    }
    return [row for row in batches if row.status != "started" or row.execution_id in live]


def _waiting(db, org_id: UUID, today: date) -> dict[str, dict]:
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    catalog = {row["id"]: row for row in output_catalog(db, org_id)}
    out: dict[str, dict] = {}
    for sale in SalesTraceabilityService(db).sales_without_stock(org_id, since=today - WINDOW):
        output = catalog.get(str(sale["source_output_id"]))
        units = sale["units"].quantize(Decimal("0.0001"))
        if output is None or (is_count_unit(output["unit"]) and units != units.to_integral_value()):
            continue  # Batch matching already lists these as needing the owner
        row = out.setdefault(
            output["id"], {"quantity": Decimal(0), "due": sale["sold_on"], "invoices": set(), "unit": output["unit"]}
        )
        row["quantity"] += units
        row["due"] = min(row["due"], sale["sold_on"])
        row["invoices"].add(sale["invoice_id"])
    return {output_id: row for output_id, row in out.items() if 0 < row["quantity"] <= MAX_QUANTITY}


def _cancel_unstarted(db, org_id: UUID, demand_id: UUID, trigger: str) -> list:
    from app.features.planning.material_adapter import close_commitments
    from app.features.planning.replan import UNSTARTED, _event

    events = []
    for batch in (
        db.query(PlanningBatch)
        .filter(
            PlanningBatch.org_id == org_id,
            PlanningBatch.demand_id == demand_id,
            PlanningBatch.status.in_(UNSTARTED),
        )
        .with_for_update()
        .populate_existing()
        .all()
    ):
        batch.status = "cancelled"
        batch.revision += 1
        close_commitments(db, org_id, batch.id, "released")
        reason = "No sales are waiting for it any more"
        events.append(_event(db, org_id, batch, "cancelled", reason, trigger, batch.proposed_start_date))
    return events


def sync_sales_demand(db, org_id: UUID, *, today: date, trigger: str = "page_load") -> dict:
    """``{"changes": [(action, demand)], "events": [replan events]}``. Idempotent, under the org planning
    lock. Run before ``replan``, which then sizes the batches to the new quantity."""
    from app.features.planning.batch_service import _lock_org

    _lock_org(db, org_id)
    waiting = _waiting(db, org_id, today)
    existing = {
        row.source_ref: row
        for row in db.query(PlanningDemand)
        .filter(PlanningDemand.org_id == org_id, PlanningDemand.source == SALE)
        .with_for_update()
        .populate_existing()
        .all()
    }
    result: dict = {"changes": [], "events": []}
    for output_id, sales in waiting.items():
        count = len(sales["invoices"])
        reference = f"Sold, waiting for stock ({count} invoice{'' if count == 1 else 's'})"
        wanted = (reference, sales["quantity"], sales["unit"], sales["due"])
        row = existing.get(f"{SALE}:{output_id}")
        if row is None:
            row = PlanningDemand(
                org_id=org_id,
                source_output_id=UUID(output_id),
                priority=0,
                source=SALE,
                source_ref=f"{SALE}:{output_id}",
            )
            row.reference, row.quantity, row.unit, row.due_date = wanted
            db.add(row)
            action = "created"
        elif row.status == "cancelled" and sales["quantity"] <= row.quantity:
            row.quantity = sales["quantity"]  # so that new sales are what opens it again
            continue
        elif row.status == "open" and wanted == (row.reference, row.quantity, row.unit, row.due_date):
            continue
        else:
            action = "updated" if row.status == "open" else "reopened"
            row.status = "open"
            row.reference, row.quantity, row.unit, row.due_date = wanted
        db.flush()
        result["changes"].append((f"planning_demand_synced_{action}", row))
    for ref, row in existing.items():
        if ref.removeprefix(f"{SALE}:") in waiting or row.status == "fulfilled":
            continue
        result["events"] += _cancel_unstarted(db, org_id, row.id, trigger)
        row.status = "fulfilled"
        result["changes"].append(("planning_demand_synced_fulfilled", row))
    db.flush()
    return result
