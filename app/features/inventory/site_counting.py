"""Stocktakes for someone whose role is limited to some sites (S2S-SITES-STAFF, docs/staff-site-role-foundations.md).

A count is of one site and never changes site, so its stored site answers for the count, its lines and its
differences. A count of another site, or of the whole business (from before sites were on), is answered exactly as
one that doesn't exist.
"""

from __future__ import annotations

from datetime import date
from uuid import UUID

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.stocktake import Stocktake
from app.core.db.site_operations import resolve_site
from app.core.security.staff_site_scope import StaffSiteScope
from app.features.inventory.site_places import check_place, same_side
from app.features.inventory.site_recording import current_scope


def own_count(session, scope: StaffSiteScope, stocktake_id: UUID) -> Stocktake | None:
    """The count when it is of one of the person's sites, else None."""
    count = (
        session.query(Stocktake).filter(Stocktake.org_id == scope.org_id, Stocktake.id == stocktake_id).one_or_none()
    )
    return count if count is not None and scope.permits(count.site_id) else None


def locked_own_count(session, scope: StaffSiteScope, stocktake_id: UUID) -> Stocktake | None:
    """``own_count`` for a write: their sites as they are now, held steady for the rest of the transaction."""
    count = own_count(session, current_scope(session, scope), stocktake_id)
    if count is not None:
        resolve_site(session, scope.org_id, count.site_id)  # an archived site takes no more records
    return count


def check_reasons(session, line, reasons) -> None:
    """Refuse a place that isn't at the counted lot's site, or is across the licensed area's boundary from it."""
    item = session.get(InventoryItem, line.inventory_item_id)
    for part in reasons:
        if part.location_id:
            check_place(session, item, part.location_id, part.occurred_on or date.today())


def with_own_places(session, count: Stocktake, body: dict) -> dict:
    """``body`` with, on each line, the places its stock could be found in or come back from: those ``check_reasons``
    allows today."""
    allowed: dict = {}
    for line in body["lines"]:
        here = line["place_id"]
        if here not in allowed:
            allowed[here] = [
                place["id"]
                for place in body["places"]
                if place["id"] != here
                and same_side(
                    session, count.org_id, count.site_id, UUID(here) if here else None, UUID(place["id"]), date.today()
                )
            ]
        line["place_ids"] = allowed[here]
    return body
