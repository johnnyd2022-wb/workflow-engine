"""Copy producer-selected execution milestones into an immutable portal update."""

from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.step import Step
from app.features.contract_manufacturing.services import order_facts
from app.features.contract_manufacturing.services.orders import OrderError, batch_view, identifier, text_value

MAX_SHARED_STEPS = 100
NEEDS_ATTENTION = "Production needs attention"


def step_candidates(db, org_id, order):
    """Return only steps belonging to batches currently linked to this tenant's order."""
    views = {link.execution_id: batch_view(link.execution) for line in order.lines for link in line.batches}
    batch_ids = set(views)
    if not batch_ids:
        return []
    rows = (
        db.query(ExecutionStep, Step)
        .join(Step, ExecutionStep.step_id == Step.id)
        .filter(
            ExecutionStep.org_id == org_id,
            Step.org_id == org_id,
            ExecutionStep.execution_id.in_(batch_ids),
        )
        .order_by(ExecutionStep.execution_id, ExecutionStep.step_number, ExecutionStep.id)
        .all()
    )
    return [
        {
            "execution_step_id": str(execution_step.id),
            "batch_id": str(execution_step.execution_id),
            "batch_text": views[execution_step.execution_id]["text"],
            "batch_name": views[execution_step.execution_id]["customer_name"],
            "name": step.name,
            "status": execution_step.status.value,
        }
        for execution_step, step in rows
    ]


def derived_progress(db, org_id, order, shared_steps):
    """Validate explicit disclosure and freeze current statuses at publication time."""
    if not isinstance(shared_steps, list) or len(shared_steps) > MAX_SHARED_STEPS:
        raise OrderError(f"shared_steps must be a list of up to {MAX_SHARED_STEPS} steps")
    candidates = {row["execution_step_id"]: row for row in step_candidates(db, org_id, order)}
    selected = []
    seen = set()
    for item in shared_steps:
        if not isinstance(item, dict) or set(item) != {"execution_step_id", "label"}:
            raise OrderError("Each shared step needs an execution_step_id and label")
        step_id = str(identifier(item["execution_step_id"], "execution_step_id"))
        if step_id in seen:
            raise OrderError("A shared step can only be selected once")
        seen.add(step_id)
        row = candidates.get(step_id)
        if row is None:
            raise OrderError("Shared step is not linked to this order", 404)
        label = text_value(item["label"], "shared step label", 100)
        selected.append({"execution_step_id": step_id, "label": label})
    if not selected:
        return {
            "available": False,
            "stage_label": None,
            "step_label": None,
            "percent": None,
            "milestones": [],
            "selection": [],
        }
    milestones = [
        {
            "batch_id": candidates[item["execution_step_id"]]["batch_id"],
            "batch_name": candidates[item["execution_step_id"]]["batch_name"],
            "label": item["label"],
            "status": candidates[item["execution_step_id"]]["status"],
        }
        for item in selected
    ]
    completed = sum(row["status"] == ExecutionStepStatus.COMPLETED.value for row in milestones)
    statuses = {row["status"] for row in milestones}
    if ExecutionStepStatus.FAILED.value in statuses:
        stage = NEEDS_ATTENTION
    elif completed == len(milestones):
        stage = "Shared milestones complete"
    elif statuses & {ExecutionStepStatus.IN_PROGRESS.value, ExecutionStepStatus.COMPLETED.value}:
        stage = "In production"
    else:
        stage = "Shared milestones not started"
    active = next((row["label"] for row in milestones if row["status"] == ExecutionStepStatus.IN_PROGRESS.value), None)
    return {
        "available": True,
        "stage_label": stage,
        "step_label": active,
        "percent": format(completed * 100 / len(milestones), ".1f"),
        "milestones": milestones,
        "selection": selected,
    }


def live_selection(order, chosen):
    """The milestones the producer lets this customer see change by themselves, in their words."""
    if not isinstance(chosen, list) or len(chosen) > len(order_facts.MILESTONES):
        raise OrderError("live_milestones must be a list of milestones")
    offered = set(order_facts.MILESTONES)
    if not any(line.materials_source in order_facts.SUPPLIED for line in order.lines):
        offered.discard("materials_received")
    labels = {}
    for item in chosen:
        if not isinstance(item, dict) or set(item) != {"key", "label"}:
            raise OrderError("Each live milestone needs a key and label")
        key = item["key"]
        if not isinstance(key, str) or key not in offered:
            raise OrderError("That milestone is not available for this order")
        if key in labels:
            raise OrderError("A live milestone can only be selected once")
        labels[key] = text_value(item["label"], "milestone label", 100)
    return [{"key": key, "label": labels[key]} for key in order_facts.MILESTONES if key in labels]


def with_live_milestones(progress, published, facts):
    """``progress`` as published, led by the chosen milestones as they stand now.

    ``published`` is the stored progress, with the producer's choices. The live headline replaces the
    one frozen at publishing, and the frozen step and percent go with it: they would contradict it."""
    selection = published.get("live_selection") or []
    statuses = facts.statuses
    live = [
        {"batch_id": None, "batch_name": None, "label": item["label"], "status": statuses[item["key"]]}
        for item in selection
        if item["key"] in statuses
    ]
    if not live:
        return progress
    # The furthest one reached; part-way through is said, so "Dispatched" never means "some of it".
    reached = [
        row["label"] if row["status"] == order_facts.COMPLETED else f"{row['label']} (under way)"
        for row in live
        if row["status"] != order_facts.PENDING
    ]
    headline = reached[-1] if reached else "Not started yet"
    # A failed step the producer shared stays the headline only while that same step is still failed.
    shared_steps = {item["execution_step_id"] for item in published.get("selection") or []}
    if published.get("stage_label") == NEEDS_ATTENTION and shared_steps & facts.failed_steps:
        headline = NEEDS_ATTENTION
    return {
        **progress,
        "available": True,
        "stage_label": headline,
        "step_label": None,
        "percent": None,
        "live_milestones": live,
    }
