"""Margin per product per month (live-cogs 8.1f-2; spec "Margins (Phase 2)").

Revenue from the sales sources, production cost from the cost engine, duty from the excise
module (costing never computes rates). Computed on read, like every cost here.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.domain.library_stock import library_output_id
from app.core.services.product_identity import mapped_products, product_outputs
from app.core.utils.time import utc_now
from app.features.costing.engine import (
    ACTUAL,
    ESTIMATED,
    PARTIAL,
    UNKNOWN,
    CostEngine,
    TooLargeError,
    _pack_signature,
    worst,
)

ZERO = Decimal("0")
CENT = Decimal("0.01")
MAX_MONTHS = 24


def month_start(day: date) -> date:
    return day.replace(day=1)


def next_month(day: date) -> date:
    return date(day.year + (day.month == 12), day.month % 12 + 1, 1)


def _m(value: Decimal | None) -> str | None:
    return None if value is None else f"{value.quantize(CENT, rounding=ROUND_HALF_UP):f}"


@dataclass
class _Row:
    product: str
    month: date
    units: Decimal = ZERO
    revenue: Decimal | None = ZERO
    cost: Decimal = ZERO
    overhead: Decimal = ZERO  # the part of ``cost`` that is overhead (8.1h; 0 unless opted in)
    statuses: list = field(default_factory=list)
    duty: Decimal | None = ZERO
    duty_tracked: bool = True
    cost_units: Decimal = ZERO  # units whose cost is known
    lines: list = field(default_factory=list)

    def add_revenue(self, value: Decimal | None) -> None:
        self.revenue = None if value is None or self.revenue is None else self.revenue + value

    def add_duty(self, value: Decimal | None) -> None:
        self.duty = None if value is None or self.duty is None else self.duty + value


class _Costs:
    """Unit costs for lots and per-product averages, one engine per report.

    A product is a workflow output id (wb NAMEID-MARGINS), never a name: its average is over the
    finished lots that carry that output id, plus its library stock's lots (the derived id of
    ``library_output_id``), which count as the product as they always have. A lot with no output id
    belongs to no product's average; it is costed only where a sale took it.
    """

    def __init__(self, db: Session, org_id: UUID, outputs=(), sold_lot_ids=(), known_outputs=()):
        """Only the reported products' lots (and the lots their sales name) are primed, so a
        tenant's unrelated production history never costs this report anything. ``known_outputs``
        are the org's products, so a library stock id sold under its own mapping folds into its bottles."""
        self.engine = CostEngine(db, org_id)
        self.db, self.org_id = db, org_id
        self._unit: dict = {}
        self._overhead: dict = {}  # lot id -> the overhead part of its unit cost (8.1h)
        self._average: dict = {}
        self._oversized: set = set()  # lots the engine ran out of budget on: never "uncosted"
        wanted_ids = {_uuid(o) for o in outputs} - {None}
        self._library_of = {library_output_id(o): o for o in {*wanted_ids, *(_uuid(o) for o in known_outputs)} if o}
        wanted = {self.product_of(o) for o in wanted_ids}
        self._lots: dict[UUID, list[InventoryItem]] = defaultdict(list)
        finished = []
        if wanted:
            finished = (
                db.query(InventoryItem)
                .filter(
                    InventoryItem.org_id == org_id,
                    InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
                    InventoryItem.source_output_id.in_(wanted | {library_output_id(o) for o in wanted}),
                )
                .all()
            )
        for item in finished:
            self._lots[self.product_of(item.source_output_id)].append(item)
        try:
            self.engine.prime({*sold_lot_ids, *(item.id for items in self._lots.values() for item in items)})
        except TooLargeError:
            # Lineage too big to load up front: cost lot by lot instead, and any lot over budget reads
            # unknown (lot() catches it) rather than the report failing.
            self.engine = self.engine.own_budget(reuse_loaded=False)  # the failed prime left rows half loaded

    def product_of(self, output_id) -> UUID | None:
        """The product an output id costs as: its own, or the bottles' for library stock."""
        output_id = _uuid(output_id)
        return self._library_of.get(output_id, output_id)

    def lot(self, item: InventoryItem) -> tuple[Decimal | None, str]:
        if item.id not in self._unit:
            try:
                cost = self.engine._solve(("lot", item.id))
            except TooLargeError:
                self._unit[item.id] = (None, UNKNOWN)
                self._oversized.add(item.id)
            else:
                unit = cost.unit_known if cost.status in (ACTUAL, ESTIMATED) else None
                self._unit[item.id] = (unit, cost.status if cost.status in (ACTUAL, ESTIMATED, PARTIAL) else UNKNOWN)
                self._overhead[item.id] = cost.unit_overhead if unit is not None else ZERO
        return self._unit[item.id]

    def unit_overhead(self, item: InventoryItem) -> Decimal:
        """The overhead part of the lot's unit cost (8.1h); 0 when off or the lot has no cost."""
        self.lot(item)
        return self._overhead.get(item.id, ZERO)

    def _averages(self, output_id) -> tuple[Decimal | None, Decimal]:
        key = self.product_of(output_id)
        if key is None:
            return None, ZERO  # no output: no lots are its, and none are borrowed by name
        if key not in self._average:
            lots = self._lots.get(key, [])
            # SaleLine identifies the output and stock units, but has no pack identity. Even a
            # depleted or unpriced lot can be the pack sold on an earlier unallocated invoice.
            if len({_pack_signature(item) for item in lots}) > 1:
                self._average[key] = (None, ZERO)
                return self._average[key]
            total, units, total_overhead = ZERO, ZERO, ZERO
            for item in lots:
                unit, status = self.lot(item)
                if item.id in self._oversized:
                    # A lot we couldn't cost might be the dear one: no average beats a wrong one.
                    total, units, total_overhead = ZERO, ZERO, ZERO
                    break
                if unit is None or status not in (ACTUAL, ESTIMATED):
                    continue
                qty = Decimal(str(item.quantity or 0))
                if not qty.is_finite() or qty <= 0:
                    continue
                weight = qty
                total += unit * weight
                total_overhead += self._overhead.get(item.id, ZERO) * weight
                units += weight
            self._average[key] = ((total / units) if units else None, (total_overhead / units) if units else ZERO)
        return self._average[key]

    def average(self, output_id) -> Decimal | None:
        """The product's average unit cost over its costed lots, weighted by their quantity."""
        return self._averages(output_id)[0]

    def average_overhead(self, output_id) -> Decimal:
        """The overhead part of ``average`` (8.1h)."""
        return self._averages(output_id)[1]

    def any_lot(self, output_id) -> InventoryItem | None:
        key = self.product_of(output_id)
        return next(iter(self._lots.get(key, [])), None) if key is not None else None


def _uuid(value) -> UUID | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, UUID) else UUID(str(value))


def report(db: Session, org_id: UUID, start: date, end: date) -> dict:
    """Months in [start, end] (each a first-of-month). Rows newest month first."""
    from app.features.compliant.modules.nz_alcohol import excise
    from app.features.compliant.service import nz_alcohol_active
    from app.features.crm.services.sales_sources import base_currency as org_base_currency
    from app.features.crm.services.sales_sources import sale_lines

    as_of = utc_now()
    duty_on = nz_alcohol_active(db, org_id)
    base_currency = org_base_currency(db, org_id)
    lines, unmapped = sale_lines(db, org_id, start, next_month(end))
    credits = _credits(db, org_id, start, next_month(end))
    linked = {sale.source_output_id for sale in lines} | {credit["source_output_id"] for credit in credits}
    outputs = product_outputs(db, org_id, include={str(output_id) for output_id in linked if output_id})
    products = _products(db, org_id, lines, credits, outputs)
    costs = _Costs(
        db,
        org_id,
        outputs=linked,
        sold_lot_ids={item.id for sale in lines for item, _units in sale.batches},
        known_outputs={entry["source_output_id"] for entry in outputs},
    )
    rows: dict[tuple[str, date], _Row] = {}

    def row_for(product: dict, day: date) -> _Row:
        key = (product["key"], month_start(day))
        if key not in rows:
            rows[key] = _Row(product=product["key"], month=month_start(day), duty_tracked=duty_on)
        return rows[key]

    duty_pairs: dict[date, list[tuple[_Row, InventoryItem, Decimal]]] = defaultdict(list)
    for sale in lines:
        row = row_for(products[sale.product_mapping_id], sale.sold_on)
        foreign = sale.currency and sale.currency.upper() != base_currency
        revenue = None if foreign else sale.revenue
        row.units += sale.units
        row.add_revenue(revenue)
        batches = []
        covered = ZERO
        for item, units in sale.batches:
            unit, status = costs.lot(item)
            covered += units
            row.statuses.append(status)
            if unit is not None:
                row.cost += units * unit
                row.overhead += units * costs.unit_overhead(item)
                row.cost_units += units
            if duty_on:
                duty_pairs[sale.sold_on].append((row, item, units))
            batches.append(
                {
                    "inventory_item_id": str(item.id),
                    "name": item.name,
                    "batch": item.supplier_batch_number,
                    "units": f"{units:f}",
                    "unit_cost": _m(unit),
                    "status": status,
                }
            )
        loose = sale.units - covered
        unbatched_status = None
        if loose > 0:
            average = costs.average(sale.source_output_id)
            unbatched_status = UNKNOWN if average is None else ESTIMATED
            if average is None:
                row.statuses.append(UNKNOWN)
            else:
                row.cost += loose * average
                row.overhead += loose * costs.average_overhead(sale.source_output_id)
                row.cost_units += loose
                row.statuses.append(ESTIMATED)
            any_lot = costs.any_lot(sale.source_output_id)
            if duty_on and any_lot is not None:
                duty_pairs[sale.sold_on].append((row, any_lot, loose))
            elif duty_on:
                row.add_duty(None)
        row.lines.append(
            {
                "reference": sale.reference,
                "sold_on": sale.sold_on.isoformat(),
                "units": f"{sale.units:f}",
                "revenue": _m(revenue),
                "unbatched_units": f"{max(loose, ZERO):f}",
                "unbatched_status": unbatched_status,  # estimated from the product's average, or unknown
                "batches": batches,
            }
        )

    measured_by_date = excise.measure_many(
        db,
        org_id,
        {on: [(item, units) for _, item, units in pairs] for on, pairs in duty_pairs.items()},
    )
    for on, pairs in duty_pairs.items():
        for (row, _, _), result in zip(pairs, measured_by_date[on], strict=True):
            value = result["duty"]
            row.add_duty(None if value is None else Decimal(value))

    sales_costs: dict[tuple[str, date], tuple[Decimal, Decimal]] = {}
    sales_overheads: dict[tuple[str, date], Decimal] = {}
    for (product_key, month), row in rows.items():
        sales_costs[(product_key, month)] = (row.cost, row.cost_units)
        sales_overheads[(product_key, month)] = row.overhead

    for credit in credits:
        product = products[credit["mapping_id"]]
        row = row_for(product, credit["date"])
        row.units -= credit["units"]
        foreign = credit["currency"] and credit["currency"].upper() != base_currency
        amount = None if foreign else credit["amount"]
        row.add_revenue(None if amount is None else -amount)
        if credit["returned_units"] > 0:
            month_key = (product["key"], month_start(credit["date"]))
            month_cost, month_units = sales_costs.get(month_key, (ZERO, ZERO))
            average = month_cost / month_units if month_units > 0 else costs.average(credit["source_output_id"])
            if average is None:
                row.statuses.append(UNKNOWN)
            else:
                row.cost -= credit["returned_units"] * average
                row.overhead -= credit["returned_units"] * (
                    sales_overheads.get(month_key, ZERO) / month_units
                    if month_units > 0
                    else costs.average_overhead(credit["source_output_id"])
                )
                row.cost_units -= credit["returned_units"]
                row.statuses.append(ESTIMATED)
        row.lines.append(
            {
                "reference": credit["reference"],
                "sold_on": credit["date"].isoformat(),
                "units": f"{-credit['units']:f}",
                "revenue": _m(None if amount is None else -amount),
                "unbatched_units": "0",
                "batches": [],
                "credit_note": True,
                "destroyed_units": f"{credit['destroyed_units']:f}",
            }
        )

    by_key = {product["key"]: product for product in products.values()}
    out = []
    for (product_key, month), row in sorted(
        rows.items(), key=lambda kv: (-kv[0][1].toordinal(), by_key[kv[0][0]]["label"].casefold(), kv[0][0])
    ):
        product = by_key[product_key]
        status = worst(*row.statuses) if row.statuses else ACTUAL
        known_cost = status not in (PARTIAL, UNKNOWN)
        cost = row.cost if known_cost else None
        tracked_duty = row.duty if row.duty_tracked else None
        margin = None
        duty_known = not row.duty_tracked or row.duty is not None  # tracked but unmeasured: no margin
        if row.revenue is not None and cost is not None and duty_known:
            margin = row.revenue - cost - (tracked_duty or ZERO)
        split = {}
        if costs.engine.include_overheads:  # 8.1h: absent unless opted in
            overhead = None if cost is None else min(max(row.overhead, ZERO), cost)
            split = {
                "materials_cost": None if cost is None else _m(cost - overhead),
                "overhead_cost": None if cost is None else _m(overhead),
            }
        out.append(
            {
                **split,
                # A label, collision-safe ("Workflow – Output"), never an id; the ids say which product it is.
                "product": product["label"],
                "source_output_id": product["source_output_id"],
                "product_mapping_id": product["product_mapping_id"],
                "needs_output": product["needs_output"],
                "month": month.strftime("%Y-%m"),
                "units": f"{row.units:f}",
                "revenue": _m(row.revenue),
                "cost": _m(cost),
                "cost_status": status,
                "duty": _m(tracked_duty),
                "duty_tracked": row.duty_tracked,
                "margin": _m(margin),
                "margin_percent": (
                    _m(margin / row.revenue * 100) if margin is not None and row.revenue not in (None, ZERO) else None
                ),
                "average_cost_per_unit": _m(cost / row.units) if cost is not None and row.units > 0 else None,
                "lines": row.lines,
            }
        )
    return {
        "from": start.strftime("%Y-%m"),
        "to": end.strftime("%Y-%m"),
        "currency": base_currency,
        "as_of": as_of.isoformat(),
        "valuation_basis": "live",
        "sales_date_basis": "document_date",
        "rows": out,
        "unmapped": _unmapped_total(unmapped, base_currency),
        "closed_months": _closed_months(db, org_id, start, end, out),
    }


def _closed_months(db: Session, org_id: UUID, start: date, end: date, rows: list[dict]) -> list[dict]:
    """Each closed month's cost of stock sold, beside what this report makes it (design review X2)."""
    from app.features.costing.closed_months import closed_months

    out = []
    for closed in closed_months(db, org_id, start, end):
        month = closed["month"].strftime("%Y-%m")
        costs = [row["cost"] for row in rows if row["month"] == month]
        here = None if None in costs else sum((Decimal(cost) for cost in costs), ZERO)
        frozen = closed["cost"].quantize(CENT, rounding=ROUND_HALF_UP)
        out.append(
            {
                "month": month,
                "closed_at": closed["closed_at"].isoformat() if closed["closed_at"] else None,
                "margins_cost": _m(here),
                "closed_cost": _m(frozen),
                "difference": None if here is None else _m(here - frozen),
                "missing_costs": closed["missing_costs"],
            }
        )
    return out


def _products(db: Session, org_id: UUID, lines, credits, outputs) -> dict:
    """``{mapping id: product}`` for the mappings the report's sales and credits matched.

    A product's ``key`` is its workflow output id; a mapping with no output is its own product,
    labelled as needing its workflow output, never folded into a same-named one. Its
    ``product_mapping_id`` says which mapping to fix; an output's is None (it may have several).
    """
    from app.features.crm.models.product_mapping import ProductMapping

    mapping_ids = {sale.product_mapping_id for sale in lines} | {credit["mapping_id"] for credit in credits}
    mapping_ids.discard(None)
    mappings = (
        db.query(ProductMapping).filter(ProductMapping.org_id == org_id, ProductMapping.id.in_(mapping_ids)).all()
        if mapping_ids
        else []
    )
    return mapped_products(db, org_id, mappings, outputs=outputs)


def _unmapped_total(unmapped, base_currency: str) -> dict:
    """Sale lines in the period that map to no product (A1): margins leave them out of the rows, so
    their ex-GST revenue is shown here, never silently dropped. Foreign-currency lines are counted in
    ``not_converted``, not added; revenue is None when any base-currency line's ex GST can't be told."""
    revenue: Decimal | None = ZERO
    not_converted = 0
    for line in unmapped:
        if line.currency and line.currency.upper() != base_currency:
            not_converted += 1
        elif line.revenue is None or revenue is None:
            revenue = None
        else:
            revenue += line.revenue
    return {"revenue": _m(revenue), "lines": len(unmapped), "not_converted": not_converted}


def _credits(db: Session, org_id: UUID, start: date, end: date) -> list[dict]:
    """Authorised/paid sales credit notes on mapped lines, dated in [start, end).

    ``returned_units`` are the ones that came back as stock, so their cost comes off the sale.
    ``destroyed_units`` came back destroyed: that stock is gone, so its cost stays in the margin
    (wb COGS-DESTROYED-RETURNS). The month close agrees, by leaving the sale's cost as it was.
    """
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.sales_return import SalesReturn
    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
    from app.features.crm.services.sales_returns import credited_units_per_line, returned_on_copies

    returned = (
        db.query(
            SalesReturn.org_id.label("org_id"),
            SalesReturn.credit_note_line_id.label("line_id"),
            func.sum(SalesReturn.quantity).label("quantity"),
            func.sum(case((SalesReturn.condition == "destroyed", SalesReturn.quantity), else_=0)).label("destroyed"),
        )
        .filter(SalesReturn.org_id == org_id, SalesReturn.credit_note_line_id.isnot(None))
        .group_by(SalesReturn.org_id, SalesReturn.credit_note_line_id)
        .subquery()
    )
    rows = (
        db.query(
            XeroCreditNoteLine,
            XeroCreditNote,
            ProductMapping,
            func.coalesce(returned.c.quantity, 0),
            func.coalesce(returned.c.destroyed, 0),
        )
        .join(
            XeroCreditNote,
            (XeroCreditNote.org_id == XeroCreditNoteLine.org_id)
            & (XeroCreditNote.id == XeroCreditNoteLine.credit_note_id),
        )
        .join(
            ProductMapping,
            (ProductMapping.org_id == XeroCreditNoteLine.org_id)
            & (ProductMapping.id == XeroCreditNoteLine.product_mapping_id),
        )
        .outerjoin(
            returned,
            (returned.c.org_id == XeroCreditNoteLine.org_id) & (returned.c.line_id == XeroCreditNoteLine.id),
        )
        .filter(
            XeroCreditNoteLine.org_id == org_id,
            XeroCreditNoteLine.is_current.is_(True),
            XeroCreditNote.status.in_(("AUTHORISED", "PAID")),
            XeroCreditNote.overlap.is_(None),
            XeroCreditNote.date >= start,
            XeroCreditNote.date < end,
        )
        .all()
    )
    lines_by_note: dict[UUID, list[XeroCreditNoteLine]] = defaultdict(list)
    note_ids = {note.id for _line, note, *_ in rows}
    if note_ids:
        for credit_line in (
            db.query(XeroCreditNoteLine)
            .filter(
                XeroCreditNoteLine.org_id == org_id,
                XeroCreditNoteLine.credit_note_id.in_(note_ids),
                XeroCreditNoteLine.is_current.is_(True),
            )
            .all()
        ):
            lines_by_note[credit_line.credit_note_id].append(credit_line)
    out = []
    on_copies = returned_on_copies(db, org_id)
    stock_on_copies = returned_on_copies(db, org_id, stock_only=True) if on_copies else {}
    for line, note, mapping, returned_quantity, destroyed_quantity in rows:
        quantity = Decimal(str(line.quantity or 0))
        if not quantity.is_finite() or quantity <= 0:
            continue
        units = quantity * credited_units_per_line(line, mapping)
        back = Decimal(str(returned_quantity)) + on_copies.get(line.id, ZERO)
        back = min(back, units)  # returns are recorded in stock units
        in_stock = Decimal(str(returned_quantity)) - Decimal(str(destroyed_quantity))
        returned_units = min(in_stock + stock_on_copies.get(line.id, ZERO), back)
        from app.features.crm.services.sales_sources import _ex_gst, _tax_inclusive

        raw_fields = note.raw_fields or {}
        note_line_rows = lines_by_note[note.id]
        line_amounts = raw_fields.get("line_amounts") or {
            credit_line.line_key: credit_line.line_amount for credit_line in note_line_rows
        }
        note_lines = [SimpleNamespace(line_amount=amount) for amount in line_amounts.values()]
        inclusive = _tax_inclusive(SimpleNamespace(sub_total=raw_fields.get("sub_total"), total=note.total), note_lines)
        line_taxes = raw_fields.get("line_tax_amounts") or {}
        line_tax = line_taxes.get(line.line_key)
        if inclusive and line_tax is None and len(line_amounts) == 1:
            # One line: the note's tax is that line's. With several lines and no per-line tax (synced
            # before it was kept), any split could put GST on the wrong product, so the revenue stays
            # untracked until the next sync backfills each line's tax.
            line_tax = raw_fields.get("total_tax")
        amount = None if line.line_amount is None else Decimal(str(line.line_amount))
        has_tax_snapshot = "line_tax_amounts" in raw_fields or "total_tax" in raw_fields
        if amount is not None and inclusive and has_tax_snapshot:
            amount = _ex_gst(SimpleNamespace(line_amount=amount, tax_amount=line_tax), inclusive)
        out.append(
            {
                "source_output_id": mapping.biz_e_source_output_id,
                "mapping_id": mapping.id,
                "date": note.date,
                "reference": note.number or "Unnumbered credit note",
                "units": units,
                "returned_units": returned_units,
                "destroyed_units": back - returned_units,
                "amount": amount,
                "currency": note.currency,
            }
        )
    return out
