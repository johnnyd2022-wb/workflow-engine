"""Stocktakes for someone whose role is limited to some sites (S2S-SITES-STAFF, docs/staff-site-role-foundations.md).

A count is of one site and never changes site, so its stored site answers for the count, its lines and its
differences. A count of another site, or of the whole business (from before sites were on), is answered exactly as
one that doesn't exist.
"""

from __future__ import annotations

from uuid import UUID

from app.core.db.models.stocktake import Stocktake
from app.core.db.site_operations import resolve_site
from app.core.security.staff_site_scope import StaffSiteScope
from app.features.inventory.site_recording import current_scope

# These two move stock between places, which can take it out of a licensed area.
_MOVES = frozenset({"found_elsewhere", "returned"})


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


def check_reasons(reasons) -> None:
    """Refuse a reason that names a place: whether the place exists, and where, isn't theirs to learn."""
    if any(part.reason in _MOVES or part.location_id for part in reasons):
        raise ValueError("Your role can't record stock moving between places. Ask someone who works at every site.")
