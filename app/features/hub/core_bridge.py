"""Read-only Core projection for member offers. A published link gets its owner from HubOffer."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.product_image_repo import ProductImageRepository
from app.core.security.tenant_scope import tenant_scope
from app.core.services import stock_availability
from app.core.services.product_identity import _ordered_steps
from app.core.utils.time import utc_now
from app.features.hub.services.common import InvalidError


@dataclass(frozen=True)
class Product:
    name: str
    details: str
    unit: str
    process_id: UUID
    workflow: str


def _products(db, org_id):
    """Only declared terminal outputs. Avoid ambiguous identities and drafts."""
    products = {}
    for process, steps in _ordered_steps(db, org_id):
        if process.is_draft:
            continue
        for output in steps[-1].outputs or []:
            if not isinstance(output, dict):
                continue
            try:
                identity = UUID(str(output.get("id")))
            except ValueError:
                continue
            name = str(output.get("name") or "").strip()
            unit = str(output.get("unit") or "").strip()
            if not name or not unit:
                continue
            products[identity] = (
                None
                if identity in products
                else Product(name[:140], str(output.get("description") or "")[:2000], unit, process.id, process.name)
            )
    return {key: p for key, p in products.items() if p}


def choices(db, org_id):
    """Publisher-only form data. Only reviewed text is stored on an offer."""
    return [
        {"id": str(key), "name": p.name, "label": f"{p.workflow} – {p.name} ({p.unit})", "details": p.details}
        for key, p in _products(db, org_id).items()
    ]


def validate(db, org_id, output_id):
    if output_id not in _products(db, org_id):
        raise InvalidError("Choose a current product from your own workflows.")


# Planning's holds and write-off places stay in this figure until the founder decides (D1, D8).
STILL_COUNTING = (stock_availability.WRITE_OFF_PLACES, stock_availability.PLANNED_BATCHES)
STOCK_RULE = stock_availability.describe(stock_availability.SELLABLE, still_counting=STILL_COUNTING)


def _available(db, org_id, products):
    """What can be sold now, at every site: the offer is the business's, not one site's."""
    now = utc_now()
    lots, _ = stock_availability.lots(
        db,
        org_id,
        stock_availability.SELLABLE,
        InventoryItem.source_output_id.in_(products.keys()),
        unit=lambda item: products[item.source_output_id].unit,
        as_of=now.astimezone(ZoneInfo("Pacific/Auckland")).date(),
        ready_by=now,
        still_counting=STILL_COUNTING,
    )
    totals = defaultdict(Decimal)
    for lot in lots:
        totals[lot.item.source_output_id] += lot.quantity
    return totals


@dataclass(frozen=True)
class Listing:
    quantity: Decimal = Decimal(0)
    unit: str = ""
    image: bool = False


def listings(db, offers):
    """Batch per producer, scoped only from previously visibility-checked offer rows."""
    by_org = defaultdict(list)
    for offer in offers:
        if offer.product_output_id:
            by_org[offer.org_id].append(offer)
    result = {}
    for org_id, linked in by_org.items():
        with tenant_scope(org_id):
            ids = {o.product_output_id for o in linked}
            products = {k: p for k, p in _products(db, org_id).items() if k in ids}
            totals = _available(db, org_id, products) if products else {}
            images = ProductImageRepository(db).workflow_image_versions(
                org_id, {p.process_id for p in products.values()}
            )
            for offer in linked:
                key = offer.product_output_id
                p = products.get(key)
                result[offer.id] = Listing(totals[key], p.unit, p.process_id in images) if p else Listing()
    return result


def image(db, offer):
    if offer.product_output_id:
        with tenant_scope(offer.org_id):
            p = _products(db, offer.org_id).get(offer.product_output_id)
            if p:
                return ProductImageRepository(db).workflow_image(offer.org_id, p.process_id)
    return None
