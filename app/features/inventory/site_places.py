"""Moving stock between places for someone whose role is limited to some sites (S2S-SITES-STAFF,
docs/staff-site-role-foundations.md).

They move stock around inside one of their sites, never across the licensed area's boundary: that changes excise, so
it stays with people who work at every site. Which licence a place is under is the compliance register's answer
(``licensed_areas``); where there is no register, each place's own flag says whether it is inside.
"""

from __future__ import annotations

from datetime import date
from uuid import UUID

from app.core.db.models.stock_location import StockLocation
from app.features.compliant.platform.licensed_areas import same_licence_places

NOT_HERE = "Choose a place at this site."
BOUNDARY = "That would cross the licensed area's boundary. Ask someone who works at every site."


def _place(session, org_id: UUID, site_id: UUID, location_id: UUID) -> StockLocation | None:
    """A place people keep stock in at this site. None for a stocktake's write-off place."""
    return (
        session.query(StockLocation)
        .filter(
            StockLocation.id == location_id,
            StockLocation.org_id == org_id,
            StockLocation.site_id == site_id,
            StockLocation.system_kind.is_(None),
        )
        .one_or_none()
    )


def same_side(session, org_id: UUID, site_id: UUID, here: UUID | None, there: UUID | None, on: date) -> bool:
    """Whether two places at one site (None is its main area) are on the same side of the boundary on that day."""
    decided = same_licence_places(session, org_id, site_id, here, there, on)
    if decided is not None:
        return decided

    def inside(location_id):
        if location_id is None:
            return True
        place = _place(session, org_id, site_id, location_id)
        return bool(place and place.inside_licensed_area)

    return inside(here) == inside(there)


def check_place(session, item, location_id: UUID | None, moved_on: date) -> None:
    """``ValueError`` unless stock can go between where ``item`` is and ``location_id``, at the lot's own site.

    A place at another site and one that doesn't exist get the same answer. The day of the move and today must both
    allow it, so a date from before a licence began isn't a way round the boundary.
    """
    if location_id is not None and _place(session, item.org_id, item.site_id, location_id) is None:
        raise ValueError(NOT_HERE)
    for day in {moved_on, date.today()}:
        if not same_side(session, item.org_id, item.site_id, item.location_id, location_id, day):
            raise ValueError(BOUNDARY)
