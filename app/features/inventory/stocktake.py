"""Stocktakes: count reality and resolve every difference (plan item 2.6).

Customs requires at least an annual stocktake of a licensed (Customs-controlled) area;
discrepancies must be investigated and resolved, and a confirmed unexplained loss is
dutiable and must be reported. This module runs the count and turns each difference into
ordinary dated stock operations, so the excise figures (plan 2.1) follow automatically:

Counted less than expected:
- found_elsewhere: move the stock to where it is. Outside the licensed area, that's a
  removal on the date it left (carried into the current draft if that period is lodged).
- removed_unrecorded (tasting, samples, gift, missed sale): moved to the system place
  "Removed without a sale record" (outside the licensed area), so it's a dutiable removal.
  System places are found by ``StockLocation.system_kind``, never by name: a person's own place
  with the same name never receives written-off stock, and renaming a system place keeps it.
- broken (damaged, faulty): recorded as wastage and flagged so the owner can claim
  remission (pre-authorised licensees in the entry, otherwise form NZCS 277).
- investigating: held open (default 14 days) with no stock change; the line can be
  recounted.
- unexplained_loss: moved to the system place "Unaccounted loss" (outside): dutiable, and
  flagged to advise Customs.

Counted more than expected:
- returned: moved back from the place it was (e.g. a rep's car); excise lists it as a
  return, a possible credit to raise with Customs, never claimed automatically. The lot it
  came back from is one joined to the counted lot by recorded moves (``StockTransfer``),
  never one that merely shares its name and batch.
- removal_not_happened: added back, flagged as a correction to raise with Customs.
- under_recorded: added back (production was under-recorded).
- unexplained_gain: added back and flagged for review.

With several sites on, a write-off (removed_unrecorded, unexplained_loss) needs no dispatch and
receipt, since nothing travels. It goes to the site's own system place, is dated the day of the
count unless a date is given, and that date must fall under the licence the stock was counted
under, so the loss is on that licence's entry. Stock found in an unlicensed area has really
moved, so that still needs a recorded dispatch.

With several sites on, each stocktake counts one site: it only expects, resolves and finishes that
site's stock, so two sites can count at once, and each has its own due date and reconciliation.

Someone whose role is limited to some sites counts only at those (``site_counting.py``).

Customs' published guidance doesn't cover surpluses; the plan records that their
treatment should be confirmed with Customs. Bulk liquid can have a measurement tolerance
(``stocktake_bulk_tolerance_percent``); counted goods never do.

The expected quantity is taken when each line is counted, not when the stocktake starts,
so sales made during a count don't show up as variances.

Wastage recorded on a lot after it was counted may be the very shortage the count found, or a new
loss. Resolving that line shows it and asks which: the same means counting again, and a separate loss is
remembered on the resolution (``different_wastage_ids``).

Kept in its own blueprint so backend.py doesn't grow.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID

from flask import Blueprint, Response, g, jsonify, render_template, request
from pydantic import Field, StringConstraints
from sqlalchemy import and_, exists, func, or_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.execution import Execution
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.inventory_movement import InventoryMovement, InventoryMovementType
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process
from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockTransfer
from app.core.db.models.stock_location import STOCKTAKE_LOSS, STOCKTAKE_REMOVED, StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from app.core.db.models.user import User
from app.core.db.repositories.inventory_repo import InventoryRepository, linked_stock_lots, physical_stock_predicate
from app.core.db.repositories.wastage_repo import WastageRepository
from app.core.db.site_guard import SiteScopeError
from app.core.db.site_operations import resolve_site
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.core.security.permissions import requires_auth
from app.core.security.staff_site_scope import selected_scope
from app.core.services.product_identity import output_labels
from app.core.utils.inventory_quantity import coerce_stored_quantity
from app.core.utils.log_action import log_action
from app.core.utils.unit_conversion import is_count_unit, normalize_unit, whole_count_error
from app.features.compliant.platform import stock_measures
from app.features.compliant.platform.licensed_areas import licensed_map, register_decides, same_licence
from app.features.inventory.inventory_payloads import OptionalId, PositiveQuantity, Quantity
from app.features.inventory.site_counting import check_reasons, locked_own_count, own_count, with_own_places
from app.features.inventory.site_recording import chosen_site, every_site_still
from app.features.inventory.stock_locations import MAIN_PLACE, place_labels
from app.utils.request_validation import InvalidInputError, JsonInput, read_json

stocktake_bp = Blueprint("stocktake", __name__, template_folder="frontend/templates")

SHORTFALL_REASONS = ("found_elsewhere", "removed_unrecorded", "broken", "investigating", "unexplained_loss")
SURPLUS_REASONS = ("returned", "removal_not_happened", "under_recorded", "unexplained_gain")
REMOVED_PLACE = "Removed without a sale record"
LOSS_PLACE = "Unaccounted loss"
# reason -> (the system place's kind, the name it is created with). The name is only a label.
SYSTEM_PLACES = {
    "removed_unrecorded": (STOCKTAKE_REMOVED, REMOVED_PLACE),
    "unexplained_loss": (STOCKTAKE_LOSS, LOSS_PLACE),
}
INVESTIGATE_DAYS = 14
DEFAULT_BULK_TOLERANCE_PERCENT = Decimal("0.5")
FREQUENCY_MONTHS = {"monthly": 1, "quarterly": 3, "six_monthly": 6, "annual": 12}
_COUNTED_TYPES = (InventoryType.FINAL_PRODUCT.value, InventoryType.WORK_IN_PROGRESS.value)
_MAIN = MAIN_PLACE
MAIN_AREA = "Main area"  # stock at a site that isn't in a named area


class StartStocktakeInput(JsonInput):
    counted_on: date | Literal[""] | None = None
    kind: Literal["scheduled", "customs_visit", ""] = "scheduled"
    location_id: OptionalId = None
    site_id: OptionalId = None


class CountStockInput(JsonInput):
    counted: Quantity


class StocktakeReason(JsonInput):
    reason: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    quantity: PositiveQuantity
    occurred_on: date | Literal[""] | None = None
    location_id: OptionalId = None
    note: Annotated[str, StringConstraints(max_length=500, pattern=r"^[^\x00]*$")] | None = None


class ResolveStockInput(JsonInput):
    reasons: Annotated[list[StocktakeReason], Field(min_length=1, max_length=100)]
    # The wastage the person was shown and said was a separate loss.
    different_wastage_ids: Annotated[list[UUID], Field(max_length=1000)] = []
    # Which count of the line these answers are for (the line's own ``count_ref``).
    count_ref: Annotated[str, StringConstraints(max_length=20)] | None = None


class WastageSinceCountError(ValueError):
    """Wastage was recorded after the count, and nobody has said whether it is the shortage being resolved."""

    def __init__(self, message: str, wastage: list[dict]):
        super().__init__(message)
        self.wastage = wastage


class StocktakeSettingsInput(JsonInput):
    frequency: Literal["monthly", "quarterly", "six_monthly", "annual"] = "annual"
    bulk_tolerance_percent: Annotated[Decimal, Field(ge=0, le=5, decimal_places=4)] = DEFAULT_BULK_TOLERANCE_PERCENT


def _d(value) -> Decimal:
    return Decimal(str(value))


def _s(value) -> str:
    return f"{_d(value).normalize():f}"


def _batch(item: InventoryItem):
    return item.supplier_batch_number or (item.extra_data or {}).get("batch_number")


def _measure(session, org_id: UUID, pairs: list, on: date) -> list[dict]:
    """What an installed compliance module measures on this stock (blank when none)."""
    return stock_measures.measure(session, org_id, pairs, on)


def _locations(session, org_id: UUID) -> dict:
    return {loc.id: loc for loc in session.query(StockLocation).filter(StockLocation.org_id == org_id)}


def _site_list(session, org_id: UUID) -> list[Site]:
    """The organisation's sites, default first; empty while multiple sites are off."""
    if not session.query(Organisation.multiple_sites_enabled).filter(Organisation.id == org_id).scalar():
        return []
    return session.query(Site).filter(Site.org_id == org_id).order_by(Site.is_default.desc(), Site.name).all()


class _Places:
    """What to call the place a lot is in, and whether it is inside the controlled area.

    With sites on, a lot in no named area is in its site's main area, and the compliance module's
    register (when it has one) decides what is inside on ``on``, not each area's own flag.
    ``name_site`` puts the site first, for a list that mixes sites.
    """

    def __init__(self, session, org_id: UUID, sites: list[Site], on: date, *, name_site: bool = True, only_sites=None):
        # Labels tell places apart, so with ``only_sites`` a place elsewhere mustn't have a say in them.
        self.locations = {
            loc_id: loc
            for loc_id, loc in _locations(session, org_id).items()
            if only_sites is None or loc.site_id in only_sites
        }
        self.labels = place_labels(session, org_id, self.locations)
        self.sites = {site.id: site for site in sites}
        self.name_site = name_site
        areas = list(self.locations.values())
        self.register = licensed_map(session, org_id, sites, areas, on) if sites else None

    def inside(self, site_id, location_id) -> bool:
        loc = self.locations.get(location_id)
        if loc is not None and loc.system_kind:
            return False
        if self.register:
            known = self.register["areas"] if loc else self.register["sites"]
            return bool(known.get(str(loc.id if loc else site_id)))
        return True if loc is None else bool(loc.inside_licensed_area)

    def name(self, site_id, location_id) -> str:
        loc, site = self.locations.get(location_id), self.sites.get(site_id)
        if site is None:
            return self.labels[loc.id] if loc else _MAIN
        area = loc.name.strip() if loc else MAIN_AREA
        return f"{site.name} · {area}" if self.name_site else area


# --- stock position ------------------------------------------------------------------------


def stock_position(session, org_id: UUID, today: date, only_sites=None) -> dict:
    """Finished goods and work in progress by place and batch, e.g. for a regulator's visit.

    With ``only_sites``, the stock at those sites, without the workflow that made it or what the
    business has declared: both are about the whole business."""
    sites = _site_list(session, org_id)
    where = _Places(session, org_id, sites, today, only_sites=only_sites)
    items = (
        session.query(InventoryItem)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type.in_(_COUNTED_TYPES),
            InventoryItem.quantity > 0,
            *(() if only_sites is None else (InventoryItem.site_id.in_(only_sites),)),
        )
        .order_by(InventoryItem.name.asc(), InventoryItem.supplier_batch_number.asc())
        .all()
    )
    made_by = items if only_sites is None else []
    batch_ids = {i.source_execution_id for i in made_by if i.source_execution_id}
    step_ids = {i.source_execution_step_id for i in made_by if i.source_execution_step_id and not i.source_execution_id}
    batch_by_step = (
        dict(
            session.query(ExecutionStep.id, ExecutionStep.execution_id)
            .filter(ExecutionStep.org_id == org_id, ExecutionStep.id.in_(step_ids))
            .all()
        )
        if step_ids
        else {}
    )
    batch_ids.update(batch_by_step.values())
    workflows = (
        {
            execution_id: (process_id, process_name)
            for execution_id, process_id, process_name in session.query(Execution.id, Process.id, Process.name)
            .join(Process, and_(Process.id == Execution.process_id, Process.org_id == org_id))
            .filter(Execution.org_id == org_id, Execution.id.in_(batch_ids))
        }
        if batch_ids
        else {}
    )
    measures = _measure(session, org_id, [(i, i.quantity) for i in items], today)
    places: dict = {}
    for item, m in zip(items, measures, strict=True):
        loc = where.locations.get(item.location_id)
        site = where.sites.get(item.site_id)
        place = places.setdefault(
            (site.id if site else None, item.location_id),
            {
                "location_id": str(item.location_id) if item.location_id else None,
                "site_id": str(site.id) if site else None,
                "name": where.name(item.site_id, item.location_id),
                "inside_licensed_area": where.inside(item.site_id, item.location_id),
                # Stock that has gone (the stocktake's write-off places): not somewhere stock sits.
                "system_place": bool(loc is not None and loc.system_kind),
                "lots": [],
                "total_measure": Decimal("0"),
            },
        )
        process_id, workflow = workflows.get(
            item.source_execution_id or batch_by_step.get(item.source_execution_step_id), (None, None)
        )
        place["lots"].append(
            {
                "id": str(item.id),
                "name": item.name,
                "batch": _batch(item),
                "process_id": str(process_id) if process_id else None,
                "process_name": workflow,
                "source_output_id": str(item.source_output_id) if item.source_output_id else None,
                "stage": "In progress" if item.inventory_type == InventoryType.WORK_IN_PROGRESS.value else "Finished",
                "quantity": _s(item.quantity),
                "unit": item.unit,
                "measure": m["measure"],
                "detail": m["detail"],
            }
        )
        if m["measure"] is not None:
            place["total_measure"] += _d(m["measure"])
    site_order = {str(site.id): n for n, site in enumerate(sites)}
    ordered = sorted(
        places.values(),
        key=lambda p: (
            site_order.get(p["site_id"], -1),
            p["location_id"] is not None,
            not p["inside_licensed_area"],
            p["name"].lower(),
        ),
    )
    for place in ordered:
        place["total_measure"] = _s(place["total_measure"])
    return {
        "as_at": today.isoformat(),
        "labels": stock_measures.labels(session, org_id),
        "places": ordered,
        "declared": stock_measures.declared_periods(session, org_id) if only_sites is None else None,
    }


def _cell(value) -> str:
    value = "" if value is None else str(value)
    return "'" + value if value and value[0] in ("=", "+", "-", "@", "\t", "\r") else value


def position_csv(position: dict) -> str:
    labels = position["labels"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"Stock position as at {position['as_at']}"])
    header = ["Place", "Controlled area", "Stage", "Product", "Batch", "Quantity", "Unit"]
    if labels:
        header += ["Detail", labels["measure"]]
    w.writerow(header)
    for place in position["places"]:
        if place["system_place"]:
            continue
        for lot in place["lots"]:
            row = [
                _cell(place["name"]),
                "yes" if place["inside_licensed_area"] else "no",
                lot["stage"],
                _cell(lot["name"]),
                _cell(lot["batch"]),
                lot["quantity"],
                lot["unit"],
            ]
            if labels:
                row += [lot["detail"] or "", lot["measure"] or ""]
            w.writerow(row)
    if labels and position["declared"] is not None:
        w.writerow([])
        w.writerow([labels["declared_long"][:1].upper() + labels["declared_long"][1:]])
        w.writerow(["Period start", "Period end", "Declared on", "Reference", labels["measure"], labels["cost"], "Nil"])
        for x in position["declared"]:
            w.writerow(
                [
                    x["period_start"],
                    x["period_end"],
                    x["declared_on"],
                    _cell(x["reference"]),
                    x["measure"],
                    x["cost"],
                    "yes" if x["nil"] else "no",
                ]
            )
    return buf.getvalue()


# --- counting and resolving ----------------------------------------------------------------


def start_stocktake(
    session, org_id: UUID, counted_on: date, kind: str, location_id, user_id, site_id=None
) -> Stocktake:
    """Start a count of everything on hand. With several sites on it counts one site, the default
    one unless another is given, so each site is counted, resolved and finished on its own."""
    if kind not in ("scheduled", "customs_visit"):
        raise ValueError("kind must be scheduled or customs_visit")
    site_id = resolve_site(session, org_id, site_id)
    query = session.query(InventoryItem).filter(
        InventoryItem.org_id == org_id,
        InventoryItem.inventory_type.in_(_COUNTED_TYPES),
        InventoryItem.quantity > 0,
        physical_stock_predicate(),
    )
    if site_id is not None:
        query = query.filter(InventoryItem.site_id == site_id)
    if location_id is not None:
        query = query.filter(InventoryItem.location_id == location_id)
    items = query.all()
    if not items:
        raise ValueError("There's no finished or in-progress stock to count here")
    stocktake = Stocktake(org_id=org_id, site_id=site_id, counted_on=counted_on, kind=kind, created_by_user_id=user_id)
    session.add(stocktake)
    session.flush()
    session.add_all(
        [
            StocktakeLine(
                org_id=org_id,
                stocktake_id=stocktake.id,
                inventory_item_id=item.id,
                expected_quantity=item.quantity,
                unit=item.unit,
            )
            for item in items
        ]
    )
    session.flush()
    return stocktake


def _tolerance(unit: str, settings: dict | None) -> Decimal:
    if is_count_unit(unit):
        return Decimal("0")
    try:
        value = Decimal(str((settings or {}).get("stocktake_bulk_tolerance_percent", DEFAULT_BULK_TOLERANCE_PERCENT)))
    except InvalidOperation:
        return DEFAULT_BULK_TOLERANCE_PERCENT
    return value if value.is_finite() and value >= 0 else DEFAULT_BULK_TOLERANCE_PERCENT


def _lock_count(session, org_id: UUID, stocktake_id: UUID, *, finishing: bool = False) -> Stocktake | None:
    """The count as it is now, held steady. Counting shares it, so people can count different lines at once;
    finishing takes it alone.

    Locks go in one order everywhere: organisation, count, line, then stock. Moving stock locks the organisation
    too, so it has to be locked here first or a request could wait on one that is waiting on it.
    """
    session.query(Organisation.id).filter(Organisation.id == org_id).with_for_update(read=True).one()
    return (
        session.query(Stocktake)
        .filter(Stocktake.org_id == org_id, Stocktake.id == stocktake_id)
        .populate_existing()
        .with_for_update(read=not finishing)
        .one_or_none()
    )


def _lock_line(session, org_id: UUID, line: StocktakeLine) -> tuple[Stocktake, StocktakeLine]:
    """The line and its count as they are now, so a second request sees what the first one did."""
    count = _lock_count(session, org_id, line.stocktake_id)
    if count is None:
        raise ValueError("Stocktake not found")
    current = (
        session.query(StocktakeLine)
        .filter(StocktakeLine.org_id == org_id, StocktakeLine.stocktake_id == count.id, StocktakeLine.id == line.id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if current is None:
        raise ValueError("Line not found")
    return count, current


def _corrected_since_counted(session, org_id: UUID, line: StocktakeLine, other: UUID | None = None) -> bool:
    """Whether someone corrected this line's lot (or the ``other`` one) after the line was counted, so the difference
    may be explained already.

    A correction is a stocktake's own, or a quantity typed in by hand. Sales, production, moves and wastage are not:
    they are real changes, and the difference still stands beside them. The lot must be locked, which makes the event
    order safe: a correction takes the lot first and its ``seq`` after, and ``seq`` is handed out in commit order. A
    time can't do this, because one transaction can start before a count and finish after it.

    A move saved by the version before this one has no id on its event, so nothing says which reason made it. After the
    count it is taken for a correction: a recount that wasn't needed is cheap, and a shortage written off twice isn't.
    """
    lot, since = other or line.inventory_item_id, line.counted_after_seq
    adjusted = EntityEvent.event_type == "inventory_item.quantity_adjusted"  # its reason is a code; others hold text
    pairs = (
        session.query(StockTransfer.id, StockTransfer.from_item_id, StockTransfer.to_item_id)
        .filter(StockTransfer.org_id == org_id, or_(StockTransfer.from_item_id == lot, StockTransfer.to_item_id == lot))
        .all()
    )
    events = (
        session.query(EntityEvent.event_type, EntityEvent.payload, EntityEvent.diff)
        .filter(
            EntityEvent.org_id == org_id,
            EntityEvent.entity_type == "inventory_item",
            EntityEvent.seq > (since or 0),
            # A move is an event of the lot it left. Named by id, so the index finds them in a long history.
            EntityEvent.entity_id.in_({lot, *(left for _, left, _ in pairs)}),
            or_(
                EntityEvent.payload["transfer_id"].astext.in_([str(move_id) for move_id, *_ in pairs]),
                and_(
                    EntityEvent.entity_id == lot,
                    or_(
                        EntityEvent.payload.has_key("wastage_id"),
                        and_(adjusted, EntityEvent.payload["reason"].astext == "manual_correction"),
                        EntityEvent.event_type == "inventory_item.updated",
                    ),
                ),
                and_(
                    adjusted,
                    EntityEvent.payload["reason"].astext == "stock_transfer",
                    ~EntityEvent.payload.has_key("transfer_id"),
                    or_(EntityEvent.entity_id == lot, EntityEvent.payload["reference"].astext == f"moved to {lot}"),
                ),
            ),
        )
        .all()
    )
    for kind, payload, diff in events:
        if kind == "inventory_item.updated":
            if payload.get("reason") == "manual_edit" and "quantity" in (diff or {}):
                return True
        elif kind == "inventory_item.quantity_adjusted" and "transfer_id" not in payload:
            if payload["reason"] == "manual_correction" or since is not None:
                return True
    corrections = session.query(StocktakeResolution.id).filter(
        StocktakeResolution.org_id == org_id,
        StocktakeResolution.line_id != line.id,
        StocktakeResolution.reason != "investigating",
    )
    if since is not None:
        records = {f"move:{p['transfer_id']}" for _, p, _ in events if "transfer_id" in p}
        records |= {f"wastage:{p['wastage_id']}" for _, p, _ in events if "wastage_id" in p}
        corrections = corrections.filter(StocktakeResolution.stock_records.overlap(sorted(records)))
        return bool(records) and corrections.first() is not None
    # Counted before the position was kept, so nothing says which came first. Any correction of this lot, or of one
    # its stock moved to or from, asks for a recount: at worst one that wasn't needed.
    near = {lot, *(item_id for _, *ends in pairs for item_id in ends)}
    corrections = corrections.join(StocktakeLine, StocktakeLine.id == StocktakeResolution.line_id)
    return corrections.filter(StocktakeLine.inventory_item_id.in_(near)).first() is not None


def _still_to_explain(session, line: StocktakeLine) -> Decimal:
    """How much of a counted line's difference nobody has explained yet: below 0 when stock is short."""
    if line.status not in ("open", "investigating") or line.counted_quantity is None:
        return Decimal("0")
    difference = _d(line.counted_quantity) - _d(line.expected_quantity)
    if line.status == "open":
        return difference
    held = (
        session.query(func.coalesce(func.sum(StocktakeResolution.quantity), 0))
        .filter(
            StocktakeResolution.org_id == line.org_id,
            StocktakeResolution.line_id == line.id,
            StocktakeResolution.reason == "investigating",
        )
        .scalar()
    )
    return -_d(held) if difference < 0 else _d(held)


def _refuse_explained_twice(session, org_id: UUID, line: StocktakeLine, item, places: dict, lots, cleaned) -> None:
    """A reason that moves stock between two places changes both, so neither may have had its difference explained.

    Say the car is 1 short and that was written off. Bringing 1 back from the car for a surplus here would take it off
    the car again, below what was counted there. While the stocktake that explained it is open, a recount here wouldn't
    help: the car still holds what was counted.

    If only part of the car's difference was explained, the rest can still be this stock. The car's latest count says
    how much that is.
    """
    lots = lots.all()
    counts = (
        session.query(StocktakeLine)
        .join(Stocktake, Stocktake.id == StocktakeLine.stocktake_id)
        .filter(
            Stocktake.org_id == org_id,
            Stocktake.status == "counting",
            StocktakeLine.id != line.id,
            StocktakeLine.counted_quantity.isnot(None),
            StocktakeLine.inventory_item_id.in_([other.id for other in lots]),
        )
        .order_by(StocktakeLine.counted_after_seq.asc().nullsfirst(), StocktakeLine.count_number.asc())
        .populate_existing()
        .all()
    )
    explained = {
        line_id
        for (line_id,) in session.query(StocktakeResolution.line_id).filter(
            StocktakeResolution.org_id == org_id,
            StocktakeResolution.line_id.in_([counted.id for counted in counts]),
            StocktakeResolution.reason != "investigating",
        )
    }
    explained = {counted.inventory_item_id for counted in counts if counted.id in explained}
    latest = {counted.inventory_item_id: counted for counted in counts}
    # Counts from before they were numbered, with no stock event between them: nothing says which came last.
    unsure = {
        counted.inventory_item_id
        for counted in counts
        if (last := latest[counted.inventory_item_id]) is not counted
        and counted.counted_after_seq == last.counted_after_seq
        and 0 in (counted.count_number, last.count_number)
    }
    moves = {}
    for reason, qty, _, place, _ in cleaned:
        if reason in ("found_elsewhere", "returned"):
            moves[place] = moves.get(place, Decimal("0")) + (qty if reason == "found_elsewhere" else -qty)
    for other in lots:
        where = places[other.location_id]
        if other.id in explained:
            if other.id in unsure:
                raise ValueError(
                    f"{item.name} at {where} was counted twice, and nothing says which count came last. Count it again "
                    "there first"
                )
            rest, moved = _still_to_explain(session, latest[other.id]), moves[other.location_id]
            if rest * moved <= 0 or abs(rest) < abs(moved):
                raise ValueError(
                    f"The difference in {item.name} at {where} is already explained in a stocktake that's still open, "
                    "so it can't be this stock as well. Choose another reason"
                )
            if _corrected_since_counted(session, org_id, latest[other.id]):
                raise ValueError(
                    f"The stock of {item.name} at {where} was corrected after it was counted there, so its difference "
                    "may already be explained. Count it again there first"
                )
        if _corrected_since_counted(session, org_id, line, other.id):
            raise ValueError(
                f"The stock of {item.name} at {where} was corrected after you counted this, so this difference may "
                "already be explained. Count it again first"
            )


def can_count(count: Stocktake, line: StocktakeLine) -> bool:
    """Whether the line can be counted, or counted again.

    A finished stocktake still takes a count of a line that was left under investigation, and goes on taking them
    until that difference is settled: its stock can be corrected again after any of those counts.
    """
    if count.status != "done":
        return line.status != "resolved"
    return line.status == "investigating" or (line.status == "open" and line.counted_quantity is not None)


def count_ref(line: StocktakeLine) -> str:
    """Names this count of the line, so that an answer given for one count is never used for another.

    Its own number, not ``counted_after_seq``: two counts share that when nothing wrote a stock event in between.
    """
    return str(line.count_number)


def _wastage_since_counted(session, count: Stocktake, line: StocktakeLine) -> list[InventoryWastage]:
    """Wastage recorded on this line's lot after it was counted. The lot must be locked, as above.

    It may be a new loss, or the very shortage the count found, and only a person can say. A stocktake's own
    breakage isn't here (``_corrected_since_counted`` has it), nor is a customer's return written off as it arrived.
    Wastage with no event, from before the wastage page wrote one, can't be placed, so it is included.
    """
    records = (
        session.query(InventoryWastage)
        .join(InventoryMovement, InventoryMovement.source_wastage_id == InventoryWastage.id, isouter=True)
        .filter(
            InventoryWastage.org_id == line.org_id,
            InventoryWastage.inventory_item_id == line.inventory_item_id,
            InventoryWastage.recorded_at >= count.created_at,
            or_(
                InventoryMovement.id.is_(None),
                InventoryMovement.movement_metadata.is_(None),
                ~InventoryMovement.movement_metadata.has_any(array(["stocktake_line_id", "customer_return"])),
            ),
        )
        .order_by(InventoryWastage.recorded_at.asc(), InventoryWastage.id.asc())
        .all()
    )
    if not records or line.counted_after_seq is None:
        return records
    counted_with = {
        wastage_id
        for (wastage_id,) in session.query(EntityEvent.payload["wastage_id"].astext).filter(
            EntityEvent.org_id == line.org_id,
            EntityEvent.entity_type == "inventory_item",
            EntityEvent.entity_id == line.inventory_item_id,
            EntityEvent.seq <= line.counted_after_seq,
            EntityEvent.payload["wastage_id"].astext.in_([str(record.id) for record in records]),
        )
    }
    return [record for record in records if str(record.id) not in counted_with]


def _wastage_rows(session, org_id: UUID, records: list[InventoryWastage]) -> list[dict]:
    """What the page shows of each: how much, when, who and why."""
    emails = {record.recorded_by for record in records if record.recorded_by}
    names = {}
    if emails:
        people = session.query(User).filter(User.org_id == org_id, User.email.in_(emails)).all()
        names = {
            who.email: " ".join(part for part in (who.first_name, who.last_name) if part).strip() for who in people
        }
    return [
        {
            "id": str(record.id),
            "quantity": _s(_d(record.quantity_wasted)),
            "unit": record.unit,
            "recorded_at": record.recorded_at.isoformat(),
            "recorded_by": names.get(record.recorded_by) or record.recorded_by,
            "reason": record.reason,
        }
        for record in records
    ]


def record_count(session, line: StocktakeLine, counted, settings: dict | None = None) -> None:
    """Record a count against what the system holds right now.

    Recounting a line that's under investigation drops the investigation: the new count
    is compared with the stock as it stands after any parts already resolved.
    """
    count, line = _lock_line(session, line.org_id, line)
    if not can_count(count, line):
        if count.status == "done":
            raise ValueError("This stocktake is finished")
        raise ValueError("This line's difference has already been resolved")
    try:
        value = _d(counted)
    except (InvalidOperation, ValueError):
        raise ValueError("Count must be a number") from None
    if not value.is_finite() or value < 0:
        raise ValueError("Count must be 0 or more")
    message = whole_count_error(value, line.unit, what="Count")
    if message:
        raise ValueError(message)
    if line.status == "investigating":
        session.query(StocktakeResolution).filter(
            StocktakeResolution.line_id == line.id, StocktakeResolution.reason == "investigating"
        ).delete(synchronize_session=False)
        line.investigate_until = None
    session.query(StocktakeResolution).filter(
        StocktakeResolution.org_id == line.org_id, StocktakeResolution.line_id == line.id
    ).update({"before_recount": True}, synchronize_session=False)
    # Held while its quantity and the last event are read, so no correction of it can fall between the two.
    InventoryRepository(session).lock_lots(line.org_id, lambda: [line.inventory_item_id])
    item = session.get(InventoryItem, line.inventory_item_id)
    line.expected_quantity = item.quantity
    line.counted_after_seq = (
        session.query(func.coalesce(func.max(EntityEvent.seq), 0)).filter(EntityEvent.org_id == line.org_id).scalar()
    )
    line.counted_quantity = value
    # Under the lot's lock, so every count of it, in any stocktake, has its own number and the last has the highest.
    line.count_number = 1 + (
        session.query(func.max(StocktakeLine.count_number))
        .filter(StocktakeLine.org_id == line.org_id, StocktakeLine.inventory_item_id == line.inventory_item_id)
        .scalar()
    )
    expected = _d(line.expected_quantity)
    allowed = expected * _tolerance(line.unit, settings) / 100
    line.status = "matched" if abs(value - expected) <= allowed else "open"
    session.flush()


def _system_place(session, org_id: UUID, site_id: UUID | None, kind: str, label: str) -> StockLocation:
    """The site's place of this system kind (the organisation's, with no sites), made outside the
    licensed area if missing.

    Found by kind, never by name: a person's place called the same is never used, and a renamed
    system place is still the one. A new one takes a name no person's place has, nor any place
    at its site; the same kind at two sites is told apart by the site's name (``place_labels``).
    """

    def find():
        return (
            session.query(StockLocation)
            .filter(
                StockLocation.org_id == org_id,
                StockLocation.site_id.is_not_distinct_from(site_id),
                StockLocation.system_kind == kind,
            )
            .one_or_none()
        )

    loc = find()
    if loc is not None:
        return loc
    taken = {
        name.strip().casefold()
        for name, place_site, system_kind in session.query(
            StockLocation.name, StockLocation.site_id, StockLocation.system_kind
        ).filter(StockLocation.org_id == org_id)
        if system_kind is None or place_site == site_id
    }
    name, n = label, 1
    while name.casefold() in taken:
        n += 1
        name = f"{label} (stocktake)" if n == 2 else f"{label} (stocktake {n - 1})"
    loc = StockLocation(org_id=org_id, site_id=site_id, name=name, inside_licensed_area=False, system_kind=kind)
    try:
        with session.begin_nested():
            session.add(loc)
            session.flush()
    except IntegrityError:  # another request made it first
        loc = find()
        if loc is None:
            raise
    return loc


def _parse_parts(line: StocktakeLine, parts: list[dict], variance: Decimal) -> list:
    allowed = SHORTFALL_REASONS if variance < 0 else SURPLUS_REASONS
    cleaned = []
    for part in parts or []:
        reason = str(part.get("reason") or "")
        if reason not in allowed:
            label = reason.replace("_", " ") or "A reason"
            raise ValueError(f"{label} doesn't apply when stock is {'short' if variance < 0 else 'over'}")
        try:
            qty = _d(part.get("quantity"))
        except (InvalidOperation, ValueError):
            raise ValueError("Each reason needs a quantity") from None
        if not qty.is_finite() or qty <= 0:
            raise ValueError("Each reason needs a quantity above 0")
        message = whole_count_error(qty, line.unit, what="Quantity")
        if message:
            raise ValueError(message)
        try:
            occurred = date.fromisoformat(part["occurred_on"]) if part.get("occurred_on") else None
        except (TypeError, ValueError):
            raise ValueError("Dates must be YYYY-MM-DD") from None
        loc_id = None
        if part.get("location_id"):
            try:
                loc_id = UUID(str(part["location_id"]))
            except ValueError:
                raise ValueError("Unknown place") from None
        note = (str(part.get("note") or "").strip()[:500]) or None
        cleaned.append((reason, qty, occurred, loc_id, note))
    if sum(q for _, q, *_ in cleaned) != abs(variance):
        raise ValueError(f"The reasons must add up to {_s(abs(variance))} {line.unit}")
    if sum(1 for r, *_ in cleaned if r == "investigating") > 1:
        raise ValueError("Investigate the difference once")
    return cleaned


def resolve_line(
    session,
    org_id: UUID,
    line: StocktakeLine,
    parts: list[dict],
    user_id,
    today: date,
    different_wastage_ids=(),
    seen: dict | None = None,
) -> list:
    """Apply one or more reasons that together explain the line's difference.

    Raises ``WastageSinceCountError`` when a shortage's lot had wastage recorded after the count, unless every such
    record is in ``different_wastage_ids``. Holding the line open changes no stock, so it never asks.
    ``seen`` is ``{"count_ref": …}``, the count the answers were given for: if the line was counted again since,
    nothing is saved, even when the difference is the same size.
    """
    count, line = _lock_line(session, org_id, line)
    if line.counted_quantity is None:
        raise ValueError("Record the count first")
    if (seen or different_wastage_ids) and (seen or {}).get("count_ref") != count_ref(line):
        raise ValueError(
            "This line was counted again after you opened it, so your answer wasn't used. Reload the page to see the "
            "new count"
        )
    if line.status != "open":
        raise ValueError("This line has nothing left to resolve")
    variance = _d(line.counted_quantity) - _d(line.expected_quantity)
    if variance == 0:
        raise ValueError("Nothing to resolve")
    cleaned = _parse_parts(line, parts, variance)
    known = _locations(session, org_id)
    item = session.get(InventoryItem, line.inventory_item_id)
    # Acquire any new system places before stock locks and in the same order in every request.
    writeoff_reasons = {reason for reason, *_ in cleaned if reason in SYSTEM_PLACES}
    writeoff_places = {
        reason: _system_place(session, org_id, item.site_id, *SYSTEM_PLACES[reason])
        for reason in sorted(writeoff_reasons)
    }
    siblings: dict = {}
    return_places = {loc_id for reason, _, _, loc_id, _ in cleaned if reason == "returned" and loc_id is not None}
    repo = InventoryRepository(session)

    def lots_to_change() -> list[UUID]:
        """This lot and every one the reasons may move stock to or from: all are locked before any is changed."""
        found = {item.id}
        if any(reason in ("found_elsewhere", "returned") for reason, *_ in cleaned):
            found |= linked_stock_lots(session, org_id, item.id)
        for place in writeoff_places.values():
            found.update(repo.same_batch_at(item, place.id, stocktake_writeoff=True))
        return sorted(found)

    linked = {lot.id for lot in repo.lock_lots(org_id, lots_to_change)} - {item.id}
    if _corrected_since_counted(session, org_id, line):
        raise ValueError(
            f"The stock of {item.name} was corrected after you counted it, so this difference may already be "
            f"explained. It holds {_s(item.quantity)} {item.unit} now. Count it again first"
        )
    moves_with = {loc_id for reason, _, _, loc_id, _ in cleaned if reason in ("found_elsewhere", "returned")} & set(
        known
    )
    if moves_with:
        others = session.query(InventoryItem).filter(
            InventoryItem.org_id == org_id, InventoryItem.id.in_(linked), InventoryItem.location_id.in_(moves_with)
        )
        names = {place: known[place].name for place in moves_with}
        _refuse_explained_twice(session, org_id, line, item, names, others, cleaned)
    wasted_since = []
    if variance < 0 and any(reason != "investigating" for reason, *_ in cleaned):
        wasted_since = _wastage_since_counted(session, count, line)
        if {record.id for record in wasted_since} - set(different_wastage_ids):
            raise WastageSinceCountError(
                f"Wastage of {item.name} was recorded after you counted it. Say whether it is part of this shortage",
                _wastage_rows(session, org_id, wasted_since),
            )
    if return_places:
        lots = (
            session.query(InventoryItem)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.id.in_(linked),
                InventoryItem.location_id.in_(return_places),
                InventoryItem.quantity > 0,
            )
            .order_by(InventoryItem.created_at.asc(), InventoryItem.id.asc())
            .all()
        )
        for lot in lots:
            siblings.setdefault(lot.location_id, []).append(lot)
    counted_on = count.counted_on
    by_register = bool(writeoff_reasons) and register_decides(session, org_id)
    records = []
    investigating = False
    for reason, qty, occurred, loc_id, note in cleaned:
        # Each licence has its own entry, so missing stock belongs to the one it was counted under.
        occurred = occurred or (counted_on if by_register and reason in SYSTEM_PLACES else today)
        if occurred > today:
            raise ValueError("Dates can't be in the future")
        if loc_id is not None and (loc_id not in known or known[loc_id].system_kind):
            raise ValueError("Unknown place")
        if loc_id is not None and item.site_id and known[loc_id].site_id not in (None, item.site_id):
            raise ValueError("That place is at another site: moving stock between sites needs a dispatch and receipt")
        res = StocktakeResolution(
            org_id=org_id,
            line_id=line.id,
            reason=reason,
            quantity=qty,
            occurred_on=occurred,
            note=note,
            created_by_user_id=user_id,
            stock_records=[],
            different_wastage_ids=[record.id for record in wasted_since] or None,
        )
        if reason == "found_elsewhere":
            if loc_id is None:
                raise ValueError("Say where the stock was found")
            if loc_id == item.location_id:
                raise ValueError("That's where it was counted: pick the place it was found")
            _new, transfer = repo.move_lot(
                org_id, item.id, qty, loc_id, occurred, note or "Found at stocktake", user_id, commit=False
            )
            res.stock_records = [f"move:{transfer.id}"]
            res.location_id = loc_id
            res.dutiable = transfer.direction == "out"
        elif reason in ("removed_unrecorded", "unexplained_loss"):
            if not same_licence(session, org_id, item.site_id, item.location_id, counted_on, occurred):
                raise ValueError(
                    "This place was under a different licence, or none, on that date. "
                    f"Use a date under the licence it was counted under on {counted_on:%-d %b %Y}"
                )
            place = writeoff_places[reason]
            _kind, label = SYSTEM_PLACES[reason]
            _new, transfer = repo.move_lot(
                org_id,
                item.id,
                qty,
                place.id,
                occurred,
                note or f"{label} (stocktake)",
                user_id,
                commit=False,
                stocktake_writeoff=True,
            )
            res.stock_records = [f"move:{transfer.id}"]
            res.location_id = place.id
            res.dutiable = transfer.direction == "out"
            res.raise_with_customs = reason == "unexplained_loss"
        elif reason == "broken":
            if _d(item.quantity) < qty:
                raise ValueError(f"Only {_s(item.quantity)} {item.unit} of {item.name} left. Count it again first")
            wastage = WastageRepository(session).create_wastage_record(
                org_id=org_id,
                inventory_item_id=item.id,
                quantity_wasted=_s(qty),
                unit=item.unit,
                reason=note or "Broken or damaged (found at stocktake); remission may apply",
                recorded_by=getattr(g, "user_email", None) or getattr(g, "username", None),
                commit=False,
            )
            with allow_inventory_quantity_write(InventoryQuantityWriteReason.WASTAGE_RECORD):
                item.quantity = coerce_stored_quantity(_d(item.quantity) - qty)
                session.flush()
            # The movement is what the nightly stock check counts as wasted.
            session.add(
                InventoryMovement(
                    org_id=org_id,
                    inventory_item_id=item.id,
                    source_wastage_id=wastage.id,
                    movement_type=InventoryMovementType.WASTAGE.value,
                    quantity=coerce_stored_quantity(-qty),
                    unit=item.unit,
                    movement_metadata={"wastage_record_id": str(wastage.id), "stocktake_line_id": str(line.id)},
                )
            )
            res.stock_records = [f"wastage:{wastage.id}"]
            res.raise_with_customs = True  # claim remission
        elif reason == "investigating":
            investigating = True
            line.investigate_until = today + timedelta(days=INVESTIGATE_DAYS)
        elif reason == "returned":
            if loc_id is None:
                raise ValueError("Say where the stock came back from")
            sources = siblings.get(loc_id, ())
            if sum(_d(lot.quantity) for lot in sources) < qty:
                raise ValueError("That place doesn't hold enough of this batch to have returned it")
            remaining = qty
            moves = []
            for source in sources:
                amount = min(remaining, _d(source.quantity))
                if amount <= 0:
                    continue
                _new, transfer = repo.move_lot(
                    org_id,
                    source.id,
                    amount,
                    item.location_id,
                    occurred,
                    note or "Returned (stocktake)",
                    user_id,
                    commit=False,
                    stocktake_return=True,
                )
                moves.append(f"move:{transfer.id}")
                remaining -= amount
                if not remaining:
                    break
            res.stock_records = moves
            res.location_id = loc_id
            res.raise_with_customs = True  # possible credit if duty was paid when it left
        else:  # removal_not_happened | under_recorded | unexplained_gain
            # Through the repository so the change is an event the nightly stock check counts.
            repo.set_inventory_item_quantity(item.id, org_id, _s(_d(item.quantity) + qty), commit=False)
            res.raise_with_customs = reason in ("removal_not_happened", "unexplained_gain")
        session.add(res)
        records.append(res)
    line.status = "investigating" if investigating else "resolved"
    session.flush()
    return records


# --- reading a stocktake -------------------------------------------------------------------


def serialise(session, stocktake: Stocktake, only_sites=None) -> dict:
    rows = (
        session.query(StocktakeLine, InventoryItem)
        .populate_existing()
        .join(InventoryItem, InventoryItem.id == StocktakeLine.inventory_item_id)
        .filter(StocktakeLine.stocktake_id == stocktake.id)
        .order_by(InventoryItem.name.asc(), InventoryItem.supplier_batch_number.asc())
        .all()
    )
    sites = _site_list(session, stocktake.org_id)
    where = _Places(
        session,
        stocktake.org_id,
        sites,
        stocktake.counted_on,
        name_site=stocktake.site_id is None,
        only_sites=only_sites,
    )
    locations, labels = where.locations, where.labels
    # A count of one site only offers that site's places.
    pickable = {
        loc_id: loc
        for loc_id, loc in locations.items()
        if not loc.system_kind and stocktake.site_id in (None, loc.site_id)
    }
    picker_labels = place_labels(session, stocktake.org_id, pickable, outside_suffix=" (outside)")
    resolutions: dict = {}
    line_ids = [ln.id for ln, _ in rows]
    if line_ids:
        found = (
            session.query(StocktakeResolution)
            .filter(StocktakeResolution.line_id.in_(line_ids))
            .order_by(StocktakeResolution.created_at.asc())
            .all()
        )
        separate = {wastage_id for r in found for wastage_id in r.different_wastage_ids or ()}
        wasted = {}
        if separate:
            records = (
                session.query(InventoryWastage)
                .filter(InventoryWastage.org_id == stocktake.org_id, InventoryWastage.id.in_(separate))
                .all()
            )
            wasted = {row["id"]: row for row in _wastage_rows(session, stocktake.org_id, records)}
        for r in found:
            resolutions.setdefault(r.line_id, []).append(
                {
                    "reason": r.reason,
                    "quantity": _s(r.quantity),
                    "occurred_on": r.occurred_on.isoformat() if r.occurred_on else None,
                    "place": labels.get(r.location_id),
                    "system_place": bool(r.location_id in locations and locations[r.location_id].system_kind),
                    "dutiable": r.dutiable,
                    "raise_with_customs": r.raise_with_customs,
                    "note": r.note,
                    "separate_wastage": [
                        wasted[str(wastage_id)]
                        for wastage_id in r.different_wastage_ids or ()
                        if str(wastage_id) in wasted
                    ],
                }
            )
    variances = [
        (_d(ln.counted_quantity) - _d(ln.expected_quantity)) if ln.counted_quantity is not None else Decimal("0")
        for ln, _ in rows
    ]
    measures = _measure(
        session,
        stocktake.org_id,
        [(item, v) for (_, item), v in zip(rows, variances, strict=True)],
        stocktake.counted_on,
    )
    out_lines = []
    for (line, item), variance, m in zip(rows, variances, measures, strict=True):
        counted = line.counted_quantity is not None
        out_lines.append(
            {
                "id": str(line.id),
                "item_id": str(item.id),
                "name": item.name,
                "batch": _batch(item),
                "place": where.name(item.site_id, item.location_id),
                "place_id": str(item.location_id) if item.location_id else None,
                "inside_licensed_area": where.inside(item.site_id, item.location_id),
                "unit": line.unit,
                "whole_units": is_count_unit(line.unit),
                "bulk": normalize_unit(line.unit) in ("l", "ml"),
                "expected": _s(line.expected_quantity),
                "counted": _s(line.counted_quantity) if counted else None,
                "variance": _s(variance) if counted else None,
                "variance_measure": m["measure"] if counted and variance else None,
                "variance_cost": m["cost"] if counted and variance else None,
                "status": line.status,
                "count_ref": count_ref(line) if counted else None,
                "investigate_until": line.investigate_until.isoformat() if line.investigate_until else None,
                "resolutions": resolutions.get(line.id, []),
            }
        )
    out_lines.sort(
        key=lambda ln: (ln["place_id"] is not None, ln["place"].lower(), ln["name"].lower(), ln["batch"] or "")
    )
    return {
        "id": str(stocktake.id),
        "counted_on": stocktake.counted_on.isoformat(),
        "kind": stocktake.kind,
        **_site_of(stocktake, sites),
        "status": stocktake.status,
        "completed_at": stocktake.completed_at.isoformat() if stocktake.completed_at else None,
        "labels": stock_measures.labels(session, stocktake.org_id),
        "lines": out_lines,
        "places": [
            {
                "id": str(loc.id),
                "name": labels[loc.id],
                "picker_label": picker_labels[loc.id],
                "inside_licensed_area": bool(loc.inside_licensed_area),
            }
            for loc in sorted(pickable.values(), key=lambda loc: picker_labels[loc.id].casefold())
        ],
        "summary": {
            "lines": len(out_lines),
            "not_counted": sum(1 for ln in out_lines if ln["counted"] is None),
            "to_resolve": sum(1 for ln in out_lines if ln["status"] == "open" and ln["counted"] is not None),
            "investigating": sum(1 for ln in out_lines if ln["status"] == "investigating"),
            "raise_with_customs": sum(1 for ln in out_lines for r in ln["resolutions"] if r["raise_with_customs"]),
        },
    }


def _site_of(stocktake: Stocktake, sites: list[Site]) -> dict:
    """The site a stocktake counted, by id and by name; both null for the whole business."""
    name = next((site.name for site in sites if site.id == stocktake.site_id), None)
    return {"site_id": str(stocktake.site_id) if stocktake.site_id else None, "site": name}


def last_completed(session, org_id: UUID, before: date | None = None, site_id: UUID | None = None) -> Stocktake | None:
    """The latest finished count. With ``site_id``, the latest that covered that site: its own, or
    one of the whole business (from before sites were on) that counted stock there."""
    query = session.query(Stocktake).filter(Stocktake.org_id == org_id, Stocktake.status == "done")
    if site_id is not None:
        counted_there = exists().where(
            StocktakeLine.stocktake_id == Stocktake.id,
            InventoryItem.id == StocktakeLine.inventory_item_id,
            InventoryItem.org_id == org_id,
            InventoryItem.site_id == site_id,
        )
        query = query.filter(or_(Stocktake.site_id == site_id, and_(Stocktake.site_id.is_(None), counted_there)))
    if before is not None:
        query = query.filter(Stocktake.counted_on < before)
    return query.order_by(Stocktake.counted_on.desc(), Stocktake.completed_at.desc()).first()


def reconcile(session, org_id: UUID, stocktake: Stocktake) -> dict:
    """Per product since the last completed stocktake: opening + in − removed − losses = expected.

    Opening is what the previous stocktake counted. Removals and the declared figure come
    from the installed compliance module (for excise: the same removals the entries use,
    and the LAL lodged for those periods), so a count ties back to what was declared.
    "Produced and other in" is the balancing figure when there's an opening count.

    When a module tracks regulated flows, the equation covers the controlled area only:
    stock at an outside place has already left (it was a removal when it moved there).
    "Explained" is the part of the difference already resolved with a reason. What those reasons
    wrote (a write-off, a wastage) is left out of removed and losses: this count's expected figure is
    the one before them, and the previous count's opening figure already reflects its own.

    A count of one site is reconciled on that site's stock alone. What it dispatched to other
    sites has left it ("sent to sites"); what arrived is part of "produced and other in". A
    dispatch the module already counts as a removal is only listed as that.
    """
    site_id = stocktake.site_id
    previous = last_completed(session, org_id, before=stocktake.counted_on, site_id=site_id)
    sites = _site_list(session, org_id)
    where = _Places(session, org_id, sites, stocktake.counted_on)
    start = previous.counted_on + timedelta(days=1) if previous else None
    end = stocktake.counted_on + timedelta(days=1)
    table: dict = {}
    labels_by_output = output_labels(session, org_id)

    def row(item: InventoryItem, unit: str) -> dict:
        return table.setdefault(
            (item.source_output_id, None if item.source_output_id else item.id),
            {
                "product": labels_by_output.get(str(item.source_output_id), item.name),
                "unit": unit,
                "opening": None,
                "removed": Decimal("0"),
                "returned": Decimal("0"),
                "sent": Decimal("0"),
                "losses": Decimal("0"),
                "expected": Decimal("0"),
                "counted": Decimal("0"),
                "explained": Decimal("0"),
                "uncounted": 0,
            },
        )

    flows = stock_measures.flows(session, org_id, start or date.min, end, site_id)

    def counts(item: InventoryItem) -> bool:
        if site_id is not None and item.site_id != site_id:
            return False
        return flows is None or where.inside(item.site_id, item.location_id)

    if previous is not None:
        prior = (
            session.query(StocktakeLine, InventoryItem)
            .join(InventoryItem, InventoryItem.id == StocktakeLine.inventory_item_id)
            .filter(StocktakeLine.stocktake_id == previous.id)
            .order_by(StocktakeLine.id)
        )
        for line, item in prior:
            if not counts(item):
                continue
            r = row(item, line.unit)
            r["opening"] = (r["opening"] or Decimal("0")) + _d(line.counted_quantity or 0)

    corrections = _count_corrections(session, org_id, stocktake, previous)
    for flow in flows or []:
        if flow.record in corrections:
            continue
        r = row(flow.item, flow.item.unit)
        r["returned" if flow.direction == "in" else "removed"] += flow.quantity

    if site_id is not None:
        removals = {flow.record for flow in flows or []}
        for transfer, item in _sent_to_sites(session, org_id, site_id, start, end):
            if counts(item) and f"site_transfer:{transfer.id}" not in removals:
                row(item, item.unit)["sent"] += _d(transfer.quantity)

    wastage = (
        session.query(InventoryWastage, InventoryItem)
        .join(InventoryItem, InventoryItem.id == InventoryWastage.inventory_item_id)
        .filter(
            InventoryWastage.org_id == org_id,
            InventoryItem.inventory_type.in_(_COUNTED_TYPES),
            func.date(InventoryWastage.recorded_at) < end,
        )
    )
    if start is not None:
        wastage = wastage.filter(func.date(InventoryWastage.recorded_at) >= start)
    for waste, item in wastage.all():
        if not counts(item) or f"wastage:{waste.id}" in corrections:
            continue
        try:
            row(item, item.unit)["losses"] += _d(waste.quantity_wasted)
        except InvalidOperation:
            continue

    current = (
        session.query(StocktakeLine, InventoryItem)
        .join(InventoryItem, InventoryItem.id == StocktakeLine.inventory_item_id)
        .filter(StocktakeLine.stocktake_id == stocktake.id)
        .order_by(StocktakeLine.id)
    )
    resolved: dict = {}
    corrected: dict = {}
    done = (
        session.query(StocktakeResolution)
        .join(StocktakeLine, StocktakeLine.id == StocktakeResolution.line_id)
        .filter(StocktakeLine.stocktake_id == stocktake.id, StocktakeResolution.reason != "investigating")
        .order_by(StocktakeResolution.id)
        .all()
    )
    for res in done:
        signed = _d(res.quantity) * (-1 if res.reason in SHORTFALL_REASONS else 1)
        resolved[res.line_id] = resolved.get(res.line_id, Decimal("0")) + signed
        if res.before_recount and res.stock_records is not None:
            # The recount took its expected figure after this correction: go back to the one before it.
            corrected[res.line_id] = corrected.get(res.line_id, Decimal("0")) + signed
    for line, item in current:
        if not counts(item):
            continue
        r = row(item, line.unit)
        r["explained"] += resolved.get(line.id, Decimal("0"))
        r["expected"] += _d(line.expected_quantity) - corrected.get(line.id, Decimal("0"))
        if line.counted_quantity is None:
            r["uncounted"] += 1
        else:
            r["counted"] += _d(line.counted_quantity)

    declared_rows = stock_measures.declared(session, org_id, start, end, site_id)
    declared = {row["output_id"]: row["measure"] for row in declared_rows if row["output_id"] is not None}
    out = []
    for (output_id, _), r in table.items():
        produced = None
        if r["opening"] is not None and flows is not None:
            produced = r["expected"] - r["opening"] + r["removed"] - r["returned"] + r["sent"] + r["losses"]
        out.append(
            {
                "product": r["product"],
                "unit": r["unit"],
                "opening": _s(r["opening"]) if r["opening"] is not None else None,
                "produced_and_in": _s(produced) if produced is not None else None,
                "removed": _s(r["removed"] - r["returned"]),
                "sent_to_sites": _s(r["sent"]) if site_id is not None else None,
                "losses": _s(r["losses"]),
                "expected": _s(r["expected"]),
                "counted": _s(r["counted"]) if not r["uncounted"] else None,
                "variance": _s(r["counted"] - r["expected"]) if not r["uncounted"] else None,
                "explained": _s(r["explained"]),
                "declared": declared.get(output_id),
            }
        )
    out.extend(
        {
            "product": row["product"],
            "declared": row["measure"],
            "declared_only": True,
            "unmatched_output": row["output_id"] is None,
        }
        for row in declared_rows
        if (row["output_id"], None) not in table
    )
    return {
        **_site_of(stocktake, sites),
        "since": previous.counted_on.isoformat() if previous else None,
        "to": stocktake.counted_on.isoformat(),
        "tracks_flows": flows is not None,
        "labels": stock_measures.labels(session, org_id),
        "products": sorted(out, key=lambda row: row["product"].casefold()),
    }


def _count_corrections(session, org_id: UUID, stocktake: Stocktake, previous: Stocktake | None) -> set[str]:
    """The stock records written by resolving this count, or the previous one or any before it.

    A count still open between the two isn't here: what it corrected did change this count's expected
    figure, and nothing else shows it.
    """
    of = Stocktake.id == stocktake.id
    if previous is not None:
        of = or_(of, Stocktake.id == previous.id, Stocktake.counted_on < previous.counted_on)
    rows = (
        session.query(StocktakeResolution.stock_records)
        .join(StocktakeLine, StocktakeLine.id == StocktakeResolution.line_id)
        .join(Stocktake, Stocktake.id == StocktakeLine.stocktake_id)
        .filter(StocktakeResolution.org_id == org_id, StocktakeResolution.stock_records.isnot(None), of)
    )
    return {record for (records,) in rows for record in records}


def _sent_to_sites(session, org_id: UUID, site_id: UUID, start: date | None, end: date) -> list:
    """Dispatches from this site to another in [start, end), whether or not they have arrived."""
    query = (
        session.query(SiteStockTransfer, InventoryItem)
        .join(
            InventoryItem,
            (InventoryItem.org_id == SiteStockTransfer.org_id) & (InventoryItem.id == SiteStockTransfer.source_item_id),
        )
        .filter(
            SiteStockTransfer.org_id == org_id,
            SiteStockTransfer.source_site_id == site_id,
            SiteStockTransfer.destination_site_id != site_id,
            SiteStockTransfer.occurred_on < end,
            InventoryItem.inventory_type.in_(_COUNTED_TYPES),
        )
    )
    if start is not None:
        query = query.filter(SiteStockTransfer.occurred_on >= start)
    return query.order_by(SiteStockTransfer.occurred_on, SiteStockTransfer.id).all()


# --- schedule and alerts ---------------------------------------------------------------------


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return date(year, month, min(day.day, days[month - 1]))


def schedule(session, org_id: UUID, settings: dict | None, today: date, only_sites=None) -> dict:
    """When the next stocktake is due. Customs' minimum is once a year.

    With several sites on, each active site has its own clock (``sites``), and the top-level
    dates are those of the site due first, so one overdue site is never hidden by another's count.
    With ``only_sites``, the clocks of those sites alone, and no dates when none of them has one.
    """
    frequency = (settings or {}).get("stocktake_frequency")
    frequency = frequency if frequency in FREQUENCY_MONTHS else "annual"
    org = session.get(Organisation, org_id)
    go_live = org.go_live_date if org is not None else None  # the go-live count (plan 1.3)

    def clock(site: Site | None) -> dict:
        last = last_completed(session, org_id, site_id=site.id if site else None)
        anchor = last.counted_on if last else go_live
        if last is None and go_live and site is not None and not site.is_default:
            anchor = max(go_live, site.created_at.date())  # a site opened since then starts its own clock
        due = _add_months(anchor, FREQUENCY_MONTHS[frequency]) if anchor else None
        return {
            "site_id": str(site.id) if site else None,
            "site": site.name if site else None,
            "last_completed_on": last.counted_on.isoformat() if last else None,
            "next_due": due.isoformat() if due else None,
            "overdue": bool(due and today > due),
        }

    sites = [
        site for site in _site_list(session, org_id) if site.is_active and (only_sites is None or site.id in only_sites)
    ]
    if sites:
        holding = _sites_holding_stock(session, org_id)
        sites = [site for site in sites if site.is_default or site.id in holding]
    clocks = [clock(site) for site in sites]
    if clocks:
        first = min(clocks, key=lambda c: c["next_due"] or "9999")
    elif only_sites is None:
        first = clock(None)
    else:
        first = {"site_id": None, "site": None, "last_completed_on": None, "next_due": None, "overdue": False}
    return {
        "frequency": frequency,
        **first,
        "sites": clocks,
        # The settings form shows it and sends it back, so saving a new frequency keeps it.
        "bulk_tolerance_percent": _s(_tolerance("L", settings)),
    }


def _sites_holding_stock(session, org_id: UUID) -> set:
    rows = (
        session.query(InventoryItem.site_id)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type.in_(_COUNTED_TYPES),
            InventoryItem.quantity > 0,
            physical_stock_predicate(),
        )
        .distinct()
    )
    return {site_id for (site_id,) in rows}


def open_variances(session, org_id: UUID, today: date, only_sites=None) -> list[dict]:
    """Lines still open or under investigation, for the alert list. With ``only_sites``, in counts of those sites."""
    rows = (
        session.query(StocktakeLine, Stocktake, InventoryItem)
        .join(Stocktake, Stocktake.id == StocktakeLine.stocktake_id)
        .join(InventoryItem, InventoryItem.id == StocktakeLine.inventory_item_id)
        .filter(
            StocktakeLine.org_id == org_id,
            StocktakeLine.status.in_(("open", "investigating")),
            StocktakeLine.counted_quantity.isnot(None),
            *(() if only_sites is None else (Stocktake.site_id.in_(only_sites),)),
        )
        .order_by(Stocktake.counted_on.asc(), InventoryItem.name.asc())
        .all()
    )
    pairs = [(item, _d(line.counted_quantity) - _d(line.expected_quantity)) for line, _st, item in rows]
    measures = _measure(session, org_id, pairs, today)
    site_names = {site.id: site.name for site in _site_list(session, org_id)}
    out = []
    for (line, st, item), (_i, variance), m in zip(rows, pairs, measures, strict=True):
        if variance == 0:
            continue
        out.append(
            {
                "stocktake_id": str(st.id),
                "line_id": str(line.id),
                "counted_on": st.counted_on.isoformat(),
                "product": item.name,
                "batch": _batch(item),
                "site_id": str(item.site_id) if item.site_id in site_names else None,
                "site": site_names.get(item.site_id),
                "variance": _s(variance),
                "unit": line.unit,
                "measure": m["measure"],
                "cost": m["cost"],
                "status": line.status,
                "investigate_until": line.investigate_until.isoformat() if line.investigate_until else None,
                "overdue": bool(line.investigate_until and today > line.investigate_until),
            }
        )
    return out


# --- routes ------------------------------------------------------------------------------------


def _org() -> UUID:
    return UUID(str(g.org_id))


def _settings() -> dict:
    from app.features.compliant.service import ComplianceService

    profile = ComplianceService(db_session).get_profile(_org())
    return (profile.settings or {}) if profile is not None else {}


@stocktake_bp.before_request
def _guard_all_sites_writes():
    """Selected-site writes lock in chosen_site or locked_own_count. Guard the unrestricted path too."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and not every_site_still(db_session):
        db_session.rollback()
        return jsonify({"error": "Your site access changed. Reload the page and try again."}), 403
    return None


def _load(stocktake_id: str, *, finishing: bool = False) -> Stocktake | None:
    try:
        sid = UUID(stocktake_id)
    except ValueError:
        return None
    scope = selected_scope()
    if scope is not None:
        count = (own_count if request.method in ("GET", "HEAD") else locked_own_count)(db_session, scope, sid)
    else:
        count = db_session.query(Stocktake).filter(Stocktake.id == sid, Stocktake.org_id == _org()).one_or_none()
    return _lock_count(db_session, _org(), sid, finishing=True) if finishing and count is not None else count


def _only_sites():
    """The sites this person is limited to, or None when they work at every site."""
    scope = selected_scope()
    return None if scope is None else scope.site_ids


def _body(st: Stocktake) -> dict:
    """A count as this person sees it. Someone limited to some sites is offered only places they can move stock to."""
    only = _only_sites()
    body = serialise(db_session, st, only)
    return body if only is None else with_own_places(db_session, st, body)


@stocktake_bp.errorhandler(SiteScopeError)
def _site_closed(exc):
    """Their site was archived, or sites were switched off: ``locked_own_count`` takes no more records there."""
    db_session.rollback()
    return jsonify({"error": str(exc)}), 400


def _line(st: Stocktake | None, line_id: str) -> StocktakeLine | None:
    if st is None:
        return None
    try:
        lid = UUID(line_id)
    except ValueError:
        return None
    return (
        db_session.query(StocktakeLine)
        .filter(StocktakeLine.id == lid, StocktakeLine.stocktake_id == st.id)
        .one_or_none()
    )


@stocktake_bp.route("/core/stocktake", methods=["GET"])
@requires_auth
def stocktake_page():
    return render_template(
        "stocktake/stocktake.html", active_page="core", limited_to_sites=selected_scope() is not None
    )


@stocktake_bp.route("/api/core/stock-position", methods=["GET"])
@requires_auth
def get_stock_position():
    position = stock_position(db_session, _org(), date.today(), _only_sites())
    if request.args.get("format") == "csv":
        return Response(
            position_csv(position),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="stock-position-{position["as_at"]}.csv"'},
        )
    return jsonify(position), 200


@stocktake_bp.route("/api/core/stocktakes", methods=["GET"])
@requires_auth
def list_stocktakes():
    today = date.today()
    sites = _site_list(db_session, _org())
    only = _only_sites()
    rows = (
        db_session.query(Stocktake)
        .filter(Stocktake.org_id == _org(), *(() if only is None else (Stocktake.site_id.in_(only),)))
        .order_by(Stocktake.counted_on.desc(), Stocktake.created_at.desc())
        .limit(20)
        .all()
    )
    return jsonify(
        {
            "stocktakes": [
                {
                    "id": str(s.id),
                    "counted_on": s.counted_on.isoformat(),
                    "kind": s.kind,
                    "status": s.status,
                    **_site_of(s, sites),
                }
                for s in rows
            ],
            "labels": stock_measures.labels(db_session, _org()),
            "schedule": schedule(db_session, _org(), _settings(), today, only),
            "open_variances": open_variances(db_session, _org(), today, only),
        }
    ), 200


@stocktake_bp.route("/api/core/stocktakes", methods=["POST"])
@requires_auth
def create_stocktake():
    try:
        data = read_json(StartStocktakeInput)
    except InvalidInputError as exc:
        return exc.response()
    counted_on = data.counted_on or date.today()
    if counted_on > date.today():
        return InvalidInputError({"counted_on": "A stocktake can't be dated in the future"}).response()
    scope = selected_scope()
    try:
        site_id = data.site_id or None
        if scope is not None:
            site_id = chosen_site(db_session, scope, site_id)
        st = start_stocktake(
            db_session,
            _org(),
            counted_on,
            data.kind or "scheduled",
            data.location_id or None,
            g.current_user.id,
            site_id,
        )
        db_session.commit()
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    log_action(
        "start_stocktake",
        "stocktake",
        st.id,
        {
            "kind": st.kind,
            "counted_on": st.counted_on.isoformat(),
            "site_id": str(st.site_id) if st.site_id else None,
        },
    )
    return jsonify(_body(st)), 201


@stocktake_bp.route("/api/core/stocktakes/<stocktake_id>", methods=["GET"])
@requires_auth
def get_stocktake(stocktake_id: str):
    st = _load(stocktake_id)
    if st is None:
        return jsonify({"error": "Stocktake not found"}), 404
    return jsonify(_body(st)), 200


@stocktake_bp.route("/api/core/stocktakes/<stocktake_id>/reconciliation", methods=["GET"])
@requires_auth
def get_stocktake_reconciliation(stocktake_id: str):
    st = _load(stocktake_id)
    if st is None:
        return jsonify({"error": "Stocktake not found"}), 404
    return jsonify(reconcile(db_session, _org(), st)), 200


@stocktake_bp.route("/api/core/stocktakes/<stocktake_id>/lines/<line_id>", methods=["PUT"])
@requires_auth
def count_stocktake_line(stocktake_id: str, line_id: str):
    st = _load(stocktake_id)
    line = _line(st, line_id)
    if line is None:
        return jsonify({"error": "Line not found"}), 404
    if st.status == "done" and not can_count(st, line):
        return jsonify({"error": "This stocktake is finished"}), 409
    try:
        counted = read_json(CountStockInput).counted
    except InvalidInputError as exc:
        return exc.response()
    try:
        record_count(db_session, line, counted, _settings())
        db_session.commit()
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    return jsonify(_body(st)), 200


@stocktake_bp.route("/api/core/stocktakes/<stocktake_id>/lines/<line_id>/resolve", methods=["POST"])
@requires_auth
def resolve_stocktake_line(stocktake_id: str, line_id: str):
    st = _load(stocktake_id)
    line = _line(st, line_id)
    if line is None:
        return jsonify({"error": "Line not found"}), 404
    try:
        data = read_json(ResolveStockInput)
    except InvalidInputError as exc:
        return exc.response()
    try:
        if selected_scope() is not None:
            check_reasons(db_session, line, data.reasons)
        records = resolve_line(
            db_session,
            _org(),
            line,
            data.model_dump(mode="json")["reasons"],
            g.current_user.id,
            date.today(),
            data.different_wastage_ids,
            data.model_dump(include={"count_ref"}, exclude_unset=True),
        )
        db_session.commit()
    except WastageSinceCountError as e:
        db_session.rollback()
        return jsonify({"error": str(e), "wastage": e.wastage}), 409
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    log_action(
        "resolve_stocktake_line",
        "stocktake",
        st.id,
        {"line_id": str(line.id), "reasons": [{"reason": r.reason, "quantity": _s(r.quantity)} for r in records]},
    )
    return jsonify(_body(st)), 200


@stocktake_bp.route("/api/core/stocktakes/<stocktake_id>/complete", methods=["POST"])
@requires_auth
def complete_stocktake(stocktake_id: str):
    st = _load(stocktake_id, finishing=True)
    if st is None:
        return jsonify({"error": "Stocktake not found"}), 404
    if st.status == "done":
        return jsonify({"error": "This stocktake is already finished"}), 409
    body = serialise(db_session, st)
    if body["summary"]["not_counted"] or body["summary"]["to_resolve"]:
        return jsonify({"error": "Count every line and resolve or investigate every difference first"}), 409
    st.status = "done"
    st.completed_at = datetime.now(UTC)
    db_session.commit()
    log_action("complete_stocktake", "stocktake", st.id, body["summary"])
    return jsonify(_body(st)), 200


@stocktake_bp.route("/api/core/stocktake-settings", methods=["PUT"])
@requires_auth
def update_stocktake_settings():
    """How often to count (Customs' minimum is annual) and the bulk measurement tolerance."""
    from app.features.compliant.service import ComplianceService

    try:
        data = read_json(StocktakeSettingsInput)
    except InvalidInputError as exc:
        return exc.response()
    frequency = data.frequency
    tolerance = data.bulk_tolerance_percent
    service = ComplianceService(db_session)
    profile = service.get_profile(_org())
    if profile is None:
        return jsonify({"error": "Configure Compliant before setting a stocktake schedule"}), 409
    settings = {
        **(profile.settings or {}),
        "stocktake_frequency": frequency,
        "stocktake_bulk_tolerance_percent": _s(tolerance),
    }
    service.upsert_profile(_org(), {"settings": settings})
    log_action("update", "compliance_profile", profile.id, {"stocktake_frequency": frequency})
    return jsonify({"schedule": schedule(db_session, _org(), settings, date.today())}), 200
