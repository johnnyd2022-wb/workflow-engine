"""How much of something the business has: four named rules, each a subset of the one before.

- ``recorded``: every lot with a quantity, wherever it is and whoever owns it. For listing rows.
- ``on_hand``: physically here and the owner's: not in a stocktake write-off place.
- ``usable``: can go into production or a sale: also not held, not expired, ready, and less what
  an unfinished step has already recorded using.
- ``sellable``: usable finished products, less library stock and what planned batches hold.

Callers ask by name and send ``describe(...)`` with the figure, so a reader can see why two pages
differ. A caller that still counts something its rule leaves out says so with ``still_counting``,
which its description repeats: those are open business decisions (WB STOCK-ON-HAND-RULES, D1 to
D12), so don't add or remove one to make two figures agree.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import or_

from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.utils.unit_conversion import convert_quantity_decimal

RECORDED, ON_HAND, USABLE, SELLABLE = RULES = ("recorded", "on_hand", "usable", "sellable")

DESCRIPTIONS = {
    RECORDED: "Every lot recorded with a quantity, including held, expired, written-off and customer-owned stock.",
    ON_HAND: "Stock that is physically here and belongs to the owner asked about, including held and expired lots.",
    USABLE: (
        "Stock on hand that can be used: not held, expired or in transit, counted from its Ready Date, "
        "less inputs already recorded on unfinished steps."
    ),
    SELLABLE: "Usable finished products, less library stock and what planned batches hold.",
}

# What a caller may still count although its rule leaves it out.
WRITE_OFF_PLACES = "write_off_places"
PLANNED_BATCHES = "planned_batches"
EXCEPTIONS = {
    WRITE_OFF_PLACES: "Still counts stock in a stocktake write-off place.",
    PLANNED_BATCHES: "Still counts stock held for planned batches.",
}

HOLD_FLAGS = ("on_hold", "quarantined", "in_transit")


@dataclass(frozen=True)
class LotStock:
    """What one lot contributes, in the unit asked for."""

    item: InventoryItem
    quantity: Decimal
    ready_at: datetime | None  # None: usable now
    ready_known: bool  # False: its product has a ready-date rule but this lot's date isn't known


def describe(rule: str, *, still_counting=()) -> dict:
    """The ``stock_rule`` a response sends with a stock figure."""
    return {
        "id": rule,
        "description": " ".join([DESCRIPTIONS[rule], *(EXCEPTIONS[key] for key in still_counting)]),
    }


def at_site(column, site):
    """A single-site business keeps NULL sites; with sites on, default-site rows were backfilled,
    but a NULL row is still treated as the default site's rather than dropped."""
    if site is None:
        return column.is_(None)
    if site.is_default:
        return or_(column == site.id, column.is_(None))
    return column == site.id


def flagged(item) -> bool:
    """Held, in transit or marked as a customer's in ``extra_data`` (from before lot_holds and
    contract_customer_id). Data that can't be read counts as held."""
    extra = item.extra_data
    if extra is None:
        return False
    if not isinstance(extra, dict):
        return True
    return any(extra.get(flag) for flag in HOLD_FLAGS) or "contract_customer_id" in extra


def pending_inputs(db, org_id: UUID, lot_ids) -> dict:
    """Stock recorded as an input on an execution step that hasn't completed: it's spoken for,
    though it only leaves inventory when the step completes."""
    held = {}
    if not lot_ids:
        return held
    wanted = {str(identity) for identity in lot_ids}
    steps = (
        db.query(ExecutionStep.actual_inputs)
        .filter(
            ExecutionStep.org_id == org_id,
            ExecutionStep.actual_inputs.isnot(None),
            ExecutionStep.status.notin_(
                (ExecutionStepStatus.COMPLETED, ExecutionStepStatus.SKIPPED, ExecutionStepStatus.FAILED)
            ),
        )
        .all()
    )
    for (inputs,) in steps:
        for entry in inputs if isinstance(inputs, list) else []:
            if not isinstance(entry, dict) or str(entry.get("inventory_item_id")) not in wanted:
                continue
            try:
                quantity = Decimal(str(entry.get("quantity")))
            except (InvalidOperation, ValueError):
                quantity = None
            held.setdefault(str(entry["inventory_item_id"]), []).append((quantity, entry.get("unit")))
    return held


def ready_dates(db, org_id: UUID, items) -> dict:
    """{lot id: (ready instant or None (usable now), known)}."""
    from sqlalchemy.orm import joinedload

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
    return {
        item.id: resolve_lot_ready_instant(db, item, execution_step=steps.get(item.source_execution_step_id))
        for item in items
    }


def _lots(db, org_id, rule, filters, as_of, owner_id, still_counting, order_goods):
    query = db.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.quantity > 0, *filters)
    if rule == RECORDED:
        return query.order_by(InventoryItem.id).all()

    from app.core.db.repositories.inventory_repo import (
        physical_stock_predicate,
        producer_goods_predicate,
    )
    from app.core.services.lot_holds import held_lot_ids_subquery

    if order_goods:
        owned = InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value
    elif owner_id is not None:
        owned = InventoryItem.contract_customer_id == owner_id
    else:
        owned = producer_goods_predicate()
    query = query.filter(owned)
    if WRITE_OFF_PLACES not in still_counting:
        query = query.filter(physical_stock_predicate())
    if rule == ON_HAND:
        return query.order_by(InventoryItem.id).all()

    query = query.filter(InventoryItem.id.notin_(held_lot_ids_subquery(org_id)))
    if rule == SELLABLE:
        query = query.filter(InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value)
    return [
        item
        for item in query.order_by(InventoryItem.id).all()
        if not flagged(item)
        and (item.expiry_date is None or item.expiry_date >= as_of)
        and not (rule == SELLABLE and (item.extra_data or {}).get("library_stock"))
    ]


def lots(
    db,
    org_id: UUID,
    rule: str,
    *filters,
    unit: str | Callable[[InventoryItem], str],
    as_of: date,
    owner_id: UUID | None = None,
    ready_by: datetime | None = None,
    still_counting=(),
    order_goods: bool = False,
    leave_out: Callable[[InventoryItem], bool] | None = None,
) -> tuple[list[LotStock], list[str]]:
    """(what each lot contributes, reasons). ``filters`` say which product and site.

    ``owner_id`` is a contract customer; None is the producer. ``order_goods`` asks instead for finished
    goods whoever owns them, for contract orders; ``filters`` must say which. ``as_of`` is the day expiry is judged
    against. For usable and sellable, ``ready_by`` leaves out a lot not ready by that moment; without
    it every lot is returned with its ``ready_at``, for a caller that plans ahead. A lot in a unit that
    can't be converted is left out, with a reason; one ``leave_out`` picks is dropped without."""
    if rule not in RULES:
        raise ValueError(f"unknown stock rule: {rule}")
    items = _lots(db, org_id, rule, filters, as_of, owner_id, still_counting, order_goods)
    if leave_out is not None:
        items = [item for item in items if not leave_out(item)]
    spoken_for, ready_at = {}, {}
    if rule in (USABLE, SELLABLE):
        ids = [item.id for item in items]
        spoken_for = pending_inputs(db, org_id, ids)
        ready_at = ready_dates(db, org_id, items)
        if rule == SELLABLE and PLANNED_BATCHES not in still_counting:
            from app.features.planning.material_adapter import commitments_for_items

            for lot_id, held in commitments_for_items(db, org_id, ids).items():
                spoken_for.setdefault(lot_id, []).extend((row["quantity"], row["unit"]) for row in held)
    found, reasons = [], []
    for item in items:
        ready, known = ready_at.get(item.id, (None, True))
        if ready_by is not None and ready is not None and ready > ready_by:
            continue
        wanted = unit if isinstance(unit, str) else unit(item)
        try:
            quantity = convert_quantity_decimal(Decimal(item.quantity), item.unit, wanted)
            for used, used_unit in spoken_for.get(str(item.id), ()):
                quantity -= convert_quantity_decimal(Decimal(str(used)), used_unit, wanted)
        except (TypeError, ValueError, InvalidOperation):
            reasons.append(f"{item.name} is recorded in {item.unit}, which can't be counted as {wanted}")
            continue
        if quantity > 0:
            found.append(LotStock(item, quantity, ready, known))
    return found, reasons
