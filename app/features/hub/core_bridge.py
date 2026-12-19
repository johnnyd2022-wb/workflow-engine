"""Read-only Core projection for member offers. A published link gets its owner from HubOffer."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.repositories.product_image_repo import ProductImageRepository
from app.core.security.tenant_scope import tenant_scope
from app.core.services.lot_holds import held_lot_ids_subquery
from app.core.services.product_identity import _ordered_steps
from app.core.utils.time import utc_now
from app.core.utils.unit_conversion import convert_quantity_decimal
from app.features.hub.services.common import InvalidError
from app.features.planning.material_adapter import _pending_inputs
from app.features.planning.stock import _held, _ready_dates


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


def _available(db, org_id, products):
    now = utc_now()
    today = now.astimezone(ZoneInfo("Pacific/Auckland")).date()
    rows = (
        db.query(InventoryItem)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_output_id.in_(products.keys()),
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            InventoryItem.contract_customer_id.is_(None),
            InventoryItem.quantity > 0,
            InventoryItem.id.notin_(held_lot_ids_subquery(org_id)),
        )
        .all()
    )
    lots = [
        r
        for r in rows
        if not _held(r)
        and (r.expiry_date is None or r.expiry_date >= today)
        and not (r.extra_data or {}).get("library_stock")
    ]
    pending = _pending_inputs(db, org_id, [r.id for r in lots])
    dates = _ready_dates(db, org_id, lots)
    totals = defaultdict(Decimal)
    for lot in lots:
        ready, _ = dates[lot.id]
        if ready is not None and ready > now:
            continue
        unit = products[lot.source_output_id].unit
        try:
            amount = convert_quantity_decimal(Decimal(lot.quantity), lot.unit, unit)
            for used, used_unit in pending.get(str(lot.id), ()):
                amount -= convert_quantity_decimal(Decimal(str(used)), used_unit, unit)
        except (InvalidOperation, ValueError, TypeError):
            continue
        totals[lot.source_output_id] += max(Decimal(0), amount)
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
