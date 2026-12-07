"""Resolve expiry and ready-date rules for lots produced by a workflow step."""

from collections import defaultdict

from app.core.db.models.inventory_item import InventoryItem


def output_definition_for_lot(item: InventoryItem, outputs: list) -> dict | None:
    extra = item.extra_data or {}
    if extra.get("library_stock"):
        return None
    if item.source_output_id:
        output_id = str(item.source_output_id)
        return next((o for o in outputs if isinstance(o, dict) and str(o.get("id")).lower() == output_id), None)

    recorded_output = extra.get("variable_output")
    if isinstance(recorded_output, dict) and "output_id" in recorded_output and recorded_output["output_id"] is None:
        # Completion explicitly recorded that this row had no resolved identity.
        return None

    # Lots predating output identity retain their historical rule when it is unambiguous.
    name = (item.name or "").strip().lower()
    unit = (item.unit or "").strip()
    matches = [
        o
        for o in outputs
        if isinstance(o, dict)
        and (o.get("name") or "").strip().lower() == name
        and (o.get("unit") or "").strip() == unit
    ]
    return matches[0] if len(matches) == 1 else None


def lots_by_output(outputs: list, items: list[InventoryItem]) -> dict[int, list[InventoryItem]]:
    """Index lots by their matched definition's position within this step."""
    positions = {id(output): index for index, output in enumerate(outputs)}
    groups = defaultdict(list)
    for item in items:
        output = output_definition_for_lot(item, outputs)
        if output is not None:
            groups[positions[id(output)]].append(item)
    return groups
