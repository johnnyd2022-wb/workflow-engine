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

from collections.abc import Collection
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


def product_outputs(db: Session, org_id: UUID, *, include: Collection[str] = ()) -> list[dict]:
    """Every finished product of the organisation, one entry per workflow output id.

    A product is a final step's output, an output that finished-product stock was made from,
    or a declared output explicitly requested in `include` by a report with a mapping to it.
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
    for output_id in dict.fromkeys(
        [*finals, *stock_names, *(output_id for output_id in declared if output_id in include)]
    ):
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


def output_labels(db: Session, org_id: UUID, *, include: Collection[str] = ()) -> dict[str, str]:
    """``{source_output_id: label}`` for every finished product of the organisation."""
    return {entry["source_output_id"]: entry["label"] for entry in product_outputs(db, org_id, include=include)}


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


NEEDS_OUTPUT_LABEL = "needs its workflow output"


def mapped_products(db: Session, org_id: UUID, mappings, outputs: list[dict] | None = None) -> dict:
    """``{mapping.id: product}`` for each Xero product mapping, keyed by identity (wb NAMEID-MARGINS).

    A product is ``key`` (the workflow output id as a string, or ``"mapping:<id>"`` for a mapping that
    names no output yet), ``source_output_id`` (str or None), ``needs_output`` and ``label``. Sales are
    totalled per ``key``: two mappings of one output are one product, and two same-named outputs are
    two. A mapping with no output is never merged with another by its name; its label says it needs
    its workflow output. Labels are collision-safe and never show an id. ``outputs`` is
    ``product_outputs(db, org_id)`` when the caller already has it.
    """
    mappings = list(mappings)
    if outputs is not None:
        labels = {entry["source_output_id"]: entry["label"] for entry in outputs}
    else:
        linked = {str(m.biz_e_source_output_id) for m in mappings if m.biz_e_source_output_id}
        labels = output_labels(db, org_id, include=linked) if linked else {}
    return mapping_products(mappings, labels)


def mapping_products(mappings, labels: dict[str, str] | None = None) -> dict:
    """``mapped_products`` from the mappings alone, reading nothing (``labels``: output id -> label).

    For a be-cache computation that mustn't depend on workflows or stock: with no labels, an output
    is labelled by its mapping's name until ``label_outputs`` relabels it live.
    """
    out: dict = {}
    for mapping in mappings:
        name = (mapping.biz_e_product_name or "").strip() or "Unnamed product"
        output_id = mapping.biz_e_source_output_id
        if output_id is not None:
            out[mapping.id] = {
                "key": str(output_id),
                "source_output_id": str(output_id),
                "product_mapping_id": None,
                "needs_output": False,
                "label": (labels or {}).get(str(output_id)) or name,
                # Unlabelled on purpose (no labels given) counts as known: label_outputs names it.
                "_known": labels is None or str(output_id) in labels,
            }
        else:
            out[mapping.id] = {
                "key": f"mapping:{mapping.id}",
                "source_output_id": None,
                "product_mapping_id": str(mapping.id),
                "needs_output": True,
                "label": f"{name} – {NEEDS_OUTPUT_LABEL}",
                "_known": False,
                "_name": name,
                "_pattern": (mapping.xero_description_pattern or "").strip(),
            }
    _separate_labels(out.values())
    for product in out.values():
        for private in ("_known", "_name", "_pattern"):
            product.pop(private, None)
    return out


def _separate_labels(products) -> None:
    """Two different products never share a label (several mappings of one product do)."""

    def collisions():
        keys_by_label: dict[str, dict[str, list[dict]]] = {}
        for product in products:
            # nosemgrep: name-keyed-lookup-dict -- groups labels only to tell colliding ones apart
            keys_by_label.setdefault(product["label"].casefold(), {}).setdefault(product["key"], []).append(product)
        return [group for group in keys_by_label.values() if len(group) > 1]

    for group in collisions():
        for same_key in group.values():
            for product in same_key:
                if product["needs_output"] and product["_pattern"]:
                    product["label"] = f"{product['_name']} (Xero “{product['_pattern']}”) – {NEEDS_OUTPUT_LABEL}"
                elif not product["needs_output"] and not product["_known"]:
                    product["label"] = f"{product['label']} (another workflow)"
    _unique_labels(products, "label")


def _unique_labels(products, field: str) -> None:
    groups: dict[str, dict[str, list[dict]]] = {}
    for product in products:
        # nosemgrep: name-keyed-lookup-dict -- display collisions only
        groups.setdefault(product[field].casefold(), {}).setdefault(product["key"], []).append(product)

    reserved = set(groups)
    for group in groups.values():
        identities = sorted(group.values(), key=lambda rows: (not rows[0]["_known"], rows[0]["key"]))
        position = 2
        for rows in identities[1:]:
            label = rows[0][field]
            while f"{label} ({position})".casefold() in reserved:
                position += 1
            unique = f"{label} ({position})"
            reserved.add(unique.casefold())
            for row in rows:
                row[field] = unique


def label_outputs(db: Session, org_id: UUID, products: list[dict], field: str) -> list[dict]:
    """Copies of ``products`` with ``field`` set to each output's current label, read live.

    A rename shows at once without cached totals depending on workflows or stock.
    """
    linked = {product["source_output_id"] for product in products if product.get("source_output_id")}
    if not linked:
        return products
    labels = output_labels(db, org_id, include=linked)
    copies = [product.copy() for product in products]
    mapped = []
    for index, product in enumerate(copies):
        output_id = product.get("source_output_id")
        mapping_id = product.get("product_mapping_id")
        if not output_id and not mapping_id and not product.get("needs_output"):
            continue
        product["key"] = output_id or f"mapping:{mapping_id or index}"
        product["_known"] = output_id in labels
        if product["_known"]:
            product[field] = labels[output_id]
        mapped.append(product)
    _unique_labels(mapped, field)
    for product in mapped:
        del product["key"], product["_known"]
    return copies
