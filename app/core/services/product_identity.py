"""Which finished product a sale is for, by identity (wb NAMEID-FIFO, conventions §7a).

A finished product is a **workflow output**: ``steps.outputs[].id``. The lots a batch makes carry
it as ``InventoryItem.source_output_id`` and a Xero product mapping names it in
``ProductMapping.biz_e_source_output_id``. Selling, assigning, returning and forecasting all key
on that id. The product's name is display text only: two workflows can each make a "Gin 700ml",
and either can be renamed.

When two outputs share a name, the label a person sees says which is which ("Workflow – Output").
It never shows an id.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.process import Process
from app.core.db.models.step import Step

NEEDS_PRODUCT_MESSAGE = (
    "This product mapping doesn't say which workflow output it sells, so no stock was taken. Pick the product it is."
)


def _ordered_steps(db: Session, org_id: UUID):
    processes = {p.id: p for p in db.query(Process).filter(Process.org_id == org_id).all()}
    by_process: dict = {}
    for step in db.query(Step).filter(Step.org_id == org_id).all():
        by_process.setdefault(step.process_id, []).append(step)
    for process_id, steps in by_process.items():
        process = processes.get(process_id)
        if process is None:
            continue
        yield (
            process,
            sorted(steps, key=lambda s: (s.position if s.position is not None else 0, s.step_number or 0)),
        )


def product_outputs(db: Session, org_id: UUID) -> list[dict]:
    """Every finished product of the organisation, one entry per workflow output id.

    A product is a final step's output, or any output that finished-product stock was made from
    (an output can be marked final before the last step, and stock outlives recipe edits).
    Each entry: ``source_output_id`` (str), ``name``, ``workflow``, ``step`` and ``label``; the
    label is the name, or "Workflow – Name" where another product shares the name.
    """
    declared: dict[str, dict] = {}
    finals: list[str] = []
    for process, ordered in _ordered_steps(db, org_id):
        for index, step in enumerate(ordered):
            last = index == len(ordered) - 1
            for output in step.outputs or []:
                if not isinstance(output, dict) or not output.get("id"):
                    continue
                name = str(output.get("name") or "").strip()
                if not name:
                    continue
                output_id = str(output["id"])
                declared.setdefault(output_id, {"name": name, "workflow": process.name, "step": step.name})
                if last and output_id not in finals:
                    finals.append(output_id)
    # Finished stock's outputs, newest lot first, so an output no recipe declares any more can
    # still be named from its own stock. One query, not one per output.
    stock_names: dict[str, tuple[str, str | None]] = {}
    for output_id, name, step_name in (
        db.query(InventoryItem.source_output_id, InventoryItem.name, InventoryItem.source_step_name)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            InventoryItem.source_output_id.isnot(None),
        )
        .order_by(InventoryItem.created_at.desc())
        .all()
    ):
        if (name or "").strip():
            stock_names.setdefault(str(output_id), (name.strip(), step_name))
    entries: list[dict] = []
    for output_id in [*finals, *(h for h in stock_names if h not in finals)]:
        info = declared.get(output_id)
        if info is None:
            name, step_name = stock_names[output_id]
            info = {"name": name, "workflow": None, "step": step_name}
        entries.append({"source_output_id": output_id, **info})
    _label(entries)
    return sorted(entries, key=lambda e: (e["label"].casefold(), e["source_output_id"]))


def _label(entries: list[dict]) -> None:
    by_name: dict[str, list[dict]] = {}
    for entry in entries:
        # nosemgrep: name-keyed-lookup-dict -- groups products only to tell colliding labels apart
        by_name.setdefault(entry["name"].casefold(), []).append(entry)
    for group in by_name.values():
        for entry in group:
            entry["label"] = entry["name"]
            if len(group) > 1:
                where = entry.get("workflow") or entry.get("step") or "Another workflow"
                entry["label"] = f"{where} – {entry['name']}"
        labels: dict[str, list[dict]] = {}
        for entry in group:
            labels.setdefault(entry["label"].casefold(), []).append(entry)
        for same in labels.values():
            if len(same) > 1:
                for position, entry in enumerate(same, start=1):
                    entry["label"] = f"{entry['label']} ({entry.get('step') or 'output'} {position})"


def output_labels(db: Session, org_id: UUID) -> dict[str, str]:
    """``{source_output_id: label}`` for every finished product of the organisation."""
    return {entry["source_output_id"]: entry["label"] for entry in product_outputs(db, org_id)}


def is_product_output(db: Session, org_id: UUID, output_id: UUID) -> bool:
    """True when ``output_id`` is one of this organisation's own workflow outputs or stock outputs."""
    held = (
        db.query(InventoryItem.id)
        .filter(InventoryItem.org_id == org_id, InventoryItem.source_output_id == output_id)
        .first()
    )
    if held is not None:
        return True
    return (
        db.query(Step.id).filter(Step.org_id == org_id, Step.outputs.contains([{"id": str(output_id)}])).first()
        is not None
    )
