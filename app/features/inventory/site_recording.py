"""Recording stock for someone whose role is limited to some sites (S2S-SITES-STAFF, docs/staff-site-role-foundations.md).

They can add a delivery at one of their sites and correct the count of a lot there. The site always comes from
the role and the stored lot, never from the request alone. These functions leave the organisation locked for the
rest of the transaction, so a role change either waits for the write or is seen by it.
"""

from __future__ import annotations

from uuid import UUID

from flask import g

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.organisation import Organisation
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.site_operations import resolve_site
from app.core.security import staff_site_roles
from app.core.security.access_policy import still_permitted
from app.core.security.staff_site_scope import StaffSiteScope, load_staff_site_scope

# What a delivery is. Everything else a full receipt takes reaches past the person's own sites: a barcode is one lot
# across the whole business, a source names a batch, and costs and purchases belong to all of it.
_DELIVERY_FIELDS = frozenset(
    {
        "name",
        "quantity",
        "unit",
        "inventory_type",
        "supplier",
        "supplier_batch_number",
        "purchase_date",
        "expiry_date",
        "pack",
        "site_id",
        "source_method",
    }
)


def current_scope(session, scope: StaffSiteScope) -> StaffSiteScope:
    """The person's sites now, held steady: roles, their permissions and site grants change under a lock this one
    waits for. No site at all if their role no longer allows this request."""
    session.query(Organisation.id).filter(Organisation.id == scope.org_id).with_for_update(read=True).one()
    now = load_staff_site_scope(session, scope.org_id, scope.user_id)
    if now.mode != "deny" and not still_permitted(session, now):
        return StaffSiteScope(scope.org_id, scope.user_id, "deny", reason="permission_removed")
    return now


def every_site_still(session) -> bool:
    """False when someone who worked at every site as this request began no longer does, or may no longer do this. For a write that
    isn't limited to some sites; the organisation is left locked, as in ``current_scope``."""
    scope = getattr(g, "staff_site_scope", None)
    if not staff_site_roles.SELECTED_SITE_ROLES_ACTIVE or scope is None or scope.mode != "all":
        return True
    return current_scope(session, scope) == scope


def chosen_site(session, scope: StaffSiteScope, site_id: UUID | None) -> UUID:
    """The one of their sites a new record goes to. ``ValueError`` when it must be chosen, or isn't theirs."""
    now = current_scope(session, scope)
    if site_id is None and len(now.site_ids) == 1:
        (site_id,) = now.site_ids
    # Another site and one that doesn't exist get the same answer.
    if site_id is None or not now.permits(site_id):
        raise ValueError("Choose one of your sites.")
    return resolve_site(session, scope.org_id, site_id)


def delivery_site(session, scope: StaffSiteScope, payload) -> UUID:
    """The site a new delivery goes to. ``ValueError`` with words for the person when it can't be recorded."""
    sent = {name: getattr(payload, name) for name in payload.model_fields_set}
    asked = {name for name, value in sent.items() if value is not None and value is not False and value != ""}
    if asked - _DELIVERY_FIELDS or payload.inventory_type != InventoryType.RAW_MATERIAL:
        raise ValueError("Your role can only add deliveries of raw materials.")
    return chosen_site(session, scope, payload.site_id)


class NotTheirLotError(Exception):
    """A lot at another site, or none at all: the person is told the same for both."""


def only_own_lots(session, scope: StaffSiteScope):
    """A check for something that locks the lots itself: ``NotTheirLotError`` unless the one it is given is at one of the
    person's sites. Their sites are held steady from now, before any stock is locked."""
    now = current_scope(session, scope)

    def check(item: InventoryItem | None) -> None:
        if item is None or not now.permits(item.site_id):
            raise NotTheirLotError
        resolve_site(session, scope.org_id, item.site_id)  # an archived site takes no more records

    return check


def own_lot(session, scope: StaffSiteScope, item_id: UUID) -> InventoryItem | None:
    """The lot, locked, when it is at one of the person's sites. None for any other, as if it didn't exist.

    Only for a change to this lot alone. Something that changes others as well has to lock them all together:
    use ``only_own_lots``."""
    theirs = only_own_lots(session, scope)
    item = InventoryRepository(session).get_inventory_item_by_id_for_update(item_id, scope.org_id)
    try:
        theirs(item)
    except NotTheirLotError:
        return None
    return item
