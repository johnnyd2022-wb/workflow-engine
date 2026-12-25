"""Margins beside the closed accounts (design review X2).

Margins date a sale by its invoice and cost it from today's records. A closed month's stock value dates
it by the day the stock left, at the cost when the month was closed, and never moves. Margins also take
every credited return that is still stock off the cost, while the close takes off only goods put back into
the batch they were sold from: damaged or moved goods are a lot of their own, booked as stock added. Both are
right, so neither is changed to match: for each closed month this gives the two costs and the gap between them.

Goods returned destroyed come off neither: the sale's cost already carries the loss. The close also books them
as a lot added and wasted at once, which nets to nothing, so its wastage isn't a second loss to add on.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.features.costing.models import StockValueMovement, StockValueSnapshot
from app.features.costing.stock_value import CLOSED

ZERO = Decimal("0")


def closed_months(db: Session, org_id: UUID, start: date, end: date) -> list[dict]:
    """Closed months in [start, end] (each a first-of-month), newest first, with the cost of the stock
    sold in each as it was fixed. A month needs its own closed month end and the one before it: without
    both, what left during exactly that month isn't known, so the month is left out."""
    snapshots = (
        db.query(StockValueSnapshot)
        .filter(StockValueSnapshot.org_id == org_id, StockValueSnapshot.as_of_date >= start - timedelta(days=1))
        .order_by(StockValueSnapshot.cutoff_at)
        .all()
    )
    ends = {s.as_of_date: s for s in snapshots if s.kind == "month_end"}
    found = []
    for last_day, closing in ends.items():
        month = last_day.replace(day=1)
        opening = ends.get(month - timedelta(days=1))
        if opening is None or not start <= month <= end:
            continue
        # A snapshot taken by hand mid-month holds that part of the month's movements.
        parts = [s for s in snapshots if opening.cutoff_at < s.cutoff_at <= closing.cutoff_at]
        if all(s.status == CLOSED for s in [opening, *parts]):
            found.append((month, closing, [s.id for s in parts]))
    if not found:
        return []
    sold = defaultdict(list)
    wanted = [snapshot_id for _month, _closing, ids in found for snapshot_id in ids]
    movements = (
        db.query(StockValueMovement)
        .filter(
            StockValueMovement.org_id == org_id,
            StockValueMovement.kind == "sale",
            StockValueMovement.snapshot_id.in_(wanted),
        )
        .all()
    )
    for movement in movements:
        sold[movement.snapshot_id].append(movement)
    out = []
    for month, closing, ids in sorted(found, key=lambda entry: entry[0], reverse=True):
        movements = [movement for snapshot_id in ids for movement in sold[snapshot_id]]
        out.append(
            {
                "month": month,
                "closed_at": closing.closed_at,
                "cost": -sum((Decimal(str(m.value)) for m in movements), ZERO),
                # The close values stock with no known cost at nothing, so the cost here is too low.
                "missing_costs": any(m.quantity and not m.unit_cost for m in movements),
            }
        )
    return out
