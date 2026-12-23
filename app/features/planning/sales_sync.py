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
- Cancelling dismisses the sales it counted for good (``sale_lines``): only later ones open it again.
- A sale to a contract customer of what their contract order makes is left out: the order is already
  demand, and its goods leave by dispatch, so no sale line would ever take stock for it.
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
from app.features.planning.stock import FILLED_BY_STOCK, LIVE_EXECUTION

SALE = "sale"
WINDOW = timedelta(days=180)


def current_batches(db, org_id: UUID, demand: PlanningDemand, batches: list[PlanningBatch]) -> list[PlanningBatch]:
    """The batches that still count towards a demand. A sales or input demand drops those finished or
    abandoned: their output is stock now, or has already come off what is waiting, or never will."""
    if demand.source not in FILLED_BY_STOCK:
        return batches
    started = {row.execution_id for row in batches if row.status == "started"}
    live = {
        execution_id
        for (execution_id,) in db.query(Execution.id)
        .filter(Execution.org_id == org_id, Execution.id.in_(started), Execution.status.in_(LIVE_EXECUTION))
        .all()
    }
    return [row for row in batches if row.status != "started" or row.execution_id in live]


def _contract_goods(db, org_id: UUID) -> tuple[set, set]:
    """(contact, output) pairs that contract orders make, by the contact's id and by its Xero id. No invoice
    names its contract order, so the customer and the output, both by id, are what ties them."""
    from app.features.contract_manufacturing.models import ContractCustomer, ContractOrder, ContractOrderLine
    from app.features.crm.models.xero_contact import XeroContact

    rows = (
        db.query(XeroContact.id, XeroContact.xero_contact_id, ContractOrderLine.source_output_id)
        .join(
            ContractCustomer,
            (ContractCustomer.org_id == XeroContact.org_id) & (ContractCustomer.crm_contact_id == XeroContact.id),
        )
        .join(
            ContractOrder,
            (ContractOrder.org_id == ContractCustomer.org_id) & (ContractOrder.customer_id == ContractCustomer.id),
        )
        .join(
            ContractOrderLine,
            (ContractOrderLine.org_id == ContractOrder.org_id) & (ContractOrderLine.order_id == ContractOrder.id),
        )
        .filter(
            XeroContact.org_id == org_id,
            ContractOrder.status.in_(("confirmed", "completed")),
            ContractOrderLine.source_output_id.isnot(None),
        )
        .distinct()
        .all()
    )
    return (
        {(contact, output) for contact, _xero, output in rows},
        {(xero, output) for _contact, xero, output in rows if xero},
    )


def _waiting(db, org_id: UUID, today: date, dismissed: dict[str, set]) -> dict[str, dict]:
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    sales = SalesTraceabilityService(db).sales_without_stock(org_id, since=today - WINDOW)
    if not sales:
        return {}
    catalog = {row["id"]: row for row in output_catalog(db, org_id)}
    by_contact, by_xero_contact = _contract_goods(db, org_id)
    out: dict[str, dict] = {}
    for sale in sales:
        made = sale["source_output_id"]
        output = catalog.get(str(made))
        units = sale["units"].quantize(Decimal("0.0001"))
        if output is None or (is_count_unit(output["unit"]) and units != units.to_integral_value()):
            continue  # Batch matching already lists these as needing the owner
        if (sale["contact_id"], made) in by_contact or (sale["xero_contact_id"], made) in by_xero_contact:
            continue
        if sale["line"] in dismissed.get(output["id"], ()):
            continue
        row = out.setdefault(
            output["id"],
            {"quantity": Decimal(0), "due": sale["sold_on"], "invoices": set(), "lines": [], "unit": output["unit"]},
        )
        row["quantity"] += units
        row["due"] = min(row["due"], sale["sold_on"])
        row["invoices"].add(sale["invoice_id"])
        row["lines"].append(sale["line"])
    return {output_id: row for output_id, row in out.items() if 0 < row["quantity"] <= MAX_QUANTITY}


def _cancel_unstarted(db, org_id: UUID, demand_id: UUID, trigger: str, reason: str) -> list:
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
        events.append(_event(db, org_id, batch, "cancelled", reason, trigger, batch.proposed_start_date))
    return events


def existing_demands(db, org_id: UUID, source: str) -> tuple[dict[str, PlanningDemand], dict[str, set]]:
    """This source's demands by output, and what a person dismissed from each by cancelling it."""
    from app.features.planning.batch_service import _lock_org

    _lock_org(db, org_id)
    existing = {
        row.source_ref.removeprefix(f"{source}:"): row
        for row in db.query(PlanningDemand)
        .filter(PlanningDemand.org_id == org_id, PlanningDemand.source == source)
        .with_for_update()
        .populate_existing()
        .all()
    }
    dismissed = {}
    for output_id, row in existing.items():
        kept = row.sale_lines or {}
        lines = {*kept.get("dismissed", ()), *(kept.get("counted", ()) if row.status == "cancelled" else ())}
        dismissed[output_id] = lines
        if row.status == "cancelled" and kept.get("counted"):
            row.sale_lines = {"counted": [], "dismissed": sorted(lines)}
    return existing, dismissed


def reconcile(db, org_id: UUID, source: str, wanted: dict[str, dict], existing, dismissed, *, trigger, done) -> dict:
    """Make this source's demands say what is ``wanted`` per output (reference, quantity, unit, due, priority,
    the lines counted and perhaps a note), and close the rest. ``done`` says why, in "What the planner changed"."""
    result: dict = {"changes": [], "events": []}
    for output_id, want in wanted.items():
        values = (want["reference"], want["quantity"], want["unit"], want["due"], want["priority"], want.get("note"))
        row = existing.get(output_id)
        action = None
        if row is None:
            row = PlanningDemand(
                org_id=org_id, source_output_id=UUID(output_id), source=source, source_ref=f"{source}:{output_id}"
            )
            db.add(row)
            action = "created"
        elif row.status != "open":
            action = "reopened"
        elif values != (row.reference, row.quantity, row.unit, row.due_date, row.priority, row.source_note):
            action = "updated"
        if action is not None:
            row.status = "open"
            row.reference, row.quantity, row.unit, row.due_date, row.priority, row.source_note = values
        lines = {"counted": sorted(want["lines"]), "dismissed": sorted(dismissed.get(output_id, ()))}
        if row.sale_lines != lines:
            row.sale_lines = lines
        if action is not None:
            db.flush()
            result["changes"].append((f"planning_demand_synced_{action}", row))
    for output_id, row in existing.items():
        if output_id in wanted or row.status != "open":
            continue
        result["events"] += _cancel_unstarted(db, org_id, row.id, trigger, done)
        row.status = "fulfilled"
        result["changes"].append(("planning_demand_synced_fulfilled", row))
    db.flush()
    return result


def sync_sales_demand(db, org_id: UUID, *, today: date, trigger: str = "page_load") -> dict:
    """``{"changes": [(action, demand)], "events": [replan events]}``. Idempotent, under the org planning
    lock. Run before ``replan``, which then sizes the batches to the new quantity."""
    existing, dismissed = existing_demands(db, org_id, SALE)
    wanted = {}
    for output_id, sales in _waiting(db, org_id, today, dismissed).items():
        count = len(sales["invoices"])
        reference = f"Sold, waiting for stock ({count} invoice{'' if count == 1 else 's'})"
        wanted[output_id] = {**sales, "reference": reference, "priority": 0}
    done = "No sales are waiting for it any more"
    return reconcile(db, org_id, SALE, wanted, existing, dismissed, trigger=trigger, done=done)
