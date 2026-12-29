"""Invoice items (spec sales_without_xero, founder decision 5, SALES-NX-ITEMS).

What an org sells on its biz-e invoices, set up once under Sales settings: an item code, a
description, a unit price (GST exclusive), GST or not, and optionally the product it is. A new
invoice line picked from an item is pre-filled from it (``bize_invoices._parse_lines``); the line
keeps its own copy, so changing an item never changes an invoice already written.

The product is a ``product_mappings`` row, the same link an invoice line carries, so a line from the
item takes its stock and counts in every Sales report. Choosing a final product that has no mapping
yet makes one (``exact``, the product's name as its pattern, one unit per line), as the invoice line
picker does (spec, "Product on a line").

An item already on an invoice line can't be deleted: deleting it archives it. Archived items stay on
the lines that have them and can't be picked for new ones; they can be restored.
"""

from __future__ import annotations

from datetime import UTC
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_invoice_item import CODE_MAX, DESCRIPTION_MAX, SalesInvoiceItem
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services.bize_invoices import (
    InvoiceChangedError,
    InvoiceConflictError,
    InvoiceError,
    InvoiceNotFoundError,
    _decimal,
    _text,
    _uuid,
)
from app.features.crm.services.mapping_rules import MappingConflictError, lock_mappings, refuse_clash
from app.features.crm.services.shown import require_as_shown
from app.observability import get_logger, start_span

logger = get_logger(__name__)

MAX_ITEMS = 2000
FIELDS = ("code", "description", "unit_price", "gst", "product")


def _code(raw: Any) -> str:
    code = _text(raw, "code", CODE_MAX)
    if code is None:
        raise InvoiceError("code is required")
    if any(ch.isspace() and ch != " " for ch in code) or any(ord(ch) < 32 for ch in code):
        raise InvoiceError("code can't contain tabs or line breaks")
    return code


def _price(raw: Any) -> Decimal:
    price = _decimal(raw, "unit_price", places=4)
    if price < 0:
        raise InvoiceError("unit_price can't be negative")
    return price


def product_labels(mappings: list[ProductMapping]) -> dict[UUID, str]:
    """A name for each product a person can tell apart. Two mappings for the same product name (say
    a bottle and a "Case of 6") get what differs added: the units per line, then the matched line."""
    by_name: dict[str, list[ProductMapping]] = {}
    for m in mappings:
        by_name.setdefault((m.biz_e_product_name or "").strip().casefold(), []).append(m)
    labels: dict[UUID, str] = {}
    for group in by_name.values():
        for m in group:
            label = (m.biz_e_product_name or "").strip()
            if len(group) > 1:
                units = int(m.units_per_line or 1)
                same_units = sum(1 for other in group if int(other.units_per_line or 1) == units)
                extra = f"{units} per line" if units > 1 else "single"
                if same_units > 1:
                    extra = f"{extra}, matches “{m.xero_description_pattern}”"
                label = f"{label} ({extra})"
            labels[m.id] = label
    return labels


class InvoiceItemService:
    def __init__(self, db: Session):
        self.db = db

    # lookups

    def _item(self, org_id: UUID, item_id: UUID, *, lock: bool = False) -> SalesInvoiceItem:
        query = self.db.query(SalesInvoiceItem).filter(
            SalesInvoiceItem.org_id == org_id, SalesInvoiceItem.id == item_id
        )
        if lock:
            query = query.with_for_update().populate_existing()
        item = query.one_or_none()
        if item is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_item_id", ref_id=str(item_id))
            raise InvoiceNotFoundError("Item not found")
        return item

    def _usage(self, org_id: UUID, item_ids: list[UUID] | None = None) -> dict[UUID, int]:
        """How many invoices each item is on (any status, biz-e lines only can name an item)."""
        query = self.db.query(
            XeroInvoiceLineItem.invoice_item_id, func.count(func.distinct(XeroInvoiceLineItem.invoice_id))
        ).filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_item_id.isnot(None))
        if item_ids is not None:
            query = query.filter(XeroInvoiceLineItem.invoice_item_id.in_(item_ids))
        return dict(query.group_by(XeroInvoiceLineItem.invoice_item_id).all())

    def _labels(self, org_id: UUID) -> dict[UUID, str]:
        return product_labels(self.db.query(ProductMapping).filter(ProductMapping.org_id == org_id).all())

    def list(self, org_id: UUID, *, include_archived: bool = False) -> list[dict]:
        query = self.db.query(SalesInvoiceItem).filter(SalesInvoiceItem.org_id == org_id)
        if not include_archived:
            query = query.filter(SalesInvoiceItem.archived_at.is_(None))
        items = query.order_by(func.lower(SalesInvoiceItem.code), SalesInvoiceItem.id).all()
        usage = self._usage(org_id)
        labels = self._labels(org_id)
        return [serialise_item(item, usage.get(item.id, 0), labels) for item in items]

    def serialise(self, item: SalesInvoiceItem) -> dict:
        return serialise_item(item, self._usage(item.org_id, [item.id]).get(item.id, 0), self._labels(item.org_id))

    # the product an item is

    def _product(self, org_id: UUID, raw: Any, actor_id: UUID | None) -> UUID | None:
        """``{"product_mapping_id": ...}`` (an active product of this org), ``{"source_output_id": ...}``
        (a final product: its mapping, made if it has none) or None for no product."""
        if raw in (None, ""):
            return None
        if not isinstance(raw, dict):
            raise InvoiceError("product must be an object or null")
        mapping_id = _uuid(raw.get("product_mapping_id"), "product.product_mapping_id")
        output_id = _uuid(raw.get("source_output_id"), "product.source_output_id")
        if (mapping_id is None) == (output_id is None):
            raise InvoiceError("product needs exactly one of product_mapping_id or source_output_id")
        if mapping_id is not None:
            mapping = (
                self.db.query(ProductMapping)
                .filter(
                    ProductMapping.org_id == org_id,
                    ProductMapping.id == mapping_id,
                    ProductMapping.is_active.is_(True),
                )
                .one_or_none()
            )
            if mapping is None:
                # Another org's, deleted or turned off: never say which.
                logger.warning(
                    "access_denied", org_id=str(org_id), ref_kind="product_mapping_id", ref_id=str(mapping_id)
                )
                raise InvoiceError("Product not found")
            return mapping.id
        return self._mapping_for_output(org_id, output_id, actor_id)

    def _mapping_for_output(self, org_id: UUID, output_id: UUID, actor_id: UUID | None) -> UUID:
        from app.features.crm.services.crm_service import CRMService, _mapping_event_snapshot

        lock_mappings(self.db, org_id)
        existing = (
            self.db.query(ProductMapping)
            .filter(
                ProductMapping.org_id == org_id,
                ProductMapping.biz_e_source_output_id == output_id,
                ProductMapping.is_active.is_(True),
                ProductMapping.units_per_line == 1,
            )
            .order_by(ProductMapping.created_at.asc(), ProductMapping.id.asc())
            .first()
        )
        if existing is not None:
            return existing.id
        crm = CRMService(self.db)
        name = next(
            (
                row["name"]
                for row in crm.list_final_products(org_id)
                if row.get("source_output_id") == str(output_id) and row.get("name")
            ),
            None,
        )
        if name is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="source_output_id", ref_id=str(output_id))
            raise InvoiceError("Product not found")
        try:
            crm._require_known_source_outputs(org_id, {output_id})
        except ValueError:
            raise InvoiceError("Product not found") from None
        clash = (
            self.db.query(ProductMapping)
            .filter(
                ProductMapping.org_id == org_id,
                func.lower(ProductMapping.biz_e_product_name) == name.casefold(),
                func.lower(ProductMapping.xero_description_pattern) == name.casefold(),
            )
            .first()
        )
        if clash is not None:
            # Same name and pattern, but another output, units or turned off: don't guess which.
            raise InvoiceConflictError(
                f"“{name}” already has a product mapping that doesn't fit. Check it under Product mappings."
            )
        mapping = ProductMapping(
            org_id=org_id,
            biz_e_source_output_id=output_id,
            biz_e_product_name=name,
            xero_description_pattern=name,
            match_type="exact",
            units_per_line=1,
            is_active=True,
            notes="Added with an invoice item",
            created_by_user_id=actor_id,
        )
        self.db.add(mapping)
        self.db.flush()
        try:
            refuse_clash(mapping, self.db.query(ProductMapping).filter(ProductMapping.org_id == org_id).all())
        except MappingConflictError as exc:
            self.db.rollback()
            raise InvoiceConflictError(str(exc)) from None
        EventWriter(self.db, org_id).emit(
            event_type="crm_product_mapping.created",
            entity_type="crm_product_mapping",
            entity_id=mapping.id,
            payload=_mapping_event_snapshot(mapping),
            actor_id=actor_id,
        )
        return mapping.id

    # writes

    def _emit(self, item: SalesInvoiceItem, event_type: str, actor_id: UUID | None, **extra) -> None:
        EventWriter(self.db, item.org_id).emit(
            event_type=event_type,
            entity_type="crm_invoice_item",
            entity_id=item.id,
            payload={
                "code": item.code,
                "description": item.description,
                "unit_price": str(item.unit_price),
                "gst": bool(item.gst),
                "product_mapping_id": str(item.product_mapping_id) if item.product_mapping_id else None,
                "archived": item.archived_at is not None,
                **extra,
            },
            actor_id=actor_id,
        )

    def _commit_code(self, code: str, *, flush: bool = False) -> None:
        """Commit (or only flush), turning the code's unique index into a 409. The up-front
        ``_code_taken`` check can be stale: another request may take the code before this writes."""
        try:
            if flush:
                self.db.flush()
            else:
                self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            if "uq_sales_invoice_items_org_code" in str(exc.orig):
                raise InvoiceConflictError(f"Another item already uses the code “{code}”") from None
            raise

    def _code_taken(self, org_id: UUID, code: str, except_id: UUID | None = None) -> bool:
        query = self.db.query(SalesInvoiceItem.id).filter(
            SalesInvoiceItem.org_id == org_id, func.lower(SalesInvoiceItem.code) == code.lower()
        )
        if except_id is not None:
            query = query.filter(SalesInvoiceItem.id != except_id)
        return query.first() is not None

    def create(self, org_id: UUID, data: dict, actor_id: UUID | None) -> SalesInvoiceItem:
        with start_span("crm.invoice_item.create", attributes={"org_id": str(org_id)}):
            code = _code(data.get("code"))
            description = _text(data.get("description"), "description", DESCRIPTION_MAX)
            if description is None:
                raise InvoiceError("description is required")
            price = _price(data.get("unit_price"))
            gst = data.get("gst", True)
            if not isinstance(gst, bool):
                raise InvoiceError("gst must be true or false")
            count = self.db.query(func.count(SalesInvoiceItem.id)).filter(SalesInvoiceItem.org_id == org_id).scalar()
            if count >= MAX_ITEMS:
                raise InvoiceError(f"An organisation can have at most {MAX_ITEMS} invoice items")
            if self._code_taken(org_id, code):
                raise InvoiceConflictError(f"Another item already uses the code “{code}”")
            item = SalesInvoiceItem(
                org_id=org_id,
                code=code,
                description=description,
                unit_price=price,
                gst=gst,
                product_mapping_id=self._product(org_id, data.get("product"), actor_id),
                created_by=actor_id,
            )
            self.db.add(item)
            self._commit_code(code, flush=True)
            self._emit(item, "crm_invoice_item.created", actor_id)
            self._commit_code(code)
            return item

    CHANGED = "Someone changed this item while you had it open. Nothing was saved."

    def update(self, org_id: UUID, item_id: UUID, data: dict, actor_id: UUID | None) -> SalesInvoiceItem:
        """Change an item's fields, or archive (``archived: true``) / restore (``false``) it. Lines
        already on invoices keep what they were written with. ``seen`` is ``{updated_at}`` as the page showed it, as
        on an invoice's edit: if the item has changed since, nothing is saved."""
        item = self._item(org_id, item_id, lock=True)
        if "seen" in data:
            require_as_shown(data["seen"], {"updated_at": item.updated_at}, self.CHANGED, InvoiceChangedError)
        changed = []
        if "code" in data:
            code = _code(data.get("code"))
            if code != item.code:
                if self._code_taken(org_id, code, except_id=item.id):
                    raise InvoiceConflictError(f"Another item already uses the code “{code}”")
                item.code = code
                changed.append("code")
        if "description" in data:
            description = _text(data.get("description"), "description", DESCRIPTION_MAX)
            if description is None:
                raise InvoiceError("description is required")
            item.description = description
            changed.append("description")
        if "unit_price" in data:
            item.unit_price = _price(data.get("unit_price"))
            changed.append("unit_price")
        if "gst" in data:
            if not isinstance(data.get("gst"), bool):
                raise InvoiceError("gst must be true or false")
            item.gst = data["gst"]
            changed.append("gst")
        if "product" in data:
            wanted = data.get("product")
            # Resending the product it already has passes even if that product was since turned off.
            same = (
                isinstance(wanted, dict)
                and set(wanted) == {"product_mapping_id"}
                and (_uuid(wanted.get("product_mapping_id"), "product.product_mapping_id") == item.product_mapping_id)
            )
            if not same:
                item.product_mapping_id = self._product(org_id, wanted, actor_id)
            changed.append("product")
        event = "crm_invoice_item.updated"
        if "archived" in data:
            archived = data.get("archived")
            if not isinstance(archived, bool):
                raise InvoiceError("archived must be true or false")
            if archived and item.archived_at is None:
                item.archived_at = utc_now()
                event = "crm_invoice_item.archived"
            elif not archived and item.archived_at is not None:
                item.archived_at = None
                event = "crm_invoice_item.restored"
        item.updated_at = utc_now()
        self._commit_code(item.code, flush=True)
        self._emit(item, event, actor_id, fields=changed)
        self._commit_code(item.code)
        return item

    def delete(self, org_id: UUID, item_id: UUID, actor_id: UUID | None) -> tuple[SalesInvoiceItem | None, bool]:
        """Delete an item no invoice has; archive one that is on an invoice. Returns ``(item, archived)``:
        the archived item, or ``(None, False)`` once deleted."""
        item = self._item(org_id, item_id, lock=True)
        on_invoice = (
            self.db.query(XeroInvoiceLineItem.id)
            .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_item_id == item.id)
            .first()
        )
        if on_invoice is not None:
            if item.archived_at is None:
                item.archived_at = utc_now()
                item.updated_at = item.archived_at
                self._emit(item, "crm_invoice_item.archived", actor_id, reason="on_invoices")
            self.db.commit()
            return item, True
        self._emit(item, "crm_invoice_item.deleted", actor_id)
        self.db.delete(item)
        self.db.commit()
        return None, False


def price_text(value) -> str:
    """A price as text, to the cent, with more places only when it has them: "12.50", "0.0125"."""
    price = Decimal(str(value))
    cents = price.quantize(Decimal("0.01"))
    return str(cents) if cents == price else format(price.normalize(), "f")


def serialise_item(item: SalesInvoiceItem, invoice_count: int, labels: dict[UUID, str]) -> dict:
    return {
        "id": str(item.id),
        "code": item.code,
        "description": item.description,
        "unit_price": price_text(item.unit_price),
        "gst": bool(item.gst),
        "product_mapping_id": str(item.product_mapping_id) if item.product_mapping_id else None,
        "product_name": labels.get(item.product_mapping_id) if item.product_mapping_id else None,
        "archived": item.archived_at is not None,
        "archived_at": item.archived_at.isoformat() if item.archived_at else None,
        "updated_at": item.updated_at.astimezone(UTC).isoformat(),
        "invoice_count": invoice_count,
    }
