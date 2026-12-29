"""Credit notes issued in biz-e against biz-e invoices (spec .agents/specs/sales_without_xero.md,
"Credit notes", SALES-NX-CREDITS, AC13).

A biz-e credit note is a ``xero_credit_notes`` row with ``source = 'bize'`` and the permanent key
``'bize:<id>'``, so it reaches every Sales figure through the path a Xero credit note already takes:

* money: ``raw_fields`` carries the same ``sub_total`` / ``total_tax`` / per-line snapshot the Xero sync
  stores, so ``RevenueTotal`` and ``LineRevenue`` take its ex-GST amount off the period it is dated in;
* goods: each line naming a product is listed by ``credit_note_returns.pending`` and the physical return
  is recorded through ``sales_returns.record_return``, which alone moves stock, once per unit (a credit
  note never moves stock itself; docs/returns-and-credits.md). ``allocated_invoice_ids`` holds the
  credited invoice's sale key, so the return goes back onto the batch that invoice line was sold from.

Lifecycle::

    DRAFT --approve--> AUTHORISED --void--> VOIDED
      |  (edit)
    delete

Approving numbers it from its own gapless sequence (``CN-0001``, F2) and needs
``sales.invoice.approve``, as approving an invoice does (decision 7). The credit allowed on an invoice
is its total less the credit notes already approved against it (G7, 400). biz-e credit notes are never
sent to Xero, and the Xero sync never reads or writes them (decision 1).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_invoice import SalesInvoiceSettings, format_invoice_number
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.bize_invoices import (
    GST,
    KEY_PREFIX,
    MAX_INVOICE_TOTAL,
    MAX_LINE_TOTAL,
    MAX_LINES,
    NO_GST,
    SOURCE,
    InvoiceChangedError,
    InvoiceConflictError,
    InvoiceError,
    InvoiceNotFoundError,
    _date,
    _decimal,
    _text,
    _uuid,
    issued_gst_registration,
    line_amounts,
    money,
)
from app.features.crm.services.sale_overlaps import SaleOverlapService
from app.features.crm.services.shown import require_as_shown
from app.observability import get_logger, start_span

logger = get_logger(__name__)

ACTIVE = ("AUTHORISED", "PAID")  # the statuses every Sales figure counts, as for Xero's notes
CREDIT_TYPE = "ACCRECCREDIT"  # Xero's type for a sales credit note; kept in raw_fields as the sync does


def credited_total(db: Session, org_id: UUID, invoice_id: UUID) -> Decimal:
    """GST-inclusive total of the approved biz-e credit notes against one invoice."""
    total = (
        db.query(func.coalesce(func.sum(XeroCreditNote.total), 0))
        .filter(
            XeroCreditNote.org_id == org_id,
            XeroCreditNote.source == SOURCE,
            XeroCreditNote.invoice_id == invoice_id,
            XeroCreditNote.status.in_(ACTIVE),
        )
        .scalar()
    )
    return money(Decimal(str(total or 0)))


def has_active_credit(db: Session, org_id: UUID, invoice_id: UUID) -> bool:
    return (
        db.query(XeroCreditNote.id)
        .filter(
            XeroCreditNote.org_id == org_id,
            XeroCreditNote.source == SOURCE,
            XeroCreditNote.invoice_id == invoice_id,
            XeroCreditNote.status.in_(ACTIVE),
        )
        .first()
        is not None
    )


def refresh_amount_due(db: Session, invoice: XeroInvoice) -> None:
    """An approved, unpaid invoice is owed its total less what was paid and credited. A paid one is
    settled (decision 4): a credit on it is a refund made outside biz-e, and it stays at nothing due."""
    if invoice.status != "AUTHORISED":
        return
    paid = Decimal(str(invoice.amount_paid or 0))
    due = Decimal(str(invoice.total or 0)) - paid - credited_total(db, invoice.org_id, invoice.id)
    invoice.amount_due = money(max(due, Decimal("0")))


@dataclass
class _CreditLine:
    description: str
    quantity: Decimal
    unit_amount: Decimal
    tax_type: str
    product_mapping_id: UUID | None
    gst: bool = False  # what was chosen; ``tax_type`` is what the invoice's GST registration allows


def _same_sale(mapping_id: UUID | None, description: str | None, unit_amount: Any, tax_type: str | None) -> tuple:
    """What makes a credited line part of an invoice line's sale: the product (or, with no product, the
    words), at that price and GST."""
    words = None if mapping_id is not None else (description or "").strip()
    return (mapping_id, words, Decimal(str(unit_amount or 0)), tax_type or NO_GST)


GST_CHOICES = "gst_chosen"  # raw_fields key: {line_key: bool}, the GST each line was asked for


class BizeCreditNoteService:
    def __init__(self, db: Session):
        self.db = db

    # lookups

    def _invoice(self, org_id: UUID, invoice_id: UUID, *, lock: bool = False) -> XeroInvoice:
        query = self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.id == invoice_id)
        if lock:
            query = query.with_for_update().populate_existing()
        invoice = query.one_or_none()
        if invoice is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_id", ref_id=str(invoice_id))
            raise InvoiceNotFoundError("Invoice not found")
        if invoice.source != SOURCE:
            raise InvoiceConflictError("This invoice is managed in Xero. Credit it there.")
        return invoice

    def _note(self, org_id: UUID, note_id: UUID, *, lock: bool = False) -> XeroCreditNote:
        query = self.db.query(XeroCreditNote).filter(XeroCreditNote.org_id == org_id, XeroCreditNote.id == note_id)
        if lock:
            query = query.with_for_update().populate_existing()
        note = query.one_or_none()
        if note is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="credit_note_id", ref_id=str(note_id))
            raise InvoiceNotFoundError("Credit note not found")
        if note.source != SOURCE:
            raise InvoiceConflictError("This credit note is managed in Xero. Change it there.")
        return note

    def lines(self, org_id: UUID, note_id: UUID) -> list[XeroCreditNoteLine]:
        return (
            self.db.query(XeroCreditNoteLine)
            .filter(
                XeroCreditNoteLine.org_id == org_id,
                XeroCreditNoteLine.credit_note_id == note_id,
                XeroCreditNoteLine.is_current.is_(True),
            )
            .order_by(XeroCreditNoteLine.created_at.asc(), XeroCreditNoteLine.id.asc())
            .all()
        )

    def for_invoice(self, org_id: UUID, invoice_id: UUID) -> list[XeroCreditNote]:
        self._invoice(org_id, invoice_id)
        return (
            self.db.query(XeroCreditNote)
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.source == SOURCE,
                XeroCreditNote.invoice_id == invoice_id,
            )
            .order_by(XeroCreditNote.created_at.asc(), XeroCreditNote.id.asc())
            .all()
        )

    def _settings(self, org_id: UUID, *, lock: bool = False) -> SalesInvoiceSettings | None:
        query = self.db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == org_id)
        if lock:
            query = query.with_for_update().populate_existing()
        return query.one_or_none()

    def _charged_gst(self, invoice: XeroInvoice) -> bool:
        """Whether this invoice was issued under a GST registration (wb SALES-NX-CREDIT-GST). A credit
        gives back GST exactly when its invoice could charge it, whatever the settings say now."""
        lines = (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.org_id == invoice.org_id, XeroInvoiceLineItem.invoice_id == invoice.id)
            .all()
        )
        return issued_gst_registration(invoice, lines, self._settings(invoice.org_id))[0]

    @staticmethod
    def _creditable(invoice: XeroInvoice) -> None:
        if invoice.status not in ACTIVE:
            raise InvoiceConflictError("Only an approved or paid invoice can be credited")

    # parsing

    def _invoice_products(self, invoice: XeroInvoice) -> dict[UUID, tuple[Decimal, str, str]]:
        """Each product on the invoice: ``(quantity sold, its description, its GST)``."""
        out: dict[UUID, tuple[Decimal, str, str]] = {}
        rows = (
            self.db.query(XeroInvoiceLineItem)
            .filter(
                XeroInvoiceLineItem.org_id == invoice.org_id,
                XeroInvoiceLineItem.invoice_id == invoice.id,
                XeroInvoiceLineItem.product_mapping_id.isnot(None),
            )
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .all()
        )
        for row in rows:
            qty = Decimal(str(row.quantity or 0))
            if row.product_mapping_id in out:
                sold, description, tax_type = out[row.product_mapping_id]
                out[row.product_mapping_id] = (sold + qty, description, tax_type)
            else:
                out[row.product_mapping_id] = (qty, row.description or "", row.tax_type or NO_GST)
        return out

    def _sold_pack_sizes(self, invoice: XeroInvoice, credited: set[UUID]) -> dict[UUID, int]:
        """The pack size each credited product was sold at: what its invoice lines recorded when the
        invoice was approved. A credited product sold at two pack sizes on one invoice can't be credited
        by the case, so approving refuses until its lines agree; a line from before sizes were recorded
        falls back to the mapping's. Only ``credited`` products are looked at: a money-only adjustment,
        or a product the credit doesn't return, never needs a pack size (!852 review)."""
        if not credited:
            return {}
        rows = (
            self.db.query(XeroInvoiceLineItem.product_mapping_id, XeroInvoiceLineItem.units_per_line, ProductMapping)
            .join(
                ProductMapping,
                (ProductMapping.org_id == XeroInvoiceLineItem.org_id)
                & (ProductMapping.id == XeroInvoiceLineItem.product_mapping_id),
            )
            .filter(
                XeroInvoiceLineItem.org_id == invoice.org_id,
                XeroInvoiceLineItem.invoice_id == invoice.id,
                XeroInvoiceLineItem.product_mapping_id.in_(credited),
            )
            .all()
        )
        sizes: dict[UUID, set[int]] = {}
        names: dict[UUID, str] = {}
        for mapping_id, size, mapping in rows:
            sizes.setdefault(mapping_id, set()).add(int(size if size is not None else (mapping.units_per_line or 1)))
            names[mapping_id] = mapping.biz_e_product_name
        out: dict[UUID, int] = {}
        for mapping_id, found in sizes.items():
            if len(found) > 1:
                packs = " and ".join(str(n) for n in sorted(found))
                raise InvoiceConflictError(
                    f"{names[mapping_id]} is sold on this invoice in packs of {packs}, so a credit can't say "
                    "how many units come back. Credit it after its invoice lines share one pack size."
                )
            out[mapping_id] = found.pop()
        return out

    def _parse_lines(self, invoice: XeroInvoice, rows: Any, registered: bool) -> list[_CreditLine]:
        if not isinstance(rows, list) or not rows:
            raise InvoiceError("At least one line item is required")
        if len(rows) > MAX_LINES:
            raise InvoiceError(f"A credit note can have at most {MAX_LINES} lines")
        products = self._invoice_products(invoice)
        out: list[_CreditLine] = []
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                raise InvoiceError(f"line_items[{idx}] must be an object")
            mapping_id = _uuid(row.get("product_mapping_id"), f"line_items[{idx}].product_mapping_id")
            product = None
            if mapping_id is not None:
                product = products.get(mapping_id)
                if product is None:
                    # Another org's product, or one this invoice didn't sell: never say which.
                    logger.warning(
                        "access_denied",
                        org_id=str(invoice.org_id),
                        ref_kind="product_mapping_id",
                        ref_id=str(mapping_id),
                    )
                    raise InvoiceError(f"line_items[{idx}]: that product isn't on the invoice")
            description = _text(row.get("description"), f"line_items[{idx}].description", 4000)
            if description is None and product is not None:
                description = product[1]
            if description is None:
                raise InvoiceError(f"line_items[{idx}].description is required")
            quantity = _decimal(row.get("quantity"), f"line_items[{idx}].quantity", places=4)
            if quantity <= 0:
                raise InvoiceError(f"line_items[{idx}].quantity must be > 0")
            unit_amount = _decimal(row.get("unit_amount"), f"line_items[{idx}].unit_amount", places=4)
            if unit_amount < 0:
                raise InvoiceError(f"line_items[{idx}].unit_amount can't be negative")
            gst = row.get("gst")
            if gst is None:
                # A product credits at the GST it was sold at; any other line has GST (decision 2).
                gst = product[2] != NO_GST if product is not None else True
            if not isinstance(gst, bool):
                raise InvoiceError(f"line_items[{idx}].gst must be true or false")
            tax_type = GST if gst and registered else NO_GST  # F3
            if sum(line_amounts(quantity, unit_amount, GST)) > MAX_LINE_TOTAL:
                raise InvoiceError(f"line_items[{idx}]: quantity times unit price is too large")
            out.append(_CreditLine(description, quantity, unit_amount, tax_type, mapping_id, gst))
        if sum((sum(line_amounts(ln.quantity, ln.unit_amount, GST)) for ln in out), Decimal("0")) > MAX_INVOICE_TOTAL:
            raise InvoiceError("The credit note total is too large")
        return out

    # the limits (G7)

    def _check_limits(
        self, invoice: XeroInvoice, lines: list[_CreditLine] | list[XeroCreditNoteLine], total: Decimal
    ) -> None:
        """Credit on an invoice can't pass its total less the approved credits already against it, and a
        product can't be credited for more units than the invoice sold of it (counting earlier credits):
        each credited unit is a return the user may record, and it can only come back once. Only a
        draft is checked, and a draft never counts among the earlier credits."""
        earlier = credited_total(self.db, invoice.org_id, invoice.id)
        left = money(Decimal(str(invoice.total or 0)) - earlier)
        if total <= 0:
            raise InvoiceError("A credit note must credit more than nothing")
        if total > left:
            raise InvoiceError(
                f"Credit can't exceed the invoice total less earlier credits: {max(left, Decimal('0')):.2f} is left"
            )
        wanted: dict[UUID, Decimal] = {}
        for line in lines:
            if line.product_mapping_id is not None:
                wanted[line.product_mapping_id] = wanted.get(line.product_mapping_id, Decimal("0")) + line.quantity
        if not wanted:
            return
        credited = dict(
            self.db.query(XeroCreditNoteLine.product_mapping_id, func.sum(XeroCreditNoteLine.quantity))
            .join(
                XeroCreditNote,
                (XeroCreditNote.org_id == XeroCreditNoteLine.org_id)
                & (XeroCreditNote.id == XeroCreditNoteLine.credit_note_id),
            )
            .filter(
                XeroCreditNote.org_id == invoice.org_id,
                XeroCreditNote.source == SOURCE,
                XeroCreditNote.invoice_id == invoice.id,
                XeroCreditNote.status.in_(ACTIVE),
                XeroCreditNoteLine.is_current.is_(True),
                XeroCreditNoteLine.product_mapping_id.in_(list(wanted)),
            )
            .group_by(XeroCreditNoteLine.product_mapping_id)
            .all()
        )
        products = self._invoice_products(invoice)
        for mapping_id, qty in wanted.items():
            sold, description, _tax = products[mapping_id]
            before = Decimal(str(credited.get(mapping_id) or 0))
            if before + qty > sold:
                raise InvoiceError(
                    f"{description}: only {format(max(sold - before, Decimal('0')).normalize(), 'f')} more can "
                    "be credited (the invoice sold "
                    f"{format(sold.normalize(), 'f')})"
                )

    def _amounts(self, invoice: XeroInvoice, lines: list[_CreditLine]) -> list[tuple[Decimal, Decimal]]:
        """``(amount ex GST, GST)`` of each line. Rounding every credit by itself can add up to more than
        the invoice line did (3 at 34.78 + GST is 119.99, one is 40.00), and the last unit was then
        refused. So a line credits what everything credited of that sale comes to, this line included,
        less what approved credits already took: credited in any steps, it adds up to the invoice line."""
        nothing = (Decimal("0"),) * 3

        def totals(rows) -> dict[tuple, tuple[Decimal, ...]]:
            out: dict[tuple, tuple[Decimal, ...]] = {}
            for row in rows:
                key = _same_sale(row.product_mapping_id, row.description, row.unit_amount, row.tax_type)
                now = (Decimal(str(v or 0)) for v in (row.quantity, row.line_amount, row.tax_amount))
                out[key] = tuple(a + b for a, b in zip(out.get(key, nothing), now, strict=True))
            return out

        sold = totals(
            self.db.query(XeroInvoiceLineItem).filter(
                XeroInvoiceLineItem.org_id == invoice.org_id, XeroInvoiceLineItem.invoice_id == invoice.id
            )
        )
        credited = totals(
            self.db.query(XeroCreditNoteLine)
            .join(
                XeroCreditNote,
                (XeroCreditNote.org_id == XeroCreditNoteLine.org_id)
                & (XeroCreditNote.id == XeroCreditNoteLine.credit_note_id),
            )
            .filter(
                XeroCreditNote.org_id == invoice.org_id,
                XeroCreditNote.source == SOURCE,
                XeroCreditNote.invoice_id == invoice.id,
                XeroCreditNote.status.in_(ACTIVE),
                XeroCreditNoteLine.is_current.is_(True),
            )
        )
        out = []
        for line in lines:
            key = _same_sale(line.product_mapping_id, line.description, line.unit_amount, line.tax_type)
            before = credited.get(key, nothing)
            quantity = before[0] + line.quantity
            if key not in sold or quantity > sold[key][0]:
                amounts = line_amounts(line.quantity, line.unit_amount, line.tax_type)
            else:
                whole = sold[key][1:]
                upto = whole if quantity == sold[key][0] else line_amounts(quantity, line.unit_amount, line.tax_type)
                amounts = tuple(
                    money(max(min(a, most) - b, Decimal("0")))
                    for a, most, b in zip(upto, whole, before[1:], strict=True)
                )
            credited[key] = (quantity, before[1] + amounts[0], before[2] + amounts[1])
            out.append(amounts)
        return out

    # writing

    def _write_lines(self, note: XeroCreditNote, invoice: XeroInvoice, lines: list[_CreditLine]) -> None:
        """Make the draft's lines exactly ``lines`` (a draft has no returns, so lines are replaced)."""
        self.db.query(XeroCreditNoteLine).filter(
            XeroCreditNoteLine.org_id == note.org_id, XeroCreditNoteLine.credit_note_id == note.id
        ).delete(synchronize_session=False)
        base = utc_now()
        chosen: dict[str, bool] = {}
        amounts = self._amounts(invoice, lines)
        for position, (line, (amount, tax)) in enumerate(zip(lines, amounts, strict=True)):
            row_id = uuid.uuid4()
            chosen[f"{KEY_PREFIX}{row_id}"] = line.gst
            self.db.add(
                XeroCreditNoteLine(
                    id=row_id,
                    org_id=note.org_id,
                    credit_note_id=note.id,
                    line_key=f"{KEY_PREFIX}{row_id}",
                    description=line.description,
                    quantity=line.quantity,
                    unit_amount=line.unit_amount,
                    line_amount=amount,
                    tax_type=line.tax_type,
                    tax_amount=tax,
                    product_mapping_id=line.product_mapping_id,
                    is_current=True,
                    # Lines are read back in created_at order: keep the order entered.
                    created_at=base + timedelta(microseconds=position),
                )
            )
        self.db.flush()
        # The choice is kept apart from the tax worked out now, and approving applies it again
        # (!852 review).
        note.raw_fields = {**(note.raw_fields or {}), GST_CHOICES: chosen}
        self._set_totals(note)

    def _set_totals(self, note: XeroCreditNote) -> None:
        """Totals, and the same ``raw_fields`` snapshot the Xero sync stores, so every revenue reader
        takes this note's ex-GST amount off exactly as it does a Xero note's."""
        rows = self.lines(note.org_id, note.id)
        sub_total = money(sum((Decimal(str(r.line_amount)) for r in rows), Decimal("0")))
        total_tax = money(sum((Decimal(str(r.tax_amount)) for r in rows), Decimal("0")))
        note.total = money(sub_total + total_tax)
        note.raw_fields = {
            "type": CREDIT_TYPE,
            "status": note.status,
            "sub_total": str(sub_total),
            "total_tax": str(total_tax),
            "line_amounts": {r.line_key: str(money(Decimal(str(r.line_amount)))) for r in rows},
            "line_tax_amounts": {r.line_key: str(money(Decimal(str(r.tax_amount)))) for r in rows},
            "updated_date_utc": None,
            GST_CHOICES: (note.raw_fields or {}).get(GST_CHOICES) or {},
        }

    def _set_status(self, note: XeroCreditNote, status: str) -> None:
        note.status = status
        note.raw_fields = {**(note.raw_fields or {}), "status": status}
        note.updated_at = utc_now()

    def _emit(self, note: XeroCreditNote, event_type: str, actor_id: UUID | None, **extra) -> None:
        EventWriter(self.db, note.org_id).emit(
            event_type=event_type,
            entity_type="crm_credit_note",
            entity_id=note.id,
            payload={
                "source": SOURCE,
                "xero_credit_note_id": note.xero_credit_note_id,
                "number": note.number,
                "status": note.status,
                "invoice_id": str(note.invoice_id) if note.invoice_id else None,
                "contact_id": str(note.contact_id) if note.contact_id else None,
                "total": str(note.total) if note.total is not None else None,
                **extra,
            },
            actor_id=actor_id,
        )

    def _sync_customer(self, note: XeroCreditNote, invoice: XeroInvoice) -> None:
        """A credit note is for its invoice's customer, as the invoice names it now."""
        from app.features.crm.models.xero_contact import XeroContact

        contact = (
            self.db.query(XeroContact)
            .filter(XeroContact.org_id == note.org_id, XeroContact.id == invoice.contact_id)
            .one_or_none()
            if invoice.contact_id
            else None
        )
        note.contact_id = invoice.contact_id
        note.contact = contact.name if contact is not None else None  # display only

    def _stale(self, note: XeroCreditNote, invoice: XeroInvoice, rows: list[XeroCreditNoteLine]) -> list[str]:
        """How the invoice changed since the draft was saved, in ways that would make it wrong."""
        reasons = []
        if note.contact_id != invoice.contact_id:
            reasons.append("the invoice is now for another customer")
        if invoice.date is not None and note.date is not None and note.date < invoice.date:
            reasons.append("the credit note is dated before the invoice")
        products = self._invoice_products(invoice)
        if any(r.product_mapping_id is not None and r.product_mapping_id not in products for r in rows):
            reasons.append("a credited product isn't on the invoice any more")
        return reasons

    def _apply_fields(self, note: XeroCreditNote, invoice: XeroInvoice, data: dict) -> None:
        if "date" in data or note.date is None:
            note.date = _date(data.get("date"), "date") or note.date or sales_today()
        if invoice.date is not None and note.date < invoice.date:
            raise InvoiceError("A credit note can't be dated before the invoice it credits")
        if "reference" in data:
            note.reference = _text(data.get("reference"), "reference", 255)

    # lifecycle

    def create_draft(self, org_id: UUID, invoice_id: UUID, data: dict, actor_id: UUID | None) -> XeroCreditNote:
        with start_span("crm.bize_credit_note.create", attributes={"org_id": str(org_id)}):
            invoice = self._invoice(org_id, invoice_id)
            self._creditable(invoice)
            lines = self._parse_lines(invoice, data.get("line_items"), self._charged_gst(invoice))
            row_id = uuid.uuid4()
            from app.features.crm.models.xero_contact import XeroContact

            contact = (
                self.db.query(XeroContact)
                .filter(XeroContact.org_id == org_id, XeroContact.id == invoice.contact_id)
                .one_or_none()
                if invoice.contact_id
                else None
            )
            note = XeroCreditNote(
                id=row_id,
                org_id=org_id,
                source=SOURCE,
                xero_credit_note_id=f"{KEY_PREFIX}{row_id}",
                xero_tenant_id=None,
                contact_id=invoice.contact_id,
                contact=contact.name if contact is not None else None,  # display only
                invoice_id=invoice.id,
                # The credited sale, by its key: customer returns find the sale line through it.
                allocated_invoice_ids=[invoice.xero_invoice_id],
                status="DRAFT",
                currency=invoice.currency_code or "NZD",
                total=Decimal("0"),
                raw_fields={},
            )
            self._apply_fields(note, invoice, data)
            self.db.add(note)
            self.db.flush()
            self._write_lines(note, invoice, lines)
            self._check_limits(invoice, lines, money(Decimal(str(note.total))))
            self._emit(note, "crm_credit_note.created", actor_id, line_item_count=len(lines))
            self.db.commit()
            return note

    CHANGED = "Someone changed this credit note while you had it open. Nothing was saved."

    def update_draft(self, org_id: UUID, note_id: UUID, data: dict, actor_id: UUID | None) -> XeroCreditNote:
        """Edit a draft. ``seen`` is ``{updated_at, gst_registered}`` as the page showed them, as on an invoice's
        edit: if either has changed since, nothing is saved."""
        note = self._note(org_id, note_id, lock=True)
        if note.status != "DRAFT":
            raise InvoiceChangedError("Only a draft credit note can be edited. Void it and issue a new one.")
        invoice = self._invoice(org_id, note.invoice_id)
        self._creditable(invoice)
        registered = self._charged_gst(invoice)  # read once: checked and priced with the same answer
        if "seen" in data:
            require_as_shown(
                data["seen"],
                {"updated_at": note.updated_at, "gst_registered": registered},
                self.CHANGED,
                InvoiceChangedError,
            )
        self._sync_customer(note, invoice)
        self._apply_fields(note, invoice, data)
        if "line_items" in data:
            lines = self._parse_lines(invoice, data.get("line_items"), registered)
            self._write_lines(note, invoice, lines)
        else:
            # Another credit note may have been approved, or the invoice edited, since these were saved.
            lines = self.lines(org_id, note.id)
            products = self._invoice_products(invoice)
            if any(row.product_mapping_id is not None and row.product_mapping_id not in products for row in lines):
                raise InvoiceError("A credited product isn't on the invoice any more. Change what this credits first.")
        self._check_limits(invoice, lines, money(Decimal(str(note.total))))
        note.updated_at = utc_now()
        self._emit(
            note,
            "crm_credit_note.updated",
            actor_id,
            fields=sorted(k for k in data if isinstance(k, str) and k != "seen"),
        )
        self.db.commit()
        return note

    def delete_draft(self, org_id: UUID, note_id: UUID, actor_id: UUID | None) -> None:
        note = self._note(org_id, note_id, lock=True)
        if note.status != "DRAFT":
            raise InvoiceConflictError("Only a draft credit note can be deleted. Void an approved one instead.")
        self._emit(note, "crm_credit_note.deleted", actor_id)
        self.db.query(XeroCreditNoteLine).filter(
            XeroCreditNoteLine.org_id == org_id, XeroCreditNoteLine.credit_note_id == note.id
        ).delete(synchronize_session=False)
        self.db.delete(note)
        self.db.commit()

    def approve(self, org_id: UUID, note_id: UUID, actor_id: UUID | None, *, shown: Any = None) -> XeroCreditNote:
        """Number the draft from the credit-note sequence and make it count, in one transaction. The
        invoice row is locked first (as an invoice edit or void locks it), so two approvals can't both
        fit under the invoice's limit, and an invoice edit can't slip between. ``shown`` is what the
        person was looking at when they said yes (``shown.py``); if any of it has changed, nothing happens."""
        with start_span("crm.bize_credit_note.approve", attributes={"org_id": str(org_id)}):
            # Look first without locking, so another org's id answers 404 without waiting.
            unlocked = self._note(org_id, note_id)
            invoice = self._invoice(org_id, unlocked.invoice_id, lock=True)
            note = self._note(org_id, note_id, lock=True)
            if note.status != "DRAFT":
                raise InvoiceConflictError("This credit note is already approved")
            self._creditable(invoice)
            settings = self._settings(org_id, lock=True)
            if (
                settings is None
                or not (settings.legal_name or "").strip()
                or settings.gst_registered is None
                or (settings.gst_registered and not (settings.gst_number or "").strip())
            ):
                raise InvoiceConflictError("Set up invoice details first")
            # Totals are frozen against the registration the invoice was issued under (F3: no GST unless
            # registered then), applying each line's own GST choice. That is also what was shown.
            registered = self._charged_gst(invoice)
            rows = self.lines(org_id, note.id)
            chosen = (note.raw_fields or {}).get(GST_CHOICES) or {}
            lines = []
            for row in rows:
                wanted = chosen.get(row.line_key, (row.tax_type or NO_GST) != NO_GST)
                lines.append(
                    _CreditLine(
                        row.description or "",
                        Decimal(str(row.quantity)),
                        Decimal(str(row.unit_amount)),
                        GST if wanted and registered else NO_GST,
                        row.product_mapping_id,
                    )
                )
            amounts = self._amounts(invoice, lines)
            require_as_shown(
                shown,
                {
                    "updated_at": note.updated_at,
                    "invoice_status": invoice.status,
                    "amount_due": money(Decimal(str(invoice.amount_due or 0))),
                    "gst_registered": registered,
                    "amount": sum((a + t for a, t in amounts), Decimal("0")),
                },
                "This credit note or its invoice changed while you were looking at it, so nothing was "
                "approved. Check it, then approve again.",
            )
            if not rows:
                raise InvoiceError("At least one line item is required")
            # The invoice may have been edited since the draft was saved (decision 3): checked here,
            # under the invoice lock and before a number is used, against the invoice as it is now.
            stale = self._stale(note, invoice, rows)
            if stale:
                raise InvoiceConflictError(
                    "The invoice has changed since this credit note was drafted: "
                    + "; ".join(stale)
                    + ". Edit the draft and save it again, then approve."
                )
            for row, line, (amount, tax) in zip(rows, lines, amounts, strict=True):
                row.tax_type, row.line_amount, row.tax_amount = line.tax_type, amount, tax
            # A credited case is a case as the invoice sold it: each line takes the pack size the
            # invoice line it credits recorded when the invoice was approved (!852 review), never the
            # mapping's as it is now, so a pack size edited between the sale and this credit can't
            # change how many units come back, or when the credit stops being pending.
            sold_sizes = self._sold_pack_sizes(
                invoice, {r.product_mapping_id for r in rows if r.product_mapping_id is not None}
            )
            for row in rows:
                row.units_per_line = sold_sizes[row.product_mapping_id] if row.product_mapping_id is not None else None
            self.db.flush()
            self._set_totals(note)
            self._check_limits(invoice, lines, money(Decimal(str(note.total))))
            note.number = format_invoice_number(settings.credit_note_prefix, settings.next_credit_note_number)
            settings.next_credit_note_number = settings.next_credit_note_number + 1
            self._set_status(note, "AUTHORISED")
            note.authorised_at = utc_now()
            note.authorised_by = actor_id
            self.db.flush()
            refresh_amount_due(self.db, invoice)
            self._emit(note, "crm_credit_note.approved", actor_id, invoice_number=invoice.invoice_number)
            SaleOverlapService(self.db).settle_credits(org_id)  # Xero may already have this credit
            self.db.commit()
            return note

    def void(self, org_id: UUID, note_id: UUID, actor_id: UUID | None) -> XeroCreditNote:
        from app.features.crm.models.sales_return import SalesReturn

        unlocked = self._note(org_id, note_id)
        invoice = self._invoice(org_id, unlocked.invoice_id, lock=True)
        note = self._note(org_id, note_id, lock=True)
        if note.status == "VOIDED":
            raise InvoiceConflictError("This credit note is already void")
        if note.status == "DRAFT":
            raise InvoiceConflictError("A draft isn't issued yet. Delete it instead.")
        if invoice.status == "PAID":
            # Decision 4: a paid invoice is settled and read-only; voiding its credit would reopen it.
            raise InvoiceConflictError("The invoice is marked paid, so its credit notes can't be voided")
        # Every return against this credit takes its line's lock first (sales_returns.record_return).
        # Taking them all here waits for a return in flight, and the count below (a new statement)
        # then sees it; a return that comes after waits for this void and then finds the credit void.
        self.db.query(XeroCreditNoteLine.id).filter(
            XeroCreditNoteLine.org_id == org_id, XeroCreditNoteLine.credit_note_id == note.id
        ).order_by(XeroCreditNoteLine.id).with_for_update().all()
        returned = (
            self.db.query(SalesReturn.id)
            .join(
                XeroCreditNoteLine,
                (XeroCreditNoteLine.org_id == SalesReturn.org_id)
                & (XeroCreditNoteLine.id == SalesReturn.credit_note_line_id),
            )
            .filter(SalesReturn.org_id == org_id, XeroCreditNoteLine.credit_note_id == note.id)
            .first()
        )
        if returned is not None:
            # The goods came back against this credit: voiding it would leave a return with no credit.
            raise InvoiceConflictError("Customer returns are recorded against this credit note, so it can't be voided")
        self._set_status(note, "VOIDED")
        note.voided_at = utc_now()
        self.db.flush()
        refresh_amount_due(self.db, invoice)
        self._emit(note, "crm_credit_note.voided", actor_id)
        SaleOverlapService(self.db).settle_credits(org_id)
        self.db.commit()
        return note


def serialise_credit_note(db: Session, note: XeroCreditNote) -> dict:
    rows = BizeCreditNoteService(db).lines(note.org_id, note.id)
    raw = note.raw_fields or {}
    chosen = raw.get(GST_CHOICES) or {}

    def num(value):
        return float(value) if value is not None else None

    return {
        "id": str(note.id),
        "source": note.source,
        "xero_credit_note_id": note.xero_credit_note_id,
        "number": note.number,
        "status": note.status,
        "date": note.date.isoformat() if isinstance(note.date, date) else None,
        "reference": note.reference,
        "invoice_id": str(note.invoice_id) if note.invoice_id else None,
        "contact_id": str(note.contact_id) if note.contact_id else None,
        "contact": note.contact,
        "currency": note.currency,
        "sub_total": num(raw.get("sub_total")),
        "total_tax": num(raw.get("total_tax")),
        "total": num(note.total),
        "authorised_at": note.authorised_at.isoformat() if note.authorised_at else None,
        "voided_at": note.voided_at.isoformat() if note.voided_at else None,
        # Always UTC: a page compares it as text, and a row just written and one read back can differ in zone.
        "updated_at": note.updated_at.astimezone(UTC).isoformat() if note.updated_at else None,
        "line_items": [
            {
                "id": str(r.id),
                "description": r.description,
                "quantity": num(r.quantity),
                "unit_amount": num(r.unit_amount),
                "line_amount": num(r.line_amount),
                "tax_type": r.tax_type,
                "tax_amount": num(r.tax_amount),
                # The choice made for the line, which outlives a change of GST registration.
                "gst": bool(chosen.get(r.line_key, (r.tax_type or NO_GST) != NO_GST)),
                "product_mapping_id": str(r.product_mapping_id) if r.product_mapping_id else None,
            }
            for r in rows
        ],
    }
