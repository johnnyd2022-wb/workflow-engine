"""Stock locations and moves between them (plan 2.1).

Customs taxes alcohol when it leaves the licensed (Customs-controlled) area, so stock
needs a place. Lots with no location are in the main licensed area. Moving part of a lot
creates a new lot at the destination with the same batch and lineage; moving it out of
the licensed area is an excise removal on the move date.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from flask import Blueprint, g, jsonify
from pydantic import Field, StringConstraints
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.security.permissions import requires_auth
from app.core.security.staff_site_scope import selected_scope
from app.core.utils.log_action import log_action
from app.features.inventory.site_places import check_place
from app.features.inventory.site_recording import NotTheirLotError, every_site_still, only_own_lots
from app.utils.request_validation import CleanName, InvalidInputError, JsonInput, read_json

stock_locations_bp = Blueprint("stock_locations", __name__)
MAIN_PLACE = "Licensed area (main)"  # what stock with no place is called


class CreateLocationInput(JsonInput):
    name: Annotated[CleanName, StringConstraints(max_length=120)]
    inside_licensed_area: bool = False
    site_id: UUID | None = None


class MoveStockInput(JsonInput):
    quantity: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=4)]
    to_location_id: UUID | Literal[""] | None = None
    occurred_on: date | Literal[""] | None = None
    note: Annotated[str, StringConstraints(max_length=500, pattern=r"^[^\x00]*$")] | None = None


def place_labels(session, org_id: UUID, locations: dict, *, outside_suffix: str = "") -> dict:
    """{location_id: what to call it}: its name, told apart when two places share one.

    Names are only labels: two places (at different sites, or a system place and a person's own)
    can read the same. A clash takes the site's name, then a number, so a picker never shows two
    identical entries. Never an id.
    """
    by_name: dict = {}
    labels = {}
    for loc in sorted(locations.values(), key=lambda loc: (loc.created_at is None, loc.created_at, loc.id)):
        suffix = "" if loc.inside_licensed_area else outside_suffix
        labels[loc.id] = loc.name.strip() + suffix
        by_name.setdefault(labels[loc.id].casefold(), []).append(loc)
    main = MAIN_PLACE.casefold()
    by_name.setdefault(main, [])
    clashing = [(key, group) for key, group in by_name.items() if len(group) + (key == main) > 1]
    site_ids = {loc.site_id for _, group in clashing for loc in group if loc.site_id}
    sites = (
        dict(session.query(Site.id, Site.name).filter(Site.org_id == org_id, Site.id.in_(site_ids)).all())
        if site_ids
        else {}
    )
    taken = set(by_name)
    for key, group in clashing:
        site_names = [sites.get(loc.site_id) for loc in group]
        by_site = key != main and len(set(site_names)) == len(group) and all(site_names)
        base_owner = next((loc for loc in group if not loc.system_kind), None) if key != main else None
        for n, loc in enumerate(group, start=2 if key == main else 1):
            suffix = "" if loc.inside_licensed_area else outside_suffix
            name = loc.name.strip()
            if by_site:
                detail = sites[loc.site_id]
            elif loc.system_kind:
                detail = "stocktake"
            elif loc is not base_owner:
                detail = str(max(n, 2))
            else:
                continue
            label = f"{name} ({detail}){suffix}"
            while label.casefold() in taken:
                n += 1
                label = f"{name} ({detail} {n}){suffix}"
            labels[loc.id] = label
            taken.add(label.casefold())
    return labels


def _org_id() -> UUID:
    return UUID(g.org_id)


def _serialise(loc: StockLocation, label: str | None = None, picker_label: str | None = None) -> dict:
    return {
        "id": str(loc.id),
        "name": loc.name,
        # The name, told apart from any other place called the same (place_labels).
        "label": label or loc.name,
        "picker_label": picker_label or loc.name + ("" if loc.inside_licensed_area else " (outside)"),
        # A place the system made for itself (the stocktake's write-off places).
        "system_place": bool(loc.system_kind),
        "inside_licensed_area": bool(loc.inside_licensed_area),
        "is_active": bool(loc.is_active),
        "site_id": str(loc.site_id) if loc.site_id else None,
    }


@stock_locations_bp.route("/api/core/stock-locations", methods=["GET"])
@requires_auth
def list_locations():
    rows = (
        db_session.query(StockLocation)
        .filter(StockLocation.org_id == _org_id())
        .order_by(StockLocation.name.asc())
        .all()
    )
    locations = {r.id: r for r in rows}
    labels = place_labels(db_session, _org_id(), locations)
    picker_labels = place_labels(db_session, _org_id(), locations, outside_suffix=" (outside)")
    return jsonify(
        {
            "locations": [_serialise(r, labels[r.id], picker_labels[r.id]) for r in rows],
            "default": {"id": None, "name": MAIN_PLACE, "inside_licensed_area": True},
        }
    ), 200


@stock_locations_bp.route("/api/core/stock-locations", methods=["POST"])
@requires_auth
def create_location():
    try:
        data = read_json(CreateLocationInput)
    except InvalidInputError as exc:
        return exc.response()
    name = data.name
    loc = StockLocation(
        org_id=_org_id(),
        name=name,
        inside_licensed_area=data.inside_licensed_area,
        site_id=getattr(g, "validated_site_id", None),
    )
    db_session.add(loc)
    # The site guard fills in the default site on flush; the name is unique within that site.
    try:
        db_session.flush()
    except IntegrityError:
        db_session.rollback()
        return jsonify({"error": "This site already has an area with that name"}), 409
    db_session.commit()
    log_action("create", "stock_location", loc.id, {"name": name, "inside_licensed_area": loc.inside_licensed_area})
    return jsonify(_serialise(loc)), 201


@stock_locations_bp.route("/api/core/inventory/<item_id>/move", methods=["POST"])
@requires_auth
def move_stock(item_id: str):
    try:
        item_uuid = UUID(item_id)
    except ValueError:
        return InvalidInputError({"item_id": "Enter a valid item ID."}).response()
    try:
        data = read_json(MoveStockInput)
    except InvalidInputError as exc:
        return exc.response()
    to_location_id = data.to_location_id or None
    occurred_on = data.occurred_on or date.today()
    scope, may_move = selected_scope(), None
    try:
        if scope is not None:
            theirs = only_own_lots(db_session, scope)

            def may_move(item):
                theirs(item)
                check_place(db_session, item, to_location_id, occurred_on)

        elif not every_site_still(db_session):
            db_session.rollback()
            return jsonify({"error": "Your site access changed. Reload the page and try again."}), 403
        new_item, transfer = InventoryRepository(db_session).move_lot(
            _org_id(),
            item_uuid,
            data.quantity,
            to_location_id,
            occurred_on,
            data.note,
            user_id=g.current_user.id,
            commit=False,
            may_move=may_move,
        )
        db_session.commit()
    except NotTheirLotError:
        db_session.rollback()
        return jsonify({"error": "Stock not found"}), 404
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    log_action(
        "move",
        "inventory_item",
        item_uuid,
        {"to_item_id": str(new_item.id), "quantity": str(transfer.quantity), "direction": transfer.direction},
    )
    return jsonify(
        {
            "moved_item_id": str(new_item.id),
            "direction": transfer.direction,
            "excise_removal": transfer.direction == "out",
        }
    ), 201
