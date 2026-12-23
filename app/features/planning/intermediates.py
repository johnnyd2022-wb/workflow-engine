"""Inputs another workflow makes, in the material check (GL-P07 7.3d, S2S-PLAN-INTERMEDIATES).

A gin batch may need spirit that the business distils in a workflow of its own. The input names that
workflow's output by id, so its supply is, soonest usable first:

- lots of that output on hand, by the same rule as finished stock (``stock.on_hand``: the producer's own,
  not held or expired, from their Ready Date);
- batches of it being made now, or planned, from the day this same check says they can be ready. A planned
  batch short of its own materials, or whose timings aren't known, promises nothing. Nor does a batch
  planned for a contract order: what it makes goes to that order, whoever owns the finished goods.

A batch is checked after the batches that make its inputs, whatever order they start in. Workflows that feed
each other in a circle only get what is on hand: neither can be the other's promise. A lot is held for the
batch like any material. A batch not yet made can't be held, so the start check waits for it to be real.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from app.core.db.models.execution import Execution
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.site import Site
from app.core.utils.unit_conversion import convert_quantity_decimal
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.engine import StockKey, Supply
from app.features.planning.materials import MaterialSource, MaterialSupply, assess_materials
from app.features.planning.models import PlanningDemand
from app.features.planning.stock import LIVE_EXECUTION, on_hand

MADE, BATCH = "output:", "batch:"


@dataclass
class MadeInputs:
    """What the batches in one check need from other workflows, and what there is of it."""

    needs: dict[str, dict[StockKey, UUID]] = field(default_factory=dict)  # batch id -> key -> output
    supplies: dict[str, MaterialSupply] = field(default_factory=dict)  # on hand and already being made
    facts: dict[str, dict] = field(default_factory=dict)  # the lots, as the check records what it saw
    notes: dict[StockKey, list[str]] = field(default_factory=dict)
    circular: set[UUID] = field(default_factory=set)
    # (batch id, key) -> what a blocked batch still lacks once everything on its way is counted
    lacking: dict[tuple[str, StockKey], Decimal] = field(default_factory=dict)
    makers: dict[str, PlanningBatch] = field(default_factory=dict)  # supply id -> the batch making it
    contract_demands: set[UUID] = field(default_factory=set)  # their batches are never offered to another


def is_batch(supply_id) -> bool:
    return str(supply_id).startswith(BATCH)


def made_key(output_id, unit, site_id) -> StockKey:
    return StockKey(f"{MADE}{output_id}", unit, str(site_id) if site_id else None)


def circular_outputs(uses: dict[UUID, set[UUID]], made_by: dict[UUID, UUID]) -> set[UUID]:
    """Outputs whose own workflow needs, directly or through others, something made from them."""
    looped = set()
    for output, process in made_by.items():
        seen, queue = set(), [process]
        while queue:
            for maker in uses.get(queue.pop(), ()):
                if maker == process:
                    looped.add(output)
                if maker not in seen:
                    seen.add(maker)
                    queue.append(maker)
    return looped


def gather(db, org_id: UUID, batches, needs, uses, made_by, *, today: date) -> MadeInputs:
    """``needs``: batch id -> {key: output}. ``uses``: workflow -> the workflows that make its inputs.
    ``made_by``: output -> the workflow that makes it."""
    found = MadeInputs(needs=needs, circular=circular_outputs(uses, made_by))
    keys = {key: output for wanted in needs.values() for key, output in wanted.items()}
    if not keys:
        return found
    sites = {str(site.id): site for site in db.query(Site).filter(Site.org_id == org_id).all()}
    for key, output in sorted(
        keys.items(), key=lambda entry: (entry[0].product_id, entry[0].unit, str(entry[0].site_id))
    ):
        lots, notes = on_hand(db, org_id, output, key.unit, sites.get(key.site_id), None, today=today)
        found.notes[key] = notes
        for lot in lots:
            identity = lot.supply_id.removeprefix("lot:")
            found.supplies.setdefault(
                identity,
                MaterialSupply(str(org_id), replace(lot, supply_id=identity, key=key), MaterialSource.ON_HAND),
            )
    items = db.query(InventoryItem).filter(
        InventoryItem.org_id == org_id, InventoryItem.id.in_([UUID(identity) for identity in found.supplies])
    )
    for item in items.all():
        supply = found.supplies[str(item.id)].supply
        found.facts[str(item.id)] = {
            "id": str(item.id),
            "name": item.name,
            "unit": item.unit,
            "site_id": str(item.site_id) if item.site_id else None,
            "owner_known": True,
            "owner_id": None,
            "on_hand_quantity": str(item.quantity),
            "available_quantity": str(convert_quantity_decimal(supply.quantity, supply.key.unit, item.unit)),
            "ready_date": supply.ready_date.isoformat(),
            "expiry_date": item.expiry_date.isoformat() if item.expiry_date else None,
            "reasons": [],
        }
    found.contract_demands = {
        row.id
        for row in db.query(PlanningDemand.id).filter(
            PlanningDemand.org_id == org_id,
            PlanningDemand.source == "contract",
            PlanningDemand.source_output_id.in_(set(keys.values())),
        )
    }
    _being_made(db, org_id, keys, found, today=today)
    return found


def _being_made(db, org_id, keys, found, *, today):
    """Started batches whose output isn't in stock yet."""
    rows = (
        db.query(PlanningBatch)
        .join(Execution, (Execution.org_id == PlanningBatch.org_id) & (Execution.id == PlanningBatch.execution_id))
        .filter(
            PlanningBatch.org_id == org_id,
            PlanningBatch.status == "started",
            PlanningBatch.source_output_id.in_(set(keys.values()) - found.circular),
            Execution.status.in_(LIVE_EXECUTION),
        )
        .order_by(PlanningBatch.proposed_start_date, PlanningBatch.id)
        .all()
    )
    in_stock = {
        (row.source_execution_id, row.source_output_id)
        for row in db.query(InventoryItem.source_execution_id, InventoryItem.source_output_id)
        .filter(
            InventoryItem.org_id == org_id, InventoryItem.source_execution_id.in_([row.execution_id for row in rows])
        )
        .all()
    }
    for batch in rows:
        if (batch.execution_id, batch.source_output_id) not in in_stock and not batch.snapshot["readiness_reasons"]:
            ready = batch.proposed_start_date + timedelta(days=batch.snapshot["elapsed_days"])
            _offer(org_id, keys, found, found.supplies, batch, max(ready, today))


def _offer(org_id, keys, found, supplies, batch, ready):
    """What ``batch`` will make becomes supply from the day it is ready, unless it's for a contract order."""
    if batch.demand_id in found.contract_demands:
        return
    site = str(batch.site_id) if batch.site_id else None
    for key, output in keys.items():
        if output != batch.source_output_id or key.site_id != site:
            continue
        try:
            quantity = convert_quantity_decimal(batch.quantity, batch.unit, key.unit)
        except (TypeError, ValueError):
            continue
        use_by = batch.snapshot.get("use_by_date")
        expiry = None
        if use_by:
            made_later = ready - (batch.proposed_start_date + timedelta(days=batch.snapshot["elapsed_days"]))
            expiry = date.fromisoformat(use_by) + max(made_later, timedelta(0))
            if expiry < ready:
                continue
        identity = f"{BATCH}{batch.id}"
        if identity in supplies:
            continue
        supplies[identity] = MaterialSupply(
            str(org_id), Supply(identity, key, quantity, ready, expiry), MaterialSource.SCHEDULED_PRODUCTION
        )
        found.makers[identity] = batch


def _order(engine_batches, by_id, found):
    """The caller's order, with each batch moved after the ones that make its inputs."""
    makers: dict[tuple, list] = {}
    for row in engine_batches:
        batch = by_id[row.demand_id]
        makers.setdefault((batch.source_output_id, row.key.site_id), []).append(row)
    feeds = {
        row.demand_id: [
            maker
            for key, output in found.needs.get(row.demand_id, {}).items()
            if output not in found.circular
            for maker in makers.get((output, key.site_id), ())
        ]
        for row in engine_batches
    }
    ordered, seen = [], set()
    for first in engine_batches:
        stack = [(first, False)]
        while stack:
            row, fed = stack.pop()
            if fed:
                ordered.append(row)
            elif row.demand_id not in seen:
                seen.add(row.demand_id)
                stack.append((row, True))
                stack.extend((maker, False) for maker in reversed(feeds[row.demand_id]) if maker.demand_id not in seen)
    return ordered, feeds


def assess_in_order(engine_batches, batches, recipes, supplies, found: MadeInputs, *, org_id, today):
    """``assess_materials`` over every batch, with what earlier ones will make offered to later ones.
    Results come back in the caller's order. With nothing made by another workflow it is that one call."""
    if not found.needs:
        return assess_materials(engine_batches, recipes, tuple(supplies.values()), org_id=org_id, today=today)
    by_id = {str(batch.id): batch for batch in batches}
    keys = {key: output for wanted in found.needs.values() for key, output in wanted.items()}
    stock = {**supplies, **found.supplies}
    ordered, feeds = _order(engine_batches, by_id, found)
    results = {}
    group = []

    def check():
        ids = {row.demand_id for row in group}
        done = assess_materials(
            tuple(group),
            tuple(recipe for recipe in recipes if recipe.workflow_id in ids),
            tuple(stock.values()),
            org_id=org_id,
            today=today,
        )
        for left in done.balances:
            supply = replace(left.supply.supply, quantity=left.quantity)
            stock[supply.supply_id] = replace(left.supply, supply=supply)
        for result in done.batches:
            results[result.demand_id] = result
            for short in result.shortages_at_start:
                if short.key in keys:
                    coming = sum(
                        row.supply.quantity
                        for row in stock.values()
                        if row.supply.key == short.key and row.supply.ready_date > result.checked_start_date
                    )
                    found.lacking[(result.demand_id, short.key)] = max(short.quantity - coming, Decimal(0))
            batch = by_id[result.demand_id]
            if (
                result.forecast_ready_date is not None
                and batch.source_output_id not in found.circular
                and not batch.snapshot["readiness_reasons"]
            ):
                _offer(org_id, keys, found, stock, batch, result.forecast_ready_date)
        group.clear()

    for row in ordered:
        waiting_on = {maker.demand_id for maker in feeds[row.demand_id]}
        if waiting_on & {other.demand_id for other in group}:
            check()
        group.append(row)
    check()
    return SimpleNamespace(batches=tuple(results[row.demand_id] for row in engine_batches))
