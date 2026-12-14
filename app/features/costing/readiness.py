"""Cost readiness per product (live-cogs 8.1e-1; spec "8.1e-1 build contract").

A product is a step output definition (`output:<id>`), or a legacy name bucket (`name:<n>`)
for finished lots without one. Its materials come from its latest batch (walked back through
earlier batches, each once) or, with no batch yet, from its process's declared step inputs.
Read-only.
"""

from __future__ import annotations

from collections import defaultdict, deque
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.process import Process
from app.core.db.models.step import Step
from app.features.costing.engine import ACTUAL, ESTIMATED, CostEngine, TooLargeError, normalise, unit_str
from app.features.costing.models import CostFlow
from app.features.costing.service import CostingNotFoundError

FINAL = InventoryType.FINAL_PRODUCT.value


def _uuid(raw) -> UUID | None:
    try:
        return UUID(str(raw))
    except (ValueError, TypeError):
        return None


class _Graph:
    """Everything readiness reads, bulk-loaded once per request: steps by process, produced
    flows (latest batch per product), and the batch graph walked level by level across every
    product at once. Query count is bounded by graph depth, not by the number of products."""

    def __init__(self, db: Session, org_id: UUID):
        self.db, self.org_id = db, org_id
        steps = db.query(Step).join(Process, Process.id == Step.process_id).filter(Process.org_id == org_id).all()
        self.steps_by_process: dict = {}
        for step in steps:
            self.steps_by_process.setdefault(step.process_id, []).append(step)
        for group in self.steps_by_process.values():
            group.sort(key=lambda s: (s.position, str(s.id)))
        self.flows_by_exec: dict = {}
        self.producers: dict = {}  # item id -> execution ids that produced it

    def terminal_steps(self):
        # Terminal = last in position order, as executions are created (execution_repo);
        # ties on position broken by id so the answer is deterministic.
        return [group[-1] for group in self.steps_by_process.values() if group]

    def walk(self, roots) -> None:
        frontier = {r for r in roots if r is not None and r not in self.flows_by_exec}
        while frontier:
            ids = list(frontier)
            for eid in ids:
                self.flows_by_exec[eid] = []
            # nosemgrep: sqlalchemy-query-in-for-loop — one query per level of batch history, for every product at once.
            for flow in self.db.query(CostFlow).filter(CostFlow.org_id == self.org_id, CostFlow.execution_id.in_(ids)):
                self.flows_by_exec[flow.execution_id].append(flow)
            consumed = {
                f.inventory_item_id
                for eid in ids
                for f in self.flows_by_exec[eid]
                if f.direction == "out" and f.inventory_item_id not in self.producers
            }
            for item_id in consumed:
                self.producers[item_id] = set()
            if consumed:
                rows = self.db.query(CostFlow.inventory_item_id, CostFlow.execution_id).filter(
                    CostFlow.org_id == self.org_id,
                    CostFlow.inventory_item_id.in_(consumed),
                    CostFlow.direction == "in",
                    CostFlow.kind.in_(("produced", "reconciled_in")),
                )
                for item_id, eid in rows:
                    self.producers[item_id].add(eid)
            frontier = {
                eid
                for item_id in consumed
                for eid in self.producers[item_id]
                if eid is not None and eid not in self.flows_by_exec
            }


def _products(db: Session, org_id: UUID, graph: _Graph) -> dict[str, dict]:
    products = {}
    for step in graph.terminal_steps():
        for out in step.outputs or []:
            if isinstance(out, dict) and out.get("id") and _uuid(out.get("id")):
                oid = str(out["id"])
                products[f"output:{oid}"] = {"name": str(out.get("name") or "").strip(), "output_id": oid, "step": step}
    finished = (
        db.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == FINAL).all()
    )
    for item in finished:
        if (item.extra_data or {}).get("library_stock"):
            continue
        if item.source_output_id:
            key = f"output:{item.source_output_id}"
            products.setdefault(key, {"name": item.name.strip(), "output_id": str(item.source_output_id), "step": None})
        else:
            norm = normalise(item.name)
            if norm:
                products.setdefault(f"name:{norm}", {"name": item.name.strip(), "name_key": norm, "step": None})
    return products


def _latest_executions(db: Session, org_id: UUID, products: dict) -> dict[str, UUID | None]:
    """Latest produced batch per product, two queries for the whole catalogue."""
    latest_by_output, latest_by_name = {}, {}
    produced = (
        db.query(CostFlow.source_output_id, CostFlow.execution_id, InventoryItem.name)
        .join(
            InventoryItem, (InventoryItem.org_id == CostFlow.org_id) & (InventoryItem.id == CostFlow.inventory_item_id)
        )
        .filter(CostFlow.org_id == org_id, CostFlow.kind == "produced")
        .order_by(CostFlow.created_at.desc(), CostFlow.id.desc())
    )
    for output_id, execution_id, name in produced:
        if output_id is not None:
            latest_by_output.setdefault(str(output_id), execution_id)
        else:  # legacy bucket: produced lots of that name without an output id
            latest_by_name.setdefault(normalise(name), execution_id)
    return {
        key: latest_by_output.get(p["output_id"]) if p.get("output_id") else latest_by_name.get(p["name_key"])
        for key, p in products.items()
    }


def _material_lots(graph: _Graph, execution_id) -> list:
    seen, queue, lots = {execution_id}, deque([execution_id]), {}
    while queue:
        current = queue.popleft()
        flows = graph.flows_by_exec.get(current, [])
        produced_here = {f.inventory_item_id for f in flows if f.direction == "in"}
        for f in flows:
            if f.direction != "out" or f.inventory_item_id in produced_here:
                continue
            upstream = graph.producers.get(f.inventory_item_id) or set()
            if upstream:
                for eid in upstream:
                    if eid not in seen:  # each earlier batch walked once, cycles included
                        seen.add(eid)
                        queue.append(eid)
                continue
            lots[f.inventory_item_id] = True
    return list(lots)


def _lot_rows(lot_ids, engine: CostEngine, cache: dict | None = None, *, raise_when_spent: bool = False) -> list[dict]:
    """The material rows for one product.

    ``cache``: one lot's cost, worked out once for every product that used it. A lot the engine ran
    out of budget on is never put in it: whether a lot fits depends on the budget it was costed
    under, so the next product must find that out for itself.
    ``raise_when_spent``: raise ``TooLargeError`` for such a lot instead of returning it as unknown,
    so the caller can cost this product again on a budget of its own.
    """
    cache = {} if cache is None else cache
    rows = []
    for item_id in lot_ids:
        if item_id not in cache:
            cost = engine.lot(item_id)
            row = {
                "name": cost["name"],
                "inventory_item_id": str(item_id),
                # A finished lot whose only gap is overhead per litre (8.1h) still has every material
                # costed: overheads never make a product "not ready".
                "costed": cost["status"] in (ACTUAL, ESTIMATED)
                or (
                    cost["status"] == "partial"
                    and not cost["missing"]
                    and set(cost["warnings"]) == {"overhead_litres_unknown"}
                ),
                "status": cost["status"],
            }
            if "too_large" in cost["warnings"]:
                if raise_when_spent:
                    raise TooLargeError()
                rows.append(row)  # costed on a budget of its own and still too big: unknown, as its page says
                continue
            cache[item_id] = row
        rows.append(dict(cache[item_id]))
    return sorted(rows, key=lambda r: (r["name"] or "", r["inventory_item_id"]))


def _declared_names(graph: _Graph, step: Step) -> dict[str, str]:
    names = {}
    for s in graph.steps_by_process.get(step.process_id, []):
        for raw in s.inputs or []:
            name = (raw.get("name") if isinstance(raw, dict) else raw) or ""
            if normalise(name):
                names.setdefault(normalise(name), str(name).strip())
    return names


def _declared_rows(names: dict[str, str], engine: CostEngine) -> list[dict]:
    index = engine._material_index()
    rows = []
    for norm, name in names.items():
        try:
            costed = any(
                engine._is_direct(lot) and engine._direct_cost(lot).status == ACTUAL for lot in index.get(norm, [])
            )
        except TooLargeError:
            costed = False  # this material exceeds even the product's own work budget
        rows.append(
            {"name": name, "inventory_item_id": None, "costed": costed, "status": "actual" if costed else "unknown"}
        )
    return sorted(rows, key=lambda r: r["name"])


def _prime_material_history(engine: CostEngine, lot_ids, declared_names) -> None:
    engine.prime(lot_ids)
    # Historical prices can come from other lots of the same material.
    index = engine._material_index()
    names = set(declared_names)
    for lot_id in lot_ids:
        lot = engine._get_lot(lot_id)
        if lot is not None:
            names.add(normalise(lot.name))
    engine.prime({lot.id for name in names for lot in index.get(name, [])})


def _product_engine(engine: CostEngine, lot_ids=(), declared_names=()) -> CostEngine:
    individual = engine.own_budget()
    try:
        _prime_material_history(individual, lot_ids, declared_names)
    except TooLargeError:
        # Keep the loaded rows and let the solver see which prices it can resolve on demand.
        return individual.own_budget()
    return individual


def _details(db: Session, org_id: UUID, keys=None) -> dict[str, dict]:
    graph = _Graph(db, org_id)
    products = _products(db, org_id, graph)
    if keys is not None:
        products = {k: products[k] for k in keys if k in products}
    latest = _latest_executions(db, org_id, products)
    graph.walk(latest.values())
    engine = CostEngine(db, org_id)
    lots_by_key = {key: _material_lots(graph, eid) for key, eid in latest.items() if eid is not None}
    declared = {
        key: _declared_names(graph, p["step"])
        for key, p in products.items()
        if latest.get(key) is None and p.get("step") is not None
    }
    material_lots = {lot for lots in lots_by_key.values() for lot in lots}
    try:
        _prime_material_history(engine, material_lots, {name for names in declared.values() for name in names})
        shared = True
    except TooLargeError:
        shared = False
    lot_rows_cache: dict = {}
    out = {}
    for key, product in products.items():
        execution_id = latest.get(key)
        if execution_id is not None:
            basis, materials = "latest_batch", None
            if shared:
                try:
                    materials = _lot_rows(lots_by_key[key], engine, lot_rows_cache, raise_when_spent=True)
                except TooLargeError:
                    # The shared budget is spent: this product and every later one gets a budget of
                    # its own (over what's loaded), so each reads as its own page does.
                    shared = False
            if materials is None:
                materials = _lot_rows(lots_by_key[key], _product_engine(engine, lots_by_key[key]))
        elif key in declared:
            individual = engine if shared else _product_engine(engine, declared_names=declared[key])
            basis, materials = "declared_inputs", _declared_rows(declared[key], individual)
        else:
            basis, materials = "declared_inputs", []
        out[key] = {
            "key": key,
            "name": product["name"],
            "basis": basis,
            "execution_id": str(execution_id) if execution_id else None,
            "ready": bool(materials) and all(m["costed"] for m in materials),
            "materials": materials,
        }
    _add_unit_costs(db, org_id, out, latest, engine)
    if keys is None:
        _add_averages(db, org_id, out, engine.own_budget())
    return out


def _add_averages(db: Session, org_id: UUID, products: dict, engine: CostEngine) -> None:
    """Cost original output allocations, independent of remaining stock and later lot additions."""
    grouped = defaultdict(lambda: defaultdict(list))
    flows = (
        db.query(CostFlow)
        .filter(
            CostFlow.org_id == org_id,
            CostFlow.kind.in_(("produced", "reconciled_in")),
            CostFlow.source_output_id.isnot(None),
        )
        .order_by(CostFlow.created_at.desc(), CostFlow.id.desc())
    )
    for flow in flows:
        key = f"output:{flow.source_output_id}"
        if key in products:
            grouped[key][flow.execution_id].append(flow)
    shared = True
    try:
        engine.prime({f.inventory_item_id for batches in grouped.values() for batch in batches.values() for f in batch})
    except TooLargeError:
        shared = False
    for key, batches in grouped.items():
        if shared:
            try:
                products[key]["all_time"] = _average(engine, batches)
                continue
            except TooLargeError:
                shared = False
        # Retry this and subsequent products independently, keeping bulk-loaded rows.
        individual = engine.own_budget()
        try:
            individual.prime({f.inventory_item_id for batch in batches.values() for f in batch})
            products[key]["all_time"] = _average(individual, batches)
        except TooLargeError:
            products[key]["all_time"] = {"unavailable": True}


def _average(engine: CostEngine, batches: dict) -> dict:
    amount = quantity = Decimal(0)
    unit = None
    count = costed = 0
    estimated = False
    for execution_id, flows in batches.items():
        info = engine._info(execution_id)
        parts = []
        for flow in flows:
            lot = engine._get_lot(flow.inventory_item_id)
            if lot is not None and (lot.extra_data or {}).get("library_stock"):
                continue
            if lot is not None and not unit:
                unit = lot.unit
            position = info.index.get(flow.execution_step_id) if info else None
            allocation = None
            if position is not None:
                step = engine._solve(("step", execution_id, position))
                allocation = step.alloc.get(flow.id)
            parts.append((allocation, engine._quantity_in(flow, unit)))
        if not parts:
            continue
        count += 1
        # An incomplete split must never contribute just its priced fraction.
        if any(a is None or a.status not in (ACTUAL, ESTIMATED) or not q for a, q in parts):
            continue
        costed += 1
        for allocation, produced in parts:
            amount += allocation.known
            quantity += produced
            estimated |= allocation.status == ESTIMATED
    return {
        "unit_cost": unit_str(amount / quantity) if quantity else None,
        "unit": unit,
        "batches": count,
        "costed": costed,
        "status": (ESTIMATED if estimated else ACTUAL) if quantity else None,
    }


def _add_unit_costs(db: Session, org_id: UUID, out: dict, latest: dict, loaded: CostEngine) -> None:
    """Each ready product's cost per unit from its latest batch, worked out after readiness and on
    an engine of its own: running out of budget here can only leave a figure out, never change
    whether a product is ready. Produced lots and their batches are loaded together."""
    from app.features.costing.models import CostFlow

    wanted = {key: latest[key] for key, row in out.items() if row["ready"] and latest.get(key) is not None}
    if not wanted:
        return
    produced_by_batch: dict = defaultdict(list)
    for execution_id, item_id in (
        db.query(CostFlow.execution_id, CostFlow.inventory_item_id)
        .filter(
            CostFlow.org_id == org_id,
            CostFlow.execution_id.in_(set(wanted.values())),
            CostFlow.direction == "in",
            CostFlow.kind.in_(("produced", "reconciled_in")),
        )
        .all()
    ):
        produced_by_batch[execution_id].append(item_id)
    # What readiness already loaded is reused (no query twice); the work and node budgets are this
    # engine's own, so these figures can't eat into readiness's.
    engine = loaded.own_budget()
    try:
        engine.prime({item_id for ids in produced_by_batch.values() for item_id in ids})
    except TooLargeError:
        return  # too much history to cost them together: the list shows readiness without figures
    shared = True  # until the shared engine's node budget runs out
    for key, execution_id in wanted.items():
        lots = produced_by_batch.get(execution_id, [])
        try:
            try:
                figure = _latest_unit_cost(engine if shared else engine.own_budget(), lots, key)
            except TooLargeError:
                if not shared:
                    raise
                # The shared budget is spent: this product and every later one gets an engine of
                # its own (reusing what's loaded), so each shows what its own page shows.
                shared = False
                figure = _latest_unit_cost(engine.own_budget(), lots, key)
        except TooLargeError:
            figure = {}
        out[key].update(figure)


def _latest_unit_cost(engine: CostEngine, produced_lot_ids, key: str) -> dict:
    """What one unit of the product cost in its latest batch, with that cost's status (a figure
    built on an estimated price is shown as estimated). Matched by the output the product is (its
    stable id), never by name: a renamed output or a co-product must not lend its cost."""
    if not key.startswith("output:"):
        return {}
    output_id = key.split(":", 1)[1]
    for item_id in produced_lot_ids:
        lot = engine._get_lot(item_id)
        if lot is None or str(lot.source_output_id) != output_id:
            continue
        cost = engine._solve(("lot", item_id))  # TooLargeError: the caller retries on its own budget
        if cost.status in (ACTUAL, ESTIMATED) and cost.unit_known is not None:
            return {"unit_cost": unit_str(cost.unit_known), "unit": lot.unit, "unit_cost_status": cost.status}
        return {}
    return {}


def product_detail(db: Session, org_id: UUID, key: str) -> dict:
    found = _details(db, org_id, keys=[key]).get(key)
    if found is None:
        raise CostingNotFoundError("Product not found")
    return found


def list_products(db: Session, org_id: UUID) -> list[dict]:
    out = [
        {
            "key": key,
            "name": detail["name"],
            "ready": detail["ready"],
            "materials_total": len(detail["materials"]),
            "materials_costed": sum(1 for m in detail["materials"] if m["costed"]),
            "all_time": detail.get("all_time"),
            "unit_cost": detail.get("unit_cost"),
            "unit": detail.get("unit"),
            "unit_cost_status": detail.get("unit_cost_status"),
        }
        for key, detail in _details(db, org_id).items()
    ]
    return sorted(out, key=lambda p: (p["name"].casefold(), p["key"]))
