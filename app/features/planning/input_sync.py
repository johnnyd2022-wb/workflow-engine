"""What planned batches need from another workflow becomes planner demand (S2S-PLAN-INTERMEDIATES-DEMAND).

A planned gin batch needs spirit the still has to make. Each such output gets one demand (source='input'):
everything the planned batches need of it, due when the first of them starts. Stock on hand comes off once,
for every demand together, when it is planned (netting).

- A batch counts until it has taken the input: one that has started but not recorded it still needs it.
- An order typed in for the same output is taken to be for these batches (``same_need`` in ``batch_service``):
  before this, typing one was the only way to plan them. The two are planned as one need, the larger, not
  added together. Contract orders and sales are always on top.
- Two workflows that feed each other ask for nothing: each batch would ask for another, for ever.
- Nothing needs it any more: the demand closes and its unstarted batches are cancelled, as for sales.
- Cancelling dismisses the batches it counted: only a batch planned later asks again.

Batches are planned only when a person asks.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_CEILING, Decimal
from uuid import UUID

from app.core.db.models.execution import Execution
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.step import Step
from app.core.domain.recipe_links import output_key
from app.core.utils.unit_conversion import convert_quantity_decimal, is_count_unit
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.demand_service import MAX_QUANTITY, output_catalog
from app.features.planning.intermediates import circular_outputs
from app.features.planning.models import PlanningDemand
from app.features.planning.sales_sync import existing_demands, reconcile
from app.features.planning.stock import LIVE_EXECUTION

INPUT = "input"
MAX_ROUNDS = 10  # longer chains of workflows than this settle on the next load
SHARED = "An order for this is open too. They are planned as one need, not added together."


def _batches(db, org_id: UUID) -> list[PlanningBatch]:
    """Batches still to come, or being made now."""
    return (
        db.query(PlanningBatch)
        .join(
            PlanningDemand,
            (PlanningDemand.org_id == PlanningBatch.org_id) & (PlanningDemand.id == PlanningBatch.demand_id),
        )
        .outerjoin(Execution, (Execution.org_id == PlanningBatch.org_id) & (Execution.id == PlanningBatch.execution_id))
        .filter(
            PlanningBatch.org_id == org_id,
            (PlanningBatch.status.in_(("blocked", "planned")) & (PlanningDemand.status == "open"))
            | ((PlanningBatch.status == "started") & Execution.status.in_(LIVE_EXECUTION)),
        )
        .order_by(PlanningBatch.proposed_start_date, PlanningBatch.id)
        .all()
    )


def _taken(db, org_id: UUID, batches) -> set[tuple]:
    """(execution, step) pairs of started batches that have taken their inputs. What an unfinished step has
    recorded already comes off stock on hand."""
    started = [row.execution_id for row in batches if row.execution_id is not None]
    if not started:
        return set()
    rows = db.query(ExecutionStep).filter(ExecutionStep.org_id == org_id, ExecutionStep.execution_id.in_(started)).all()
    return {(row.execution_id, row.step_id) for row in rows if row.completed_at is not None or row.actual_inputs}


def _made_inputs(db, org_id: UUID) -> dict[UUID, list]:
    """Workflow -> its (step, input) pairs that name another workflow's output."""
    from app.features.planning.material_adapter import raw_inputs

    steps: dict[UUID, list[Step]] = {}
    for step in db.query(Step).filter(Step.org_id == org_id).order_by(Step.position, Step.id).all():
        steps.setdefault(step.process_id, []).append(step)
    found = {}
    for process_id, rows in steps.items():
        try:
            made = [(step, item) for step, _index, item, external in raw_inputs(rows) if external]
        except ValueError:
            continue  # the material check says this workflow needs a review
        if made:
            found[process_id] = made
    return found


def _needed(db, org_id: UUID, dismissed: dict[str, set]) -> dict[str, dict]:
    inputs = _made_inputs(db, org_id)
    batches = [row for row in _batches(db, org_id) if row.process_id in inputs] if inputs else []
    if not batches:
        return {}
    catalog = {row["id"]: row for row in output_catalog(db, org_id)}
    uses: dict[UUID, set[UUID]] = {}
    for process_id, rows in inputs.items():
        for _step, item in rows:
            output = catalog.get(output_key(item["source_output_id"]))
            if output is not None:
                uses.setdefault(process_id, set()).add(UUID(output["process_id"]))
    circular = circular_outputs(uses, {UUID(row["id"]): UUID(row["process_id"]) for row in catalog.values()})
    taken = _taken(db, org_id, batches)
    out: dict[str, dict] = {}
    for batch in batches:
        for step, item in inputs[batch.process_id]:
            output = catalog.get(output_key(item["source_output_id"]))
            if output is None or UUID(output["id"]) in circular or (batch.execution_id, step.id) in taken:
                continue
            if str(batch.id) in dismissed.get(output["id"], ()):
                continue
            try:
                quantity = convert_quantity_decimal(Decimal(str(item["quantity"])), item["unit"], output["unit"])
            except (ArithmeticError, KeyError, TypeError, ValueError):
                continue  # the material check says this input can't be converted
            if not quantity.is_finite() or quantity <= 0:
                continue
            row = out.setdefault(
                output["id"],
                {
                    "quantity": Decimal(0),
                    "unit": output["unit"],
                    "due": batch.proposed_start_date,
                    "priority": 0,
                    "lines": set(),
                },
            )
            row["quantity"] += quantity
            row["due"] = min(row["due"], batch.proposed_start_date)
            row["priority"] = max(row["priority"], batch.priority)
            row["lines"] |= {str(batch.id)}
    ordered = {
        str(output_id)
        for (output_id,) in db.query(PlanningDemand.source_output_id)
        .filter(PlanningDemand.org_id == org_id, PlanningDemand.source == "manual", PlanningDemand.status == "open")
        .all()
    }
    for output_id, row in out.items():
        count = len(row["lines"])
        row["reference"] = f"Needed by {count} planned batch{'' if count == 1 else 'es'}"
        row["note"] = SHARED if output_id in ordered else None
        whole = Decimal(1) if is_count_unit(row["unit"]) else Decimal("0.0001")
        row["quantity"] = row["quantity"].quantize(whole, rounding=ROUND_CEILING)
    return {output_id: row for output_id, row in out.items() if row["quantity"] <= MAX_QUANTITY}


def sync_input_demand(db, org_id: UUID, *, trigger: str = "page_load") -> dict:
    """Same shape as ``sync_sales_demand``. Idempotent, under the org planning lock."""
    existing, dismissed = existing_demands(db, org_id, INPUT)
    wanted = _needed(db, org_id, dismissed)
    done = "No planned batch needs it any more"
    return reconcile(db, org_id, INPUT, wanted, existing, dismissed, trigger=trigger, done=done)


def replan_with_inputs(db, org_id: UUID, *, today: date, trigger: str) -> dict:
    """``replan``, then what the plan now needs from other workflows, until neither changes the other: a batch
    added or dropped changes what the still must make, which can add or drop a batch of its own."""
    from app.features.planning.replan import replan

    result: dict = {"changes": [], "events": []}
    for _ in range(MAX_ROUNDS):
        moved = replan(db, org_id, today=today, trigger=trigger)
        inputs = sync_input_demand(db, org_id, trigger=trigger)
        result["changes"] += inputs["changes"]
        result["events"] += [*moved, *inputs["events"]]
        if not moved and not inputs["changes"]:
            break
    return result
