"""Member offers (HUB-OFFERS): producers publish, members browse and ask to order."""

from __future__ import annotations

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub import core_bridge
from app.features.hub.models import HubBusinessProfile, HubMember, HubOffer, HubOrderRequest
from app.features.hub.services import cursor
from app.features.hub.services.common import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
    business_card,
    business_map,
    cards_for,
    iso,
    notify,
    parse_id,
)
from app.features.hub.services.liveness import (
    live_business_orgs_select,
    pillar_on_clause,
    pillar_on_for,
    publishers_of,
)
from app.features.hub.services.membership import Viewer
from app.observability import get_logger

logger = get_logger(__name__)

EDITABLE = (
    "title kind product_name product_details pack_size price currency regular_price availability "
    "quantity_available eligibility eligibility_note starts_at expires_at ordering_terms delivery_terms "
    "order_mode checkout_url product_output_id stock_visibility empty_action"
).split()


def state_of(offer: HubOffer, now=None, *, listing=None) -> str:
    now = now or utc_now()
    if offer.removed_at is not None:
        return "removed"
    if offer.status != "live":
        return offer.status
    if offer.expires_at is not None and offer.expires_at <= now:
        return "expired"
    if offer.starts_at is not None and offer.starts_at > now:
        return "scheduled"
    if listing is not None and listing.quantity <= 0:
        return "paused" if offer.empty_action == "pause" else "sold_out"
    return "live"


def serialize(offer: HubOffer, profile, *, mine: bool, listing=None, editor=False) -> dict:
    data = {
        "id": str(offer.id),
        "title": offer.title,
        "kind": offer.kind,
        "state": state_of(offer, listing=listing),
        "product_name": offer.product_name,
        "product_details": offer.product_details,
        "pack_size": offer.pack_size,
        "price": str(offer.price),
        "currency": offer.currency,
        "regular_price": str(offer.regular_price) if offer.regular_price is not None else None,
        "availability": offer.availability,
        "quantity_available": offer.quantity_available,
        "eligibility": offer.eligibility,
        "eligibility_note": offer.eligibility_note,
        "starts_at": iso(offer.starts_at),
        "expires_at": iso(offer.expires_at),
        "ordering_terms": offer.ordering_terms,
        "delivery_terms": offer.delivery_terms,
        "order_mode": offer.order_mode,
        "checkout_url": offer.checkout_url if offer.order_mode == "checkout_link" else None,
        "business": business_card(profile),
        "mine": mine,
        "created_at": iso(offer.created_at),
    }
    if listing is not None:
        qty = listing.quantity
        data["availability"] = None
        data["quantity_available"] = None
        if offer.stock_visibility == "exact":
            data["availability"] = f"{format(qty.normalize(), 'f')} {listing.unit} available"
            data["quantity_available"] = int(qty) if qty == int(qty) else float(qty)
        elif offer.stock_visibility == "status":
            data["availability"] = "Sold out" if qty <= 0 else "Low stock" if qty <= 5 else "In stock"
        if data["availability"] is not None:
            data["stock_rule"] = core_bridge.STOCK_RULE
        if listing.image:
            data["image_url"] = f"/api/hub/offers/{offer.id}/image"
        if data["state"] != "live":
            data["checkout_url"] = None if not mine else data["checkout_url"]
        if editor:
            data.update(
                product_output_id=str(offer.product_output_id),
                stock_visibility=offer.stock_visibility,
                empty_action=offer.empty_action,
            )
    return data


def _one(db, viewer, offer, profile):
    mine = offer.org_id == viewer.org_id
    return serialize(
        offer,
        profile,
        mine=mine,
        listing=core_bridge.listings(db, [offer]).get(offer.id),
        editor=mine and viewer.can("inventory.view") and viewer.can("hub.publish"),
    )


def _check(values: dict) -> None:
    mode = values.get("order_mode")
    if mode == "checkout_link" and not values.get("checkout_url"):
        raise InvalidError("Add the checkout link, or take order requests instead.")
    if mode == "order_request":
        values["checkout_url"] = None
    starts, expires = values.get("starts_at"), values.get("expires_at")
    if starts and expires and expires <= starts:
        raise InvalidError("The offer must end after it starts.")
    if values.get("eligibility") == "all_members":
        values["eligibility_note"] = values.get("eligibility_note") or None


def _own(db: Session, viewer: Viewer, offer_id) -> HubOffer:
    offer = db.get(HubOffer, parse_id(offer_id))
    if offer is None or offer.org_id != viewer.org_id or offer.removed_at is not None:
        raise NotFoundError("Offer not found.")
    return offer


def _require_publisher(viewer: Viewer) -> None:
    if not viewer.can("hub.publish"):
        raise ForbiddenError("Your role can't publish offers for your business.")
    if not viewer.speaks_for_business:
        raise ForbiddenError("People with an access end date can't publish offers for the business.")


def products(db, viewer):
    _require_publisher(viewer)
    return core_bridge.choices(db, viewer.org_id) if viewer.can("inventory.view") else []


def _check_link(db, viewer, values, existing=None):
    output = values.get("product_output_id")
    if output:
        publication_changed = existing is None or any(
            values.get(key) != getattr(existing, key)
            for key in ("product_output_id", "stock_visibility", "empty_action")
        )
        if publication_changed and not viewer.can("inventory.view"):
            raise ForbiddenError("Inventory access is required to link stock.")
        core_bridge.validate(db, viewer.org_id, output)
        values["quantity_available"] = values["availability"] = None
        values["stock_visibility"] = values.get("stock_visibility") or "status"
        values["empty_action"] = values.get("empty_action") or "sold_out"
    else:
        values["stock_visibility"] = values["empty_action"] = None


def create(db: Session, viewer: Viewer, values: dict) -> dict:
    _require_publisher(viewer)
    _check_link(db, viewer, values)
    _check(values)
    publish = values.pop("publish", True)
    offer = HubOffer(org_id=viewer.org_id, created_by=viewer.id, **{k: values.get(k) for k in EDITABLE})
    offer.status = "live" if publish else "draft"
    offer.published_at = utc_now() if publish else None
    db.add(offer)
    db.commit()
    logger.info("hub.offer_created", offer_id=str(offer.id), org_id=str(viewer.org_id), status=offer.status)
    return _one(db, viewer, offer, _profile(db, viewer.org_id))


def update(db: Session, viewer: Viewer, offer_id, values: dict) -> dict:
    _require_publisher(viewer)
    offer = _own(db, viewer, offer_id)
    merged = {k: getattr(offer, k) for k in EDITABLE} | {k: v for k, v in values.items() if k in EDITABLE}
    _check_link(db, viewer, merged, existing=offer)
    _check(merged)
    for key in EDITABLE:
        setattr(offer, key, merged.get(key))
    db.commit()
    logger.info("hub.offer_updated", offer_id=str(offer.id), org_id=str(viewer.org_id))
    return _one(db, viewer, offer, _profile(db, viewer.org_id))


def set_status(db: Session, viewer: Viewer, offer_id, status: str) -> dict:
    _require_publisher(viewer)
    offer = _own(db, viewer, offer_id)
    offer.status = status
    if status == "live":
        offer.published_at = offer.published_at or utc_now()
        offer.withdrawn_at = None
        if offer.expires_at is not None and offer.expires_at <= utc_now():
            raise ConflictError("This offer has expired. Change its end date to relist it.")
    elif status == "withdrawn":
        offer.withdrawn_at = utc_now()
    db.commit()
    logger.info("hub.offer_status_changed", offer_id=str(offer.id), status=status)
    return _one(db, viewer, offer, _profile(db, viewer.org_id))


def _profile(db: Session, org_id):
    return db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id == org_id).first()


def _visible_to_members(query, now):
    return query.filter(
        HubOffer.status == "live",
        HubOffer.removed_at.is_(None),
        or_(HubOffer.expires_at.is_(None), HubOffer.expires_at > now),
        or_(HubOffer.starts_at.is_(None), HubOffer.starts_at <= now),
        HubOffer.org_id.in_(live_business_orgs_select()),
        pillar_on_clause(HubOffer.org_id, "offers"),
    )


def browse(db: Session, viewer: Viewer, *, kind=None, business=None, q=None, mine=False, after=None, limit=20) -> dict:
    now = utc_now()
    query = db.query(HubOffer)
    if mine:
        query = query.filter(HubOffer.org_id == viewer.org_id, HubOffer.removed_at.is_(None))
    else:
        query = _visible_to_members(query, now)
    if kind:
        query = query.filter(HubOffer.kind == kind)
    if business:
        profile = db.get(HubBusinessProfile, parse_id(business))
        if profile is None:
            return {"offers": [], "next": None}
        query = query.filter(HubOffer.org_id == profile.org_id)
    if q:
        like = f"%{q.replace('%', r'\%').replace('_', r'\_')}%"
        query = query.filter(or_(HubOffer.title.ilike(like), HubOffer.product_name.ilike(like)))
    query = cursor.older_than(query, HubOffer, after)
    rows = query.order_by(HubOffer.created_at.desc(), HubOffer.id.desc()).limit(limit + 1).all()
    rows, nxt = cursor.page(rows, limit)
    live = core_bridge.listings(db, rows)
    profiles = business_map(db, {r.org_id for r in rows})
    return {
        "offers": [
            serialize(r, profiles.get(r.org_id), mine=r.org_id == viewer.org_id, listing=live.get(r.id)) for r in rows
        ],
        "next": nxt,
    }


def _readable(db: Session, viewer: Viewer, offer_id) -> HubOffer:
    offer = db.get(HubOffer, parse_id(offer_id))
    if offer is None or offer.removed_at is not None:
        raise NotFoundError("Offer not found.")
    mine = offer.org_id == viewer.org_id
    if not mine:
        # Other members see live, scheduled-past and expired offers (expired reads as expired),
        # never drafts or withdrawn ones, and nothing from a business that left Hub.
        if offer.status != "live" or not pillar_on_for(db, offer.org_id, "offers"):
            raise NotFoundError("Offer not found.")
        if offer.starts_at is not None and offer.starts_at > utc_now():
            raise NotFoundError("Offer not found.")
    return offer


def get(db: Session, viewer: Viewer, offer_id) -> dict:
    offer = _readable(db, viewer, offer_id)
    return _one(db, viewer, offer, _profile(db, offer.org_id))


def image(db, viewer, offer_id):
    content = core_bridge.image(db, _readable(db, viewer, offer_id))
    if content is None:
        raise NotFoundError("Offer image not found.")
    return content


def live_offer_of_viewer(db: Session, viewer: Viewer, offer_id) -> HubOffer:
    offer = db.get(HubOffer, parse_id(offer_id))
    if offer is None or offer.org_id != viewer.org_id or state_of(offer) != "live":
        raise InvalidError("Link one of your business's live offers.")
    return offer


# --- order requests -----------------------------------------------------------------------------


def _serialize_request(req: HubOrderRequest, offer: HubOffer, cards: dict, profiles: dict) -> dict:
    return {
        "id": str(req.id),
        "offer": {"id": str(offer.id), "title": offer.title, "business": business_card(profiles.get(offer.org_id))},
        "requester": cards.get(req.requester_id),
        "quantity": req.quantity,
        "message": req.message,
        "status": req.status,
        "seller_note": req.seller_note,
        "created_at": iso(req.created_at),
    }


def request_order(db: Session, viewer: Viewer, offer_id, quantity: int, message: str | None) -> dict:
    offer = db.get(HubOffer, parse_id(offer_id))
    if offer is None or offer.removed_at is not None or offer.status != "live":
        raise NotFoundError("Offer not found.")
    if not pillar_on_for(db, offer.org_id, "offers"):
        raise NotFoundError("Offer not found.")
    if offer.org_id == viewer.org_id:
        raise ConflictError("This is your own business's offer.")
    listing = core_bridge.listings(db, [offer]).get(offer.id)
    state = state_of(offer, listing=listing)
    if state != "live":
        raise ConflictError("This offer isn't open for orders." if state != "expired" else "This offer has expired.")
    if offer.order_mode != "order_request":
        raise ConflictError("Order this through the producer's checkout link.")
    # Hidden and coarse modes must not become an exact count oracle through order requests.
    if listing and offer.stock_visibility == "exact" and quantity > listing.quantity:
        raise InvalidError("This request exceeds the available quantity.")
    if offer.quantity_available is not None and quantity > offer.quantity_available:
        raise InvalidError(f"Only {offer.quantity_available} available.")
    req = HubOrderRequest(
        org_id=viewer.org_id,
        offer_id=offer.id,
        seller_org_id=offer.org_id,
        requester_id=viewer.id,
        quantity=quantity,
        message=message,
    )
    db.add(req)
    for seller in publishers_of(db, offer.org_id):
        notify(
            db,
            seller,
            "order_request",
            f"{viewer.member.display_name} asked to order {offer.title}",
            "/hub/offers?tab=received",
            actor=viewer.id,
        )
    db.commit()
    logger.info("hub.order_requested", offer_id=str(offer.id), request_id=str(req.id))
    return _serialize_request(req, offer, cards_for(db, [viewer.id]), business_map(db, {offer.org_id}))


def list_requests(db: Session, viewer: Viewer, *, side: str) -> dict:
    query = db.query(HubOrderRequest)
    if side == "received":
        if not viewer.can("hub.publish"):
            raise ForbiddenError("Your role can't handle your business's order requests.")
        query = query.filter(
            HubOrderRequest.seller_org_id == viewer.org_id, pillar_on_clause(HubOrderRequest.org_id, "offers")
        )
    else:
        query = query.filter(
            HubOrderRequest.requester_id == viewer.id, pillar_on_clause(HubOrderRequest.seller_org_id, "offers")
        )
    rows = query.order_by(HubOrderRequest.created_at.desc()).limit(100).all()
    offers = (
        {o.id: o for o in db.query(HubOffer).filter(HubOffer.id.in_({r.offer_id for r in rows})).all()} if rows else {}
    )
    cards = cards_for(db, {r.requester_id for r in rows})
    profiles = business_map(db, {o.org_id for o in offers.values()})
    return {
        "requests": [_serialize_request(r, offers[r.offer_id], cards, profiles) for r in rows if r.offer_id in offers]
    }


def update_request(db: Session, viewer: Viewer, request_id, status: str, note: str | None) -> dict:
    req = db.get(HubOrderRequest, parse_id(request_id))
    if req is None or req.seller_org_id != viewer.org_id or not pillar_on_for(db, req.org_id, "offers"):
        raise NotFoundError("Order request not found.")
    _require_publisher(viewer)
    req.status = status
    if note is not None:
        req.seller_note = note
    offer = db.get(HubOffer, req.offer_id)
    requester = db.get(HubMember, req.requester_id)
    notify(
        db,
        requester,
        "order_request",
        f"Your order request for {offer.title} is {status}",
        "/hub/offers?tab=sent",
        actor=viewer.id,
    )
    db.commit()
    logger.info("hub.order_request_updated", request_id=str(req.id), status=status)
    return _serialize_request(req, offer, cards_for(db, [req.requester_id]), business_map(db, {offer.org_id}))
