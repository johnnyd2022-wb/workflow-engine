"""Download biz-e's own invoices and credit notes for an accountant (SALES-NX-EXPORT).

Nothing here goes to Xero or anywhere else: a person chooses the dates, sees the totals and what may already
be in Xero, and downloads one CSV. One row per line, credit notes negative, so every money column adds up.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session, aliased

from app.features.crm.models.sale_overlap import DUPLICATE, PENDING, SaleOverlap
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

ISSUED = ("AUTHORISED", "PAID")
MAX_LINES = 20_000
TOO_MANY = "That is too many lines for one file. Choose a shorter period."
FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")
ZERO = Decimal("0")

COLUMNS = (
    "Type",
    "Number",
    "Date",
    "Due date",
    "Customer",
    "Reference",
    "Credits invoice",
    "Status",
    "Paid on",
    "Currency",
    "Item code",
    "Description",
    "Quantity",
    "Unit price excl GST",
    "GST type",
    "Amount excl GST",
    "GST",
    "Amount incl GST",
    "Already in Xero?",
    "Xero number",
)


class ExportError(ValueError):
    """The dates can't be exported; the message is for the person who asked."""


@dataclass
class SalesExport:
    start: date
    end: date
    rows: list[list[str]] = field(default_factory=list)
    invoices: int = 0
    credit_notes: int = 0
    drafts: int = 0
    voided: list[str] = field(default_factory=list)
    totals: dict[str, dict[str, Decimal]] = field(default_factory=dict)
    # Documents that a person said are also in Xero, and ones nobody has decided about.
    in_xero: list[str] = field(default_factory=list)
    maybe_in_xero: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "from": self.start.isoformat(),
            "to": self.end.isoformat(),
            "invoices": self.invoices,
            "credit_notes": self.credit_notes,
            "drafts": self.drafts,
            "voided": self.voided,
            # Strings: these are compared with an accountant's figures, to the cent.
            "totals": [
                {"currency": code, **{name: f"{value:.2f}" for name, value in sums.items()}}
                for code, sums in sorted(self.totals.items())
            ],
            "in_xero": self.in_xero,
            "maybe_in_xero": self.maybe_in_xero,
        }

    def csv(self) -> str:
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(COLUMNS)
        writer.writerows(self.rows)
        # The mark makes Excel read macrons correctly.
        return "\ufeff" + out.getvalue()


def _text(value) -> str:
    """Text a spreadsheet would run as a formula is prefixed so that it opens as text."""
    text = str(value or "")
    return f"'{text}" if text[:1] in FORMULA_LEADS or text.lstrip()[:1] in FORMULA_LEADS else text


def _day(value: date | None) -> str:
    return value.strftime("%d/%m/%Y") if value else ""


def _number(value: Decimal | None, places: int = 0) -> str:
    """An exact decimal without padding, with at least ``places`` decimals."""
    if value is None:
        return ""
    whole, _, rest = f"{value:f}".partition(".")
    rest = rest.rstrip("0").ljust(places, "0")
    return f"{whole}.{rest}" if rest else whole


def _in_number_order(numbers) -> list[str]:
    return sorted(numbers, key=lambda number: [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", number)])


class SalesExportService:
    def __init__(self, db: Session):
        self.db = db

    def build(self, org_id: UUID, start: date, end: date) -> SalesExport:
        if end < start:
            raise ExportError("The last day is before the first day.")
        export = SalesExport(start, end)
        totals = defaultdict(lambda: {"excl_gst": ZERO, "gst": ZERO, "incl_gst": ZERO})
        invoices = self._documents(org_id, XeroInvoice, XeroInvoice.invoice_number, export)
        notes = self._documents(org_id, XeroCreditNote, XeroCreditNote.number, export)
        lines = self._lines(org_id, XeroInvoiceLineItem, XeroInvoiceLineItem.invoice_id, XeroInvoice, export)
        credited = self._lines(
            org_id, XeroCreditNoteLine, XeroCreditNoteLine.credit_note_id, XeroCreditNote, export, current=True
        )
        if sum(map(len, lines.values())) + sum(map(len, credited.values())) > MAX_LINES:
            raise ExportError(TOO_MANY)
        pairs = self._pairs(org_id, export)
        credits_invoice = self._credited_invoice_numbers(org_id, notes)

        documents = [(d, name, "Invoice") for d, name in invoices] + [(d, name, "Credit note") for d, name in notes]
        number = {id(d): (d.invoice_number if kind == "Invoice" else d.number) or "" for d, _n, kind in documents}
        for doc, customer, kind in sorted(documents, key=lambda item: (item[0].date, item[2], number[id(item[0])])):
            is_invoice = kind == "Invoice"
            sign = 1 if is_invoice else -1
            currency = ((doc.currency_code if is_invoice else doc.currency) or "NZD").upper()
            state, xero_number = pairs.get(doc.id, (None, None))
            if state:
                (export.in_xero if state == DUPLICATE else export.maybe_in_xero).append(number[id(doc)])
            if is_invoice:
                export.invoices += 1
                status = "Paid" if doc.status == "PAID" else "Awaiting payment"
            else:
                export.credit_notes += 1
                status = "Approved"
            head = [
                kind,
                _text(number[id(doc)]),
                _day(doc.date),
                _day(doc.due_date) if is_invoice else "",
                _text(customer),
                _text(doc.reference),
                "" if is_invoice else _text(credits_invoice.get(doc.invoice_id)),
                status,
                _day(doc.fully_paid_on_date) if is_invoice else "",
                currency,
            ]
            tail = [{DUPLICATE: "Yes", PENDING: "Maybe: check"}.get(state, ""), _text(xero_number)]
            for line in (lines if is_invoice else credited).get(doc.id, []):
                amount = sign * (line.line_amount or ZERO)
                gst = sign * (line.tax_amount or ZERO)
                sums = totals[currency]
                sums["excl_gst"] += amount
                sums["gst"] += gst
                sums["incl_gst"] += amount + gst
                export.rows.append(
                    [
                        *head,
                        _text(line.item_code),
                        _text(line.description),
                        _number(None if line.quantity is None else sign * line.quantity),
                        _number(line.unit_amount, 2),
                        "No GST" if line.tax_type == "NONE" else "GST 15%",
                        _number(amount, 2),
                        _number(gst, 2),
                        _number(amount + gst, 2),
                        *tail,
                    ]
                )
        export.totals = dict(totals)
        export.voided = _in_number_order(export.voided)
        return export

    def _documents(self, org_id: UUID, model, number, export: SalesExport) -> list[tuple]:
        """Issued documents with their customer's name; drafts are counted and voided ones named on the way."""
        rows = (
            self.db.query(model, XeroContact.name)
            .outerjoin(XeroContact, (XeroContact.org_id == org_id) & (XeroContact.id == model.contact_id))
            .filter(model.org_id == org_id, model.source == "bize", model.date.between(export.start, export.end))
            .order_by(model.date, number)
            .limit(MAX_LINES + 1)
            .all()
        )
        if len(rows) > MAX_LINES:
            raise ExportError(TOO_MANY)
        issued = []
        for doc, name in rows:
            if doc.status in ISSUED:
                issued.append((doc, name))
            elif doc.status == "DRAFT":
                export.drafts += 1
            elif doc.status == "VOIDED":
                voided = doc.invoice_number if model is XeroInvoice else doc.number
                if voided:
                    export.voided.append(voided)
        return issued

    def _lines(self, org_id: UUID, line, parent_id, parent, export: SalesExport, *, current: bool = False) -> dict:
        rows = (
            self.db.query(line)
            .join(parent, (parent.org_id == org_id) & (parent.id == parent_id))
            .filter(
                line.org_id == org_id,
                parent.source == "bize",
                parent.status.in_(ISSUED),
                parent.date.between(export.start, export.end),
            )
        )
        if current:
            rows = rows.filter(line.is_current.is_(True))
        found = defaultdict(list)
        for row in rows.order_by(line.created_at, line.id).limit(MAX_LINES + 1):
            found[getattr(row, parent_id.key)].append(row)
        return found

    def _pairs(self, org_id: UUID, export: SalesExport) -> dict[UUID, tuple[str, str | None]]:
        """Each biz-e document that is, or may be, the same sale as one in Xero, and that one's number."""
        invoices = self._paired(
            org_id, export, XeroInvoice, "invoice_number", SaleOverlap.bize_invoice_id, SaleOverlap.xero_invoice_id
        )
        notes = self._paired(
            org_id, export, XeroCreditNote, "number", SaleOverlap.bize_credit_note_id, SaleOverlap.xero_credit_note_id
        )
        return invoices | notes

    def _paired(self, org_id: UUID, export: SalesExport, model, number: str, mine, theirs) -> dict:
        bize, xero = aliased(model), aliased(model)
        rows = (
            self.db.query(mine, SaleOverlap.status, getattr(xero, number))
            .join(bize, (bize.org_id == org_id) & (bize.id == mine))
            .join(xero, (xero.org_id == org_id) & (xero.id == theirs))
            .filter(
                SaleOverlap.org_id == org_id,
                SaleOverlap.status.in_((PENDING, DUPLICATE)),
                bize.date.between(export.start, export.end),
            )
        )
        return {document_id: (status, xero_number) for document_id, status, xero_number in rows}

    def _credited_invoice_numbers(self, org_id: UUID, notes: list[tuple]) -> dict[UUID, str]:
        ids = {note.invoice_id for note, _name in notes if note.invoice_id}
        if not ids:
            return {}
        return dict(
            self.db.query(XeroInvoice.id, XeroInvoice.invoice_number)
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.id.in_(ids))
            .all()
        )
