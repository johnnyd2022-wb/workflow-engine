"""Invoices issued in biz-e (spec .agents/specs/sales_without_xero.md, SALES-NX-INVOICES).

A biz-e invoice is a ``xero_invoices`` row with ``source = 'bize'`` and the permanent sale key
``'bize:<id>'``, so every Sales report, FIFO match, return and recall reads it exactly as it reads an
invoice synced from Xero. This module is its lifecycle (founder decisions, 2026-12-16):

    DRAFT --approve--> AUTHORISED --mark paid (confirmed)--> PAID (read-only)
      |   (edit)          |   (edit: re-runs stock matching)
    delete              void (unpaid) --> VOIDED

Approving numbers the invoice and takes its stock through the same
``SalesTraceabilityService._reconcile_invoice`` a synced Xero invoice goes through. biz-e invoices are
never sent to Xero, and nothing here ever builds a Xero API client (decision 1). Paid is marked by
hand: biz-e is not accounting software (decision 4). Each line has GST (15%) or none (decision 2).

Still assumptions: F2 numbering (prefix, padding, start: see ``models/sales_invoice.py``), F3 non-GST
orgs supported, F10 GST rounded per line.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_invoice import SalesInvoiceSettings, format_invoice_number
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today
from app.observability import get_logger, start_span

logger = get_logger(__name__)

SOURCE = "bize"
KEY_PREFIX = "bize:"
INVOICE_TYPE = "ACCREC"

# Each line adds GST at 15% or has none (decision 2). Entered and stored exclusive; tax per line,
# rounded half-up to the cent (F10).
GST = "GST15"
NO_GST = "NONE"
TAX_RATES: dict[str, Decimal] = {GST: Decimal("0.15"), NO_GST: Decimal("0")}
CENT = Decimal("0.01")
MAX_LINES = 200
MAX_AMOUNT = Decimal("1000000000")  # one quantity or unit price
# Money columns are Numeric(18, 4): under 10^14. A line (with its GST) and the invoice total stay
# well inside it, so a valid entry never reaches the database as an overflow.
MAX_LINE_TOTAL = Decimal("1000000000000")  # 10^12
MAX_INVOICE_TOTAL = Decimal("10000000000000")  # 10^13
# How long approve/edit/void wait for a running Xero sync before answering 409 (spec G1).
SYNC_LOCK_WAIT_MS = 5000


class InvoiceError(Exception):
    status = 400

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class InvoiceNotFoundError(InvoiceError):
    status = 404


class InvoiceForbiddenError(InvoiceError):
    status = 403


class InvoiceConflictError(InvoiceError):
    status = 409


def _left_for_sync(settled: dict) -> dict:
    """How many Xero sales ``SaleOverlapService.settle`` left for the next sync, for the invoice's own answer."""
    return {key: settled[key] for key in ("left_for_sync",) if key in settled}


@contextmanager
def _returns_conflict():
    """A return recorded, or a sale line re-matched, after this action's own check (another
    connection) is a 409, not a 500."""
    from app.features.crm.services.sales_traceability_service import ReturnedSaleLineError, SaleLinesChangedError

    try:
        yield
    except (ReturnedSaleLineError, SaleLinesChangedError) as exc:
        raise InvoiceConflictError(str(exc)) from None


class InvoiceChangedError(InvoiceConflictError):
    """Someone changed it after the page opened it: the page loads it again and keeps what was typed."""

    code = "changed_elsewhere"


def sale_key(row_id: UUID) -> str:
    return f"{KEY_PREFIX}{row_id}"


def issues_in_bize(db: Session, org_id: UUID) -> bool:
    """Whether "New invoice" makes a biz-e invoice for this org (founder decision 9).

    The org's choice in Sales settings, else Xero while connected and biz-e otherwise. The rules are
    in ``invoice_routing``. biz-e invoices are never sent to Xero either way.
    """
    from app.features.crm.services.invoice_routing import BIZE, effective_destination

    return effective_destination(db, org_id) == BIZE


# --- parsing ----------------------------------------------------------------------------------


def _decimal(raw: Any, field: str, *, places: int) -> Decimal:
    if isinstance(raw, bool) or raw is None or raw == "":
        raise InvoiceError(f"{field} is required")
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise InvoiceError(f"{field} must be a number") from None
    if not value.is_finite():
        raise InvoiceError(f"{field} must be a number")
    # Size first: quantize raises InvalidOperation (a 500) once the digits pass the context's 28.
    if abs(value) > MAX_AMOUNT:
        raise InvoiceError(f"{field} is too large")
    if value != value.quantize(Decimal(1).scaleb(-places)):
        raise InvoiceError(f"{field} can have at most {places} decimal places")
    return value


def _date(raw: Any, field: str) -> date | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise InvoiceError(f"{field} must be YYYY-MM-DD") from None


def _text(raw: Any, field: str, limit: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise InvoiceError(f"{field} must be text")
    value = raw.strip()
    if len(value) > limit:
        raise InvoiceError(f"{field} must be at most {limit} characters")
    return value or None


def _uuid(raw: Any, field: str) -> UUID | None:
    if raw in (None, ""):
        return None
    try:
        return UUID(str(raw))
    except ValueError:
        raise InvoiceError(f"{field} is not a valid id") from None


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class _Line:
    id: UUID | None  # an existing line of this invoice, kept (its stock match keys on it); None = new
    description: str
    quantity: Decimal
    unit_amount: Decimal
    tax_type: str
    product_mapping_id: UUID | None
    # The invoice item it was picked from (decision 5), and that item's code, kept on the line.
    invoice_item_id: UUID | None = None
    item_code: str | None = None


def line_amounts(quantity: Decimal, unit_amount: Decimal, tax_type: str) -> tuple[Decimal, Decimal]:
    """``(line amount ex GST, GST)`` of one line, each rounded half-up to the cent."""
    amount = money(quantity * unit_amount)
    return amount, money(amount * TAX_RATES[tax_type])


# --- the service ------------------------------------------------------------------------------


class BizeInvoiceService:
    def __init__(self, db: Session):
        self.db = db

    # lookups

    def _invoice(self, org_id: UUID, invoice_id: UUID, *, lock: bool = False) -> XeroInvoice:
        query = self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.id == invoice_id)
        if lock:
            # populate_existing: a row read earlier in this session must come back as it is now.
            query = query.with_for_update().populate_existing()
        invoice = query.one_or_none()
        if invoice is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_id", ref_id=str(invoice_id))
            raise InvoiceNotFoundError("Invoice not found")
        if invoice.source != SOURCE:
            raise InvoiceConflictError("This invoice is managed in Xero. Change it there.")
        return invoice

    def _contact(self, org_id: UUID, contact_id: UUID) -> XeroContact:
        contact = (
            self.db.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.id == contact_id).one_or_none()
        )
        if contact is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="contact_id", ref_id=str(contact_id))
            raise InvoiceNotFoundError("Customer not found")
        return contact

    def settings(self, org_id: UUID, *, lock: bool = False) -> SalesInvoiceSettings | None:
        query = self.db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == org_id)
        if lock:
            query = query.with_for_update().populate_existing()
        return query.one_or_none()

    def lines(self, org_id: UUID, invoice_id: UUID) -> list[XeroInvoiceLineItem]:
        return (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id == invoice_id)
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .all()
        )

    def _gst_terms(self, org_id: UUID, invoice: XeroInvoice | None = None) -> tuple[bool | None, str | None]:
        """``(registered, GST number)``: whether lines may charge GST. Read it once for a save and
        use that for every check and price in it: the settings aren't locked, so reading again could give
        another answer. A draft (or a new invoice) follows the settings as they are now; an issued invoice follows the registration it was approved under, for its whole life, so
        an edit after a settings change can neither drop the GST it charged nor add GST it couldn't
        (review-nx !847)."""
        settings = self.settings(org_id)
        if invoice is not None and (invoice.status or "DRAFT").upper() != "DRAFT":
            return issued_gst_registration(invoice, self.lines(org_id, invoice.id), settings)
        return (None, None) if settings is None else (settings.gst_registered, settings.gst_number)

    # parsing lines

    def _items(self, org_id: UUID, rows: list, saved: dict[UUID, XeroInvoiceLineItem]) -> dict[int, Any]:
        """The invoice item each line names (``invoice_item_id``), by line index. Only this org's
        items; an archived one only on a line that already had it (an edit keeps it, a new line
        can't pick it). The items are read FOR SHARE until the save commits, so deleting or
        archiving one (FOR UPDATE) waits for it: the delete then sees the new line and archives,
        or, if it went first, the line gets "item not found", never a foreign-key error."""
        from app.features.crm.models.sales_invoice_item import SalesInvoiceItem

        wanted = {
            idx: _uuid(row.get("invoice_item_id"), f"line_items[{idx}].invoice_item_id")
            for idx, row in enumerate(rows)
            if isinstance(row, dict)
        }
        wanted = {idx: item_id for idx, item_id in wanted.items() if item_id is not None}
        if not wanted:
            return {}
        found = {
            item.id: item
            for item in self.db.query(SalesInvoiceItem)
            .filter(SalesInvoiceItem.org_id == org_id, SalesInvoiceItem.id.in_(set(wanted.values())))
            .with_for_update(read=True)
        }
        kept = {line_id: row.invoice_item_id for line_id, row in saved.items()}
        out = {}
        for idx, item_id in wanted.items():
            item = found.get(item_id)
            if item is None:
                # Another org's item, or one deleted: never say which.
                logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_item_id", ref_id=str(item_id))
                raise InvoiceError(f"line_items[{idx}]: item not found")
            if item.archived_at is not None:
                line_id = _uuid(rows[idx].get("id"), f"line_items[{idx}].id")
                if line_id is None or kept.get(line_id) != item.id:
                    raise InvoiceError(f"line_items[{idx}]: the item {item.code} is archived")
            out[idx] = item
        return out

    def _parse_lines(
        self, org_id: UUID, rows: Any, registered: bool | None, invoice: XeroInvoice | None = None
    ) -> list[_Line]:
        """Validate the lines sent, and price them with ``registered`` (from ``_gst_terms``).
        A line naming an invoice item (``invoice_item_id``) takes from it
        whatever it leaves blank: description, unit price, GST and product (decision 5). On an edit
        (``invoice``), a kept line (its ``id``) still naming the item it was saved with takes those
        blanks, and its code, from its saved row instead: the catalog fills only a new line or an
        item change, so editing the item never rewrites a line already on an invoice. A kept line
        that leaves ``gst`` out keeps the GST it was saved with. ``no_product`` says a line takes no stock
        on purpose, so its item's product isn't filled in: a saved line put back after somebody removed it
        mustn't start taking stock because the item has been linked since."""
        if not isinstance(rows, list) or not rows:
            raise InvoiceError("At least one line item is required")
        if len(rows) > MAX_LINES:
            raise InvoiceError(f"An invoice can have at most {MAX_LINES} lines")
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                raise InvoiceError(f"line_items[{idx}] must be an object")
            if not isinstance(row.get("no_product", False), bool) or (
                row.get("no_product") and row.get("product_mapping_id")
            ):
                raise InvoiceError(
                    f"line_items[{idx}].no_product must be true or false, and true only without a product"
                )
        saved = {row.id: row for row in self.lines(org_id, invoice.id)} if invoice is not None else {}
        items = self._items(org_id, rows, saved)
        wanted_ids = set()
        parsed: list[tuple[dict, UUID | None]] = []
        codes: dict[int, str | None] = {}
        for idx, row in enumerate(rows):
            item = items.get(idx)
            prior = saved.get(_uuid(row.get("id"), f"line_items[{idx}].id"))
            if item is not None:
                if prior is not None and prior.invoice_item_id == item.id:
                    # The snapshot the line was written with (cross-review !846 #1).
                    defaults = {
                        "description": prior.description,
                        "unit_amount": None if prior.unit_amount is None else str(prior.unit_amount),
                        "gst": prior.tax_type != NO_GST,
                        "product_mapping_id": str(prior.product_mapping_id) if prior.product_mapping_id else None,
                    }
                    codes[idx] = prior.item_code
                else:
                    defaults = {
                        "description": item.description,
                        "unit_amount": str(item.unit_price),
                        "gst": bool(item.gst),
                        "product_mapping_id": str(item.product_mapping_id) if item.product_mapping_id else None,
                    }
                    codes[idx] = item.code
                row = {**row}
                for key, value in defaults.items():
                    if key == "product_mapping_id" and row.get("no_product"):
                        continue
                    if row.get(key) in (None, ""):
                        row[key] = value
            elif prior is not None and row.get("gst") is None:
                row = {**row, "gst": prior.tax_type != NO_GST}
            mapping_id = _uuid(row.get("product_mapping_id"), f"line_items[{idx}].product_mapping_id")
            if mapping_id is not None:
                wanted_ids.add(mapping_id)
            parsed.append((row, mapping_id))
        mappings = {}
        if wanted_ids:
            mappings = {
                m.id: m
                for m in self.db.query(ProductMapping)
                .filter(
                    ProductMapping.org_id == org_id,
                    ProductMapping.id.in_(wanted_ids),
                    ProductMapping.is_active.is_(True),
                )
                .all()
            }
        out: list[_Line] = []
        for idx, (row, mapping_id) in enumerate(parsed):
            mapping = None
            if mapping_id is not None:
                mapping = mappings.get(mapping_id)
                if mapping is None:
                    # Another org's mapping, a deleted one, or one turned off: never say which.
                    logger.warning(
                        "access_denied", org_id=str(org_id), ref_kind="product_mapping_id", ref_id=str(mapping_id)
                    )
                    if idx in items and items[idx].product_mapping_id == mapping_id:
                        raise InvoiceError(
                            f"line_items[{idx}]: the product of item {items[idx].code} is turned off. "
                            "Choose another product for the line or the item."
                        )
                    raise InvoiceError(f"line_items[{idx}]: product not found")
            description = _text(row.get("description"), f"line_items[{idx}].description", 4000)
            if description is None and mapping is not None:
                description = mapping.biz_e_product_name
            if description is None:
                raise InvoiceError(f"line_items[{idx}].description is required")
            quantity = _decimal(row.get("quantity"), f"line_items[{idx}].quantity", places=4)
            if quantity <= 0:
                raise InvoiceError(f"line_items[{idx}].quantity must be > 0")
            unit_amount = _decimal(row.get("unit_amount"), f"line_items[{idx}].unit_amount", places=4)
            if unit_amount < 0:
                raise InvoiceError(f"line_items[{idx}].unit_amount can't be negative")
            gst = True if row.get("gst") is None else row["gst"]
            if not isinstance(gst, bool):
                raise InvoiceError(f"line_items[{idx}].gst must be true or false")
            # F3: an org that isn't GST registered charges no GST on any line.
            tax_type = GST if gst and registered is not False else NO_GST
            # Checked with GST at 15% whatever the line says: approving may not change it, and a
            # line must fit either way.
            if sum(line_amounts(quantity, unit_amount, GST)) > MAX_LINE_TOTAL:
                raise InvoiceError(f"line_items[{idx}]: quantity times unit price is too large")
            out.append(
                _Line(
                    _uuid(row.get("id"), f"line_items[{idx}].id"),
                    description,
                    quantity,
                    unit_amount,
                    tax_type,
                    mapping_id,
                    items[idx].id if idx in items else None,
                    codes.get(idx),
                )
            )
        if sum((sum(line_amounts(ln.quantity, ln.unit_amount, GST)) for ln in out), Decimal("0")) > MAX_INVOICE_TOTAL:
            raise InvoiceError("The invoice total is too large")
        return out

    def _write_lines(self, invoice: XeroInvoice, lines: list[_Line]) -> set[str]:
        """Make the invoice's lines exactly ``lines``. A line sent with its ``id`` is updated in place,
        so its stock-match key ('bize:<line id>') survives the edit; one without is new; a stored line
        not sent is removed. Returns the keys of lines removed, or whose product or quantity changed:
        the ones whose stock must be matched again."""
        stored = {row.id: row for row in self.lines(invoice.org_id, invoice.id)}
        kept_ids = {line.id for line in lines if line.id is not None}
        unknown = kept_ids - set(stored)
        if unknown:
            raise InvoiceError("A line sent with an id isn't on this invoice")
        if len(kept_ids) != sum(1 for line in lines if line.id is not None):
            raise InvoiceError("The same line was sent twice")
        rematch: set[str] = set()
        for row_id, row in stored.items():
            if row_id not in kept_ids:
                rematch.add(row.xero_line_item_id)
                self.db.delete(row)
        base = utc_now()
        resized: list[XeroInvoiceLineItem] = []  # lines whose sale is matched again: pack size as it is now
        for position, line in enumerate(lines):
            amount, tax = line_amounts(line.quantity, line.unit_amount, line.tax_type)
            values = {
                "product_mapping_id": line.product_mapping_id,
                "invoice_item_id": line.invoice_item_id,
                "item_code": line.item_code,
                "description": line.description,
                "quantity": line.quantity,
                "unit_amount": line.unit_amount,
                "line_amount": amount,
                "tax_type": line.tax_type,
                "tax_amount": tax,
                # Matching and printing read lines in created_at order: keep the order entered.
                "created_at": base + timedelta(microseconds=position),
            }
            if line.id is not None:
                row = stored[line.id]
                if row.product_mapping_id != line.product_mapping_id or Decimal(str(row.quantity)) != line.quantity:
                    rematch.add(row.xero_line_item_id)
                    resized.append(row)
                elif row.units_per_line is None:
                    resized.append(row)
                for key, value in values.items():
                    setattr(row, key, value)
                continue
            row_id = uuid.uuid4()
            row = XeroInvoiceLineItem(
                id=row_id,
                org_id=invoice.org_id,
                invoice_id=invoice.id,
                xero_line_item_id=sale_key(row_id),
                **values,
            )
            self.db.add(row)
            resized.append(row)
        self.db.flush()
        # A draft's pack sizes are fixed when it is approved. On an approved invoice a line keeps the
        # pack size it was sold at; only a line whose sale is matched again (new, or its product or
        # quantity changed) takes the mapping's pack size as it is now, as that matching does.
        if invoice.status == "DRAFT":
            for row in self.lines(invoice.org_id, invoice.id):
                row.units_per_line = None
        else:
            self._record_pack_sizes(invoice.org_id, resized)
        self._set_totals(invoice)
        return rematch

    def _record_pack_sizes(self, org_id: UUID, rows: list[XeroInvoiceLineItem]) -> None:
        """Fix each line's pack size from its product mapping as it is now (None when unmapped). A
        credit of the line inherits this, so it brings back a case as this sale sold it (!852 review)."""
        mapping_ids = {r.product_mapping_id for r in rows if r.product_mapping_id is not None}
        sizes = (
            dict(
                self.db.query(ProductMapping.id, ProductMapping.units_per_line)
                .filter(ProductMapping.org_id == org_id, ProductMapping.id.in_(mapping_ids))
                .all()
            )
            if mapping_ids
            else {}
        )
        for row in rows:
            row.units_per_line = (
                int(sizes.get(row.product_mapping_id) or 1) if row.product_mapping_id is not None else None
            )

    def _set_totals(self, invoice: XeroInvoice) -> None:
        rows = self.lines(invoice.org_id, invoice.id)
        sub_total = sum((Decimal(str(r.line_amount)) for r in rows), Decimal("0"))
        total_tax = sum((Decimal(str(r.tax_amount)) for r in rows), Decimal("0"))
        invoice.sub_total = money(sub_total)
        invoice.total_tax = money(total_tax)
        invoice.total = money(sub_total + total_tax)
        paid = Decimal(str(invoice.amount_paid or 0))
        invoice.amount_paid = paid
        # Approved credit notes come off what is owed (SALES-NX-CREDITS); a draft invoice has none.
        from app.features.crm.services.bize_credit_notes import credited_total

        credited = credited_total(self.db, invoice.org_id, invoice.id) if invoice.status != "DRAFT" else Decimal("0")
        invoice.amount_due = money(max(invoice.total - paid - credited, Decimal("0")))

    def _default_due_date(self, org_id: UUID, contact: XeroContact | None, invoice_date: date) -> date | None:
        from app.features.crm.services.crm_service import _suggest_due_date_from_terms

        due = _suggest_due_date_from_terms(invoice_date, contact.payment_terms) if contact else None
        if due is None:
            settings = self.settings(org_id)
            if settings is not None and settings.default_due_days is not None:
                due = invoice_date + timedelta(days=int(settings.default_due_days))
        return due

    def _emit(self, invoice: XeroInvoice, event_type: str, actor_id: UUID | None, **extra) -> None:
        EventWriter(self.db, invoice.org_id).emit(
            event_type=event_type,
            entity_type="crm_invoice",
            entity_id=invoice.id,
            payload={
                "source": SOURCE,
                "xero_invoice_id": invoice.xero_invoice_id,
                "invoice_number": invoice.invoice_number,
                "status": invoice.status,
                "contact_id": str(invoice.contact_id) if invoice.contact_id else None,
                "total": str(invoice.total) if invoice.total is not None else None,
                **extra,
            },
            actor_id=actor_id,
        )

    def _take_sync_lock(self, org_id: UUID) -> None:
        from app.features.xero_sync.services.org_lock import take_org_transaction_lock

        if not take_org_transaction_lock(self.db, org_id, SYNC_LOCK_WAIT_MS):
            raise InvoiceConflictError("A sync is running, try again in a moment")

    # lifecycle

    def create_draft(
        self, org_id: UUID, contact_id: UUID, data: dict, actor_id: UUID | None, *, commit: bool = True
    ) -> XeroInvoice:
        """``commit=False`` leaves the transaction to the caller, who creates and approves in one (billing)."""
        with start_span("crm.bize_invoice.create", attributes={"org_id": str(org_id)}):
            contact = self._contact(org_id, contact_id)
            if str(data.get("invoice_status") or "DRAFT").strip().upper() != "DRAFT":
                raise InvoiceError("Invoices are created as drafts. Approve the draft once it is checked.")
            invoice_date = _date(data.get("invoice_date"), "invoice_date") or sales_today()
            due_date = _date(data.get("due_date"), "due_date") or self._default_due_date(org_id, contact, invoice_date)
            if due_date is not None and due_date < invoice_date:
                raise InvoiceError("due_date can't be before invoice_date")
            lines = self._parse_lines(org_id, data.get("line_items"), self._gst_terms(org_id)[0])
            from app.features.crm.services.sales_sources import base_currency

            row_id = uuid.uuid4()
            invoice = XeroInvoice(
                id=row_id,
                org_id=org_id,
                source=SOURCE,
                xero_invoice_id=sale_key(row_id),
                xero_tenant_id=None,
                contact_id=contact.id,
                xero_contact_id=None,
                invoice_type=INVOICE_TYPE,
                status="DRAFT",
                reference=_text(data.get("reference"), "reference", 255),
                currency_code=base_currency(self.db, org_id),
                date=invoice_date,
                due_date=due_date,
                amount_paid=Decimal("0"),
            )
            self.db.add(invoice)
            self.db.flush()
            self._write_lines(invoice, lines)
            self._emit(invoice, "crm_invoice.created", actor_id, line_item_count=len(lines))
            if commit:
                self.db.commit()
            return invoice

    def update(
        self, org_id: UUID, invoice_id: UUID, data: dict, actor_id: UUID | None, *, can_approve: bool
    ) -> tuple[XeroInvoice, dict]:
        """Edit a draft or an approved invoice; a paid or void one is read-only (decision 3). On an
        approved invoice the lines whose product or quantity changed, and lines removed, give their
        stock back and are matched again, under the org's sync lock as approving is. Editing an approved
        invoice moves stock, so it needs ``can_approve`` (founder, 2026-12-22). ``seen`` is
        ``{updated_at, gst_registered}`` as the page showed them: if either has changed since, nothing is saved."""
        from app.features.crm.services.sale_overlaps import SaleOverlapService
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService, require_held
        from app.features.crm.services.shown import require_as_shown

        self._invoice(org_id, invoice_id)
        approved = self._invoice(org_id, invoice_id).status == "AUTHORISED"
        if approved and not can_approve:
            raise InvoiceForbiddenError("Only someone who can approve invoices can edit one that's been approved")
        if approved:
            self._take_sync_lock(org_id)
        invoice = self._invoice(org_id, invoice_id, lock=True)
        if invoice.status not in {"DRAFT", "AUTHORISED"}:
            raise InvoiceChangedError("A paid or void invoice can't be edited")
        if (invoice.status == "AUTHORISED") != approved:
            raise InvoiceChangedError("This invoice changed while you were editing it. Reload it and try again.")
        registered, gst_number = self._gst_terms(org_id, invoice)
        if "seen" in data:  # what the page showed when Edit was pressed: a save can't undo what it never showed
            seen = data["seen"]
            if isinstance(seen, dict) and "gst_registered" in seen:
                # It decides the total the person saw, and a draft follows the settings.
                seen = dict(seen)
                was, now = seen.pop("gst_registered"), registered is not False
                require_as_shown(
                    {"gst_registered": was}, {"gst_registered": now}, self.GST_CHANGED, InvoiceChangedError
                )
            require_as_shown(seen, {"updated_at": invoice.updated_at}, self.CHANGED, InvoiceChangedError)
        credited = approved and self._has_active_credit(invoice)
        if "contact_id" in data:
            new_contact = _uuid(data.get("contact_id"), "contact_id")
            if new_contact is None:
                raise InvoiceError("contact_id is required")
            if credited and new_contact != invoice.contact_id:
                raise InvoiceConflictError(self.CREDITED)
            invoice.contact_id = self._contact(org_id, new_contact).id
        original_date = invoice.date
        if "invoice_date" in data:
            invoice.date = _date(data.get("invoice_date"), "invoice_date") or invoice.date
        if "due_date" in data:
            invoice.due_date = _date(data.get("due_date"), "due_date")
            if approved and invoice.due_date is None:
                raise InvoiceError("An approved invoice needs a due date")
        if "reference" in data:
            invoice.reference = _text(data.get("reference"), "reference", 255)
        if invoice.due_date is not None and invoice.date is not None and invoice.due_date < invoice.date:
            raise InvoiceError("due_date can't be before invoice_date")
        if credited and "invoice_date" in data and invoice.date != original_date:
            raise InvoiceConflictError(self.CREDITED)
        summary: dict = {}
        returned = self._returned_keys(invoice) if approved else set()
        if returned and "invoice_date" in data and invoice.date != original_date:
            # A new date can re-match every line (go-live), putting back stock a return already put back.
            raise InvoiceConflictError("Customer returns are recorded against this invoice, so its date can't change")
        # Only lines whose product or quantity changed, and new lines, are matched again: an edit that
        # changes neither (price, description, GST, reference, due date) moves no stock at all, even if
        # go-live, free stock or a pack size changed since the sale (!852 review). A new date can move
        # the invoice across go-live, so it matches every line.
        redated = "invoice_date" in data and invoice.date != original_date
        rematch: frozenset[str] = frozenset()
        traceability = SalesTraceabilityService(self.db)
        shipped: dict[str, tuple[UUID, UUID]] = {}  # where each changed line's stock came from
        if approved and invoice.issuer_gst_registered is None:
            # Approved before the registration was kept on the invoice: fix it now, from what the
            # invoice charged, so this edit and every later print read the same registration.
            invoice.issuer_gst_registered, invoice.issuer_gst_number = registered, gst_number
        if approved and redated and "line_items" not in data:
            self._lock_sale_lines(invoice)
        if "line_items" in data:
            before = {row.xero_line_item_id for row in self.lines(org_id, invoice.id)}
            lines = self._parse_lines(org_id, data.get("line_items"), registered, invoice)
            if credited and self._lines_differ(invoice, lines):
                raise InvoiceConflictError(self.CREDITED)
            if approved:
                changed = self._changed_keys(invoice, lines)
                if changed & returned:
                    raise InvoiceConflictError(
                        "A customer return is recorded against a line you changed. Its product and "
                        "quantity can't change, and it can't be removed."
                    )
                # Every sale line this edit may undo, before any batch moves (wb SALES-NX-LOCK-ORDER):
                # a new date can undo any line of the invoice, not only the ones changed.
                held = self._lock_sale_lines(invoice, None if redated else changed)
                if redated or changed or any(line.id is None for line in lines):
                    traceability.lock_batches(
                        org_id,
                        [invoice],
                        only=None if redated else frozenset(changed),
                        outputs=self._outputs(org_id, lines),
                    )
                with _returns_conflict():
                    for key in sorted(changed):
                        existing = traceability._line_allocations(org_id, invoice.xero_invoice_id, key)
                        if (before_edit := traceability._shipped_from(org_id, existing)) is not None:
                            shipped[key] = before_edit
                        require_held(existing, held)
                        traceability._reverse_allocations(existing, invoice=invoice)
            self._write_lines(invoice, lines)
            if approved:
                after = {row.xero_line_item_id for row in self.lines(org_id, invoice.id)}
                rematch = frozenset((after - before) | (after & changed))
        if approved and (redated or rematch):
            with _returns_conflict():
                summary = traceability._reconcile_invoice(
                    org_id, invoice, only=None if redated else rematch, shipped=shipped
                )
        if approved:
            # It may match a Xero sale now, or no longer.
            summary = {**summary, **_left_for_sync(SaleOverlapService(self.db).settle(org_id, wait=False))}
        invoice.updated_at = utc_now()
        self._emit(
            invoice,
            "crm_invoice.updated",
            actor_id,
            fields=sorted(k for k in data if isinstance(k, str) and k != "seen"),
            **({"matching": summary} if approved else {}),
        )
        self.db.commit()
        return invoice, summary

    # An approved credit note is measured against the invoice as it was credited: its customer, date,
    # lines and total. Reference and due date still edit (decision 3); the rest waits for the credit
    # note to be voided (SALES-NX-CREDITS).
    CREDITED = (
        "A credit note is approved against this invoice, so its customer, date and lines can't change. "
        "Void the credit note first."
    )

    CHANGED = "Someone changed this invoice while you had it open. Nothing was saved."
    GST_CHANGED = "Your GST registration changed while you had this invoice open. Nothing was saved."

    def _has_active_credit(self, invoice: XeroInvoice) -> bool:
        from app.features.crm.services.bize_credit_notes import has_active_credit

        return has_active_credit(self.db, invoice.org_id, invoice.id)

    def _lines_differ(self, invoice: XeroInvoice, lines: list[_Line]) -> bool:
        """Whether ``lines`` adds, removes or changes the product, quantity, price or GST of any line."""
        stored = {row.id: row for row in self.lines(invoice.org_id, invoice.id)}
        if any(line.id is None for line in lines) or {line.id for line in lines} != set(stored):
            return True
        return any(
            stored[line.id].product_mapping_id != line.product_mapping_id
            or Decimal(str(stored[line.id].quantity)) != line.quantity
            or Decimal(str(stored[line.id].unit_amount)) != line.unit_amount
            or (stored[line.id].tax_type or NO_GST) != line.tax_type
            for line in lines
        )

    def _lock_sale_lines(self, invoice: XeroInvoice, keys: set[str] | None = None) -> set[UUID]:
        """Lock the sale lines of these lines (all of the invoice's with None), in id order, before any
        stock moves. Every writer takes sale lines, then batches (wb XERO-VOID-AFTER-RETURN); locking a
        later line after an earlier line's batch can deadlock with a return being recorded."""
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        if keys is None:
            keys = {row.xero_line_item_id for row in self.lines(invoice.org_id, invoice.id)}
        with _returns_conflict():
            return SalesTraceabilityService(self.db).lock_invoice_lines(
                invoice.org_id, {(invoice.xero_invoice_id, key) for key in keys}
            )

    def _outputs(self, org_id: UUID, lines: list[_Line]) -> set[UUID]:
        """The workflow outputs these lines sell."""
        rows = self.db.query(ProductMapping.biz_e_source_output_id).filter(
            ProductMapping.org_id == org_id,
            ProductMapping.id.in_({line.product_mapping_id for line in lines if line.product_mapping_id}),
            ProductMapping.biz_e_source_output_id.isnot(None),
        )
        return {output_id for (output_id,) in rows}

    def _changed_keys(self, invoice: XeroInvoice, lines: list[_Line]) -> set[str]:
        """Keys of stored lines that ``lines`` removes or changes the product or quantity of."""
        sent = {line.id: line for line in lines if line.id is not None}
        changed = set()
        for row in self.lines(invoice.org_id, invoice.id):
            line = sent.get(row.id)
            if (
                line is None
                or row.product_mapping_id != line.product_mapping_id
                or Decimal(str(row.quantity)) != line.quantity
            ):
                changed.add(row.xero_line_item_id)
        return changed

    def _returned_keys(self, invoice: XeroInvoice) -> set[str]:
        """Keys of the invoice's lines that a customer return was recorded against. The return put
        its units back already: reversing that line's sale would put them back a second time."""
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
        from app.features.crm.models.sales_return import SalesReturn

        rows = (
            self.db.query(SalesFifoAllocation.xero_line_key)
            .join(
                SalesReturn,
                (SalesReturn.org_id == SalesFifoAllocation.org_id)
                & (SalesReturn.allocation_id == SalesFifoAllocation.id),
            )
            .filter(
                SalesFifoAllocation.org_id == invoice.org_id,
                SalesFifoAllocation.xero_invoice_id == invoice.xero_invoice_id,
            )
            .distinct()
        )
        return {key for (key,) in rows}

    def delete_draft(self, org_id: UUID, invoice_id: UUID, actor_id: UUID | None) -> None:
        invoice = self._invoice(org_id, invoice_id, lock=True)
        if invoice.status != "DRAFT":
            raise InvoiceConflictError("Only a draft can be deleted. Void an approved invoice instead.")
        self._emit(invoice, "crm_invoice.deleted", actor_id)
        self.db.delete(invoice)
        self.db.commit()

    def approve(
        self,
        org_id: UUID,
        invoice_id: UUID,
        actor_id: UUID | None,
        *,
        shown: Any = None,
        ship_from: Any = None,
        commit: bool = True,
    ) -> tuple[XeroInvoice, dict]:
        """Number the draft, fix its totals and take its stock, in one transaction (stored as AUTHORISED,
        the status every Sales report counts). ``shown`` is what the person was looking at when they said
        yes (``shown.py``); if any of it has changed, nothing happens. ``ship_from`` is ``{line key: site id}``,
        their answers to ``sites_to_choose``; a line left out waits on Batch matching if it still has to ask."""
        from app.features.crm.services.mapping_rules import products_off
        from app.features.crm.services.sale_overlaps import SaleOverlapService
        from app.features.crm.services.shown import require_as_shown

        chosen = _chosen_sites(ship_from)
        with start_span("crm.bize_invoice.approve", attributes={"org_id": str(org_id)}):
            # Look first without locking, so another org's id or a Xero invoice answers 404/409
            # without waiting on this org's sync.
            self._invoice(org_id, invoice_id)
            self._take_sync_lock(org_id)
            invoice = self._invoice(org_id, invoice_id, lock=True)
            if invoice.status != "DRAFT":
                raise InvoiceConflictError("This invoice is already approved")
            settings = self.settings(org_id, lock=True)
            if (
                settings is None
                or not (settings.legal_name or "").strip()
                or settings.gst_registered is None
                or (settings.gst_registered and not (settings.gst_number or "").strip())
            ):
                raise InvoiceConflictError("Set up invoice details first")
            require_as_shown(
                shown,
                {
                    "updated_at": invoice.updated_at,
                    "gst_registered": bool(settings.gst_registered),
                    "products_off": [row["product_mapping_id"] for row in products_off(self.db, invoice)],
                },
                "This invoice changed while you were looking at it, so nothing was approved. Check it, "
                "then approve again.",
            )
            lines = self.lines(org_id, invoice.id)
            if not lines:
                raise InvoiceError("At least one line item is required")
            if invoice.date is None:
                raise InvoiceError("invoice_date is required")
            if invoice.due_date is None:
                raise InvoiceError("Set a due date before approving")
            # Freeze totals against the settings as they are now (F3: no GST unless registered).
            for line in lines:
                if not settings.gst_registered:
                    line.tax_type = NO_GST
                amount, tax = line_amounts(
                    Decimal(str(line.quantity)), Decimal(str(line.unit_amount)), line.tax_type or NO_GST
                )
                line.line_amount, line.tax_amount = amount, tax
            # Fix each line's pack size now, in the same transaction as the matching below takes its
            # stock: a credit of the line brings back a case as this sale sold it (!852 review).
            self._record_pack_sizes(org_id, lines)
            self.db.flush()
            invoice.amount_paid = Decimal("0")
            self._set_totals(invoice)
            invoice.invoice_number = format_invoice_number(settings.number_prefix, settings.next_number)
            settings.next_number = settings.next_number + 1
            invoice.status = "AUTHORISED"
            invoice.authorised_at = utc_now()
            invoice.authorised_by = actor_id
            invoice.issuer_gst_registered = bool(settings.gst_registered)
            invoice.issuer_gst_number = (
                ((settings.gst_number or "").strip() or None) if settings.gst_registered else None
            )
            self.db.flush()
            # Xero may already have this sale, so that is put right first.
            summary = SaleOverlapService(self.db).settle(org_id, sale=invoice, chosen=chosen)
            self._emit(invoice, "crm_invoice.approved", actor_id, matching=summary)
            if commit:
                self.db.commit()
            return invoice, summary

    def void(self, org_id: UUID, invoice_id: UUID, actor_id: UUID | None) -> XeroInvoice:
        from app.features.crm.services.sale_overlaps import SaleOverlapService
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        self._invoice(org_id, invoice_id)
        self._take_sync_lock(org_id)
        invoice = self._invoice(org_id, invoice_id, lock=True)
        if invoice.status == "VOIDED":
            raise InvoiceConflictError("This invoice is already void")
        if invoice.status == "DRAFT":
            raise InvoiceConflictError("A draft isn't issued yet. Delete it instead.")
        if invoice.status != "AUTHORISED" or Decimal(str(invoice.amount_paid or 0)) != 0:
            raise InvoiceConflictError("A paid invoice can't be voided. Issue a credit note instead.")
        if self._has_active_credit(invoice):
            # A credit note counts against this sale: voiding it too would take the credit off twice.
            raise InvoiceConflictError("A credit note is approved against this invoice. Void the credit note first.")
        if self._returned_keys(invoice):
            # Voiding puts every sold unit back on its batch; the returned ones are back already.
            raise InvoiceConflictError("Customer returns are recorded against this invoice, so it can't be voided")
        invoice.status = "VOIDED"
        invoice.voided_at = utc_now()
        invoice.amount_due = Decimal("0")
        self.db.flush()
        # Reconcile sees a sale no longer active and puts its stock back on the batches it came from.
        with _returns_conflict():
            summary = SalesTraceabilityService(self.db)._reconcile_invoice(org_id, invoice)
        # A Xero invoice held for this one counts again.
        summary = {**summary, **_left_for_sync(SaleOverlapService(self.db).settle(org_id, wait=False))}
        self._emit(invoice, "crm_invoice.voided", actor_id, matching=summary)
        self.db.commit()
        return invoice, summary

    def mark_paid(self, org_id: UUID, invoice_id: UUID, data: dict, actor_id: UUID | None) -> XeroInvoice:
        """Mark an approved invoice paid in full, by hand (decision 4: no bank feeds; biz-e is not
        accounting software). The caller must confirm; after this the invoice is read-only."""
        if data.get("confirm") is not True:
            raise InvoiceError("Confirm that this invoice has been paid in full")
        paid_on = _date(data.get("paid_on"), "paid_on") or sales_today()
        invoice = self._invoice(org_id, invoice_id, lock=True)
        if invoice.status == "PAID":
            raise InvoiceConflictError("This invoice is already marked paid")
        if invoice.status != "AUTHORISED":
            raise InvoiceConflictError("Only an approved invoice can be marked paid")
        if invoice.date is not None and paid_on < invoice.date:
            raise InvoiceError("paid_on can't be before the invoice date")
        from app.features.crm.services.bize_credit_notes import credited_total

        invoice.status = "PAID"
        # Paid in full: the total less what approved credit notes took off it (SALES-NX-CREDITS).
        credited = credited_total(self.db, org_id, invoice.id)
        invoice.amount_paid = money(max(Decimal(str(invoice.total)) - credited, Decimal("0")))
        invoice.amount_due = Decimal("0")
        invoice.fully_paid_on_date = paid_on
        invoice.paid_marked_at = utc_now()
        invoice.paid_marked_by = actor_id
        self._emit(invoice, "crm_invoice.marked_paid", actor_id, paid_on=paid_on.isoformat())
        self.db.commit()
        return invoice

    # settings

    def update_settings(self, org_id: UUID, data: dict) -> SalesInvoiceSettings:
        settings = self.settings(org_id, lock=True)
        if settings is None:
            settings = SalesInvoiceSettings(org_id=org_id)
            self.db.add(settings)
        for field, limit in (
            ("legal_name", 255),
            ("trading_name", 255),
            ("address", 2000),
            ("email", 255),
            ("phone", 50),
            ("payment_instructions", 2000),
            ("footer_note", 2000),
        ):
            if field in data:
                setattr(settings, field, _text(data.get(field), field, limit))
        if "gst_registered" in data:
            value = data.get("gst_registered")
            if not isinstance(value, bool):
                raise InvoiceError("gst_registered must be true or false")
            settings.gst_registered = value
        if "gst_number" in data:
            raw = _text(data.get("gst_number"), "gst_number", 20)
            digits = "".join(ch for ch in raw or "" if ch.isdigit())
            if raw and (len(digits) not in (8, 9) or any(ch not in "0123456789- " for ch in raw)):
                raise InvoiceError("gst_number must be an 8 or 9 digit GST number")
            settings.gst_number = raw
        if "default_due_days" in data:
            raw = data.get("default_due_days")
            if raw in (None, ""):
                settings.default_due_days = None
            elif isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 365:
                raise InvoiceError("default_due_days must be a whole number from 0 to 365")
            else:
                settings.default_due_days = raw
        numbering = {k for k in ("number_prefix", "next_number") if k in data}
        if numbering:
            issued = (
                self.db.query(func.count(XeroInvoice.id))
                .filter(
                    XeroInvoice.org_id == org_id,
                    XeroInvoice.source == SOURCE,
                    XeroInvoice.invoice_number.isnot(None),
                )
                .scalar()
            )
            changing = ("number_prefix" in data and data.get("number_prefix") != settings.number_prefix) or (
                "next_number" in data and data.get("next_number") != settings.next_number
            )
            if issued and changing:
                raise InvoiceConflictError("Numbering can't change once an invoice has been approved")
            if "number_prefix" in data:
                prefix = data.get("number_prefix")
                if (
                    not isinstance(prefix, str)
                    or len(prefix) > 10
                    or not all(ch.isalnum() or ch in "-/_" for ch in prefix)
                ):
                    raise InvoiceError("number_prefix must be up to 10 letters, digits, '-', '/' or '_'")
                settings.number_prefix = prefix
            if "next_number" in data:
                start = data.get("next_number")
                if isinstance(start, bool) or not isinstance(start, int) or not 1 <= start <= 99_999_999:
                    raise InvoiceError("next_number must be a whole number from 1")
                settings.next_number = start
        self._update_credit_note_numbering(org_id, settings, data)
        if settings.gst_registered and not settings.gst_number:
            raise InvoiceError("A GST registered business needs its GST number")
        settings.updated_at = utc_now()
        self.db.commit()
        return settings

    def _update_credit_note_numbering(self, org_id: UUID, settings: SalesInvoiceSettings, data: dict) -> None:
        """Credit notes number from their own sequence (F2: ``CN-``), locked as invoices' is once one
        is approved."""
        if not {"credit_note_prefix", "next_credit_note_number"} & set(data):
            return
        from app.features.crm.models.xero_credit_note import XeroCreditNote

        issued = (
            self.db.query(func.count(XeroCreditNote.id))
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.source == SOURCE,
                XeroCreditNote.number.isnot(None),
            )
            .scalar()
        )
        changing = ("credit_note_prefix" in data and data.get("credit_note_prefix") != settings.credit_note_prefix) or (
            "next_credit_note_number" in data
            and data.get("next_credit_note_number") != settings.next_credit_note_number
        )
        if issued and changing:
            raise InvoiceConflictError("Credit note numbering can't change once a credit note has been approved")
        if "credit_note_prefix" in data:
            prefix = data.get("credit_note_prefix")
            if not isinstance(prefix, str) or len(prefix) > 10 or not all(ch.isalnum() or ch in "-/_" for ch in prefix):
                raise InvoiceError("credit_note_prefix must be up to 10 letters, digits, '-', '/' or '_'")
            settings.credit_note_prefix = prefix
        if "next_credit_note_number" in data:
            start = data.get("next_credit_note_number")
            if isinstance(start, bool) or not isinstance(start, int) or not 1 <= start <= 99_999_999:
                raise InvoiceError("next_credit_note_number must be a whole number from 1")
            settings.next_credit_note_number = start


def issued_gst_registration(
    invoice: XeroInvoice, lines: list[XeroInvoiceLineItem], settings: SalesInvoiceSettings | None
) -> tuple[bool, str | None]:
    """``(registered, GST number)`` an issued invoice was approved under: its own snapshot, never the
    settings as they are now. Editing (which GST a line may charge) and printing (title, GST number,
    GST column) both read this, so the lines, totals, HTML and PDF always agree.

    An invoice approved before the snapshot was kept (both NULL) falls back to the settings, except
    that GST it actually charged always counts as registered."""
    if invoice.issuer_gst_registered is not None:
        registered = bool(invoice.issuer_gst_registered)
        return registered, (invoice.issuer_gst_number if registered else None)
    registered = bool(settings and settings.gst_registered)
    charged = bool(Decimal(str(invoice.total_tax or 0))) or any(line.tax_type == GST for line in lines)
    number = ((settings.gst_number or "").strip() or None) if settings is not None else None
    if registered or charged:
        return True, number
    return False, None


# --- logo (SALES-NX-PRINT, AC15) ---------------------------------------------------------------

LOGO_MAX_BYTES = 512 * 1024
# What the bytes must start with: the file's name and declared type are never trusted.
_LOGO_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
LOGO_MAX_PIXELS = 4000  # a side; keeps a decompression bomb out of the PDF renderer


class LogoTooLargeError(InvoiceError):
    status = 413


def sniff_logo(content: bytes) -> str:
    """The logo's real type, from its bytes: PNG or JPEG that actually decodes, else 400."""
    if len(content) > LOGO_MAX_BYTES:
        raise LogoTooLargeError("The logo must be 512 KB or smaller")
    if not content:
        raise InvoiceError("Choose a PNG or JPEG file for the logo")
    for signature, mime in _LOGO_SIGNATURES:
        if content.startswith(signature):
            from io import BytesIO

            from PIL import Image, UnidentifiedImageError

            try:
                # verify() checks the structure (a PNG's chunks and checksums) but not every JPEG
                # scan, so a JPEG cut short passes it. Decode the pixels too, once the size is known
                # to be in bounds: a damaged image is refused here, not when a PDF draws it.
                with Image.open(BytesIO(content)) as image:
                    width, height = image.size
                    image.verify()
                if not (0 < width <= LOGO_MAX_PIXELS and 0 < height <= LOGO_MAX_PIXELS):
                    raise InvoiceError(f"The logo must be at most {LOGO_MAX_PIXELS} pixels on each side")
                with Image.open(BytesIO(content)) as image:
                    image.load()
            except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
                break
            return mime
    raise InvoiceError("The logo must be a PNG or JPEG image")


def set_logo(db: Session, org_id: UUID, content: bytes) -> SalesInvoiceSettings:
    mime = sniff_logo(content)
    service = BizeInvoiceService(db)
    settings = service.settings(org_id, lock=True)
    if settings is None:
        settings = SalesInvoiceSettings(org_id=org_id)
        db.add(settings)
    settings.logo, settings.logo_mime = content, mime
    settings.updated_at = utc_now()
    db.commit()
    return settings


def clear_logo(db: Session, org_id: UUID) -> SalesInvoiceSettings | None:
    settings = BizeInvoiceService(db).settings(org_id, lock=True)
    if settings is not None and settings.logo is not None:
        settings.logo, settings.logo_mime = None, None
        settings.updated_at = utc_now()
    db.commit()
    return settings


def _chosen_sites(value: Any) -> dict[str, UUID]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvoiceError("ship_from must give a site for each line")
    chosen = {str(key): _uuid(site_id, "ship_from") for key, site_id in value.items()}
    return {key: site_id for key, site_id in chosen.items() if site_id is not None}


def serialise_settings(settings: SalesInvoiceSettings | None) -> dict:
    from app.features.crm.models.sales_invoice import DEFAULT_CREDIT_NOTE_PREFIX, DEFAULT_NUMBER_PREFIX, FIRST_NUMBER

    if settings is None:
        return {
            "configured": False,
            "legal_name": None,
            "trading_name": None,
            "gst_registered": None,
            "gst_number": None,
            "address": None,
            "email": None,
            "phone": None,
            "payment_instructions": None,
            "footer_note": None,
            "number_prefix": DEFAULT_NUMBER_PREFIX,
            "next_number": FIRST_NUMBER,
            "next_invoice_number": format_invoice_number(DEFAULT_NUMBER_PREFIX, FIRST_NUMBER),
            "credit_note_prefix": DEFAULT_CREDIT_NOTE_PREFIX,
            "next_credit_note_number": FIRST_NUMBER,
            "next_credit_note": format_invoice_number(DEFAULT_CREDIT_NOTE_PREFIX, FIRST_NUMBER),
            "default_due_days": None,
            "has_logo": False,
            "ready_to_approve": False,
        }
    ready = bool(
        (settings.legal_name or "").strip()
        and settings.gst_registered is not None
        and (not settings.gst_registered or (settings.gst_number or "").strip())
    )
    return {
        "configured": True,
        "legal_name": settings.legal_name,
        "trading_name": settings.trading_name,
        "gst_registered": settings.gst_registered,
        "gst_number": settings.gst_number,
        "address": settings.address,
        "email": settings.email,
        "phone": settings.phone,
        "payment_instructions": settings.payment_instructions,
        "footer_note": settings.footer_note,
        "number_prefix": settings.number_prefix,
        "next_number": settings.next_number,
        "next_invoice_number": format_invoice_number(settings.number_prefix, settings.next_number),
        "credit_note_prefix": settings.credit_note_prefix,
        "next_credit_note_number": settings.next_credit_note_number,
        "next_credit_note": format_invoice_number(settings.credit_note_prefix, settings.next_credit_note_number),
        "default_due_days": settings.default_due_days,
        "has_logo": settings.logo is not None,
        "ready_to_approve": ready,
    }
