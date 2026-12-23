"""What a printed Biz-E invoice says (spec sales_without_xero, Print and PDF, SALES-NX-PRINT).

One plain description of the document, read by both the print page (HTML) and the PDF, so the two
can never disagree. Its field set follows a real Xero invoice (founder decision 2): the title; the
issuing business's logo, name, address and GST number top right; the customer's billing details top
left; the amount due, issue date, due date, invoice number and reference; lines with description,
quantity, unit price, GST and amount; Subtotal, GST, Total; then how to pay.

Title (founder question F1, assumption): "Tax invoice" for a GST-registered org, "Invoice" otherwise.
Every NZ "taxable supply information" field for a supply over $1,000 is always printed (buyer's name
and contact details, quantity, GST amount), so no threshold logic is needed.

A Biz-E credit note is the same document with its own words (SALES-NX-CREDIT-PRINT): it names the
invoice it credits, ends in the amount credited, and says nothing about paying.

Only Biz-E's own invoices and credit notes are printed here; one synced from Xero is Xero's document.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.organisation import Organisation
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services.bize_invoices import GST, SOURCE, InvoiceNotFoundError, issued_gst_registration
from app.observability import get_logger

logger = get_logger(__name__)

TAX_INVOICE = "Tax invoice"
PLAIN_INVOICE = "Invoice"
CREDIT_NOTE = "Credit note"
CENT = Decimal("0.01")
# Currencies written with a dollar sign, as Xero writes them; any other shows its code.
DOLLAR_CURRENCIES = frozenset({"NZD", "AUD", "USD", "CAD", "SGD", "HKD", "FJD"})


@dataclass(frozen=True)
class DocumentLine:
    description: str
    item_code: str | None
    quantity: str
    unit_price: str
    gst: str  # "15%" or "No GST"
    amount: str


@dataclass(frozen=True)
class InvoiceDocument:
    title: str
    status: str  # DRAFT | AUTHORISED | PAID | VOIDED
    number: str | None  # None on a draft: it is numbered when approved
    issue_date: str
    due_date: str | None
    reference: str | None
    currency: str
    # Issuer (top right)
    business_name: str
    legal_name: str | None  # shown under the trading name when they differ
    business_address: list[str]
    business_email: str | None
    business_phone: str | None
    gst_number: str | None
    has_logo: bool
    # Customer (top left)
    customer_name: str
    customer_address: list[str]
    customer_email: str | None
    customer_phone: str | None
    lines: list[DocumentLine]
    show_gst: bool
    subtotal: str
    gst_total: str
    total: str
    amount_paid: str | None
    amount_due: str
    payment_instructions: list[str] = field(default_factory=list)
    footer_note: list[str] = field(default_factory=list)
    # A credit note only: the invoice it credits.
    is_credit: bool = False
    credited_invoice: str | None = None
    credited_invoice_date: str | None = None

    @property
    def customer_heading(self) -> str:
        return "Credit to" if self.is_credit else "Bill to"

    @property
    def number_label(self) -> str:
        return "Credit note no." if self.is_credit else "Invoice number"

    @property
    def facts(self) -> list[tuple[str, str]]:
        """The row under the parties: what a customer files the document by."""
        due = money_with_symbol(self.amount_due, self.currency)
        if self.is_credit:
            facts = [("Credit", due), ("Issue date", self.issue_date), (self.number_label, self.number or "Draft")]
            if self.credited_invoice:
                facts.append(("For invoice", self.credited_invoice))
            if self.credited_invoice_date:
                facts.append(("Invoice date", self.credited_invoice_date))
        else:
            facts = [
                ("Amount due", due),
                ("Issue date", self.issue_date),
                ("Due date", self.due_date or "—"),
                (self.number_label, self.number or "Draft"),
            ]
        if self.reference:
            facts.append(("Reference", self.reference))
        return facts

    @property
    def closing_label(self) -> str:
        return "Total credit" if self.is_credit else "Amount due"

    @property
    def is_draft(self) -> bool:
        return self.status == "DRAFT"

    @property
    def stamp(self) -> str | None:
        """The word across a document that is not a live bill."""
        return {"DRAFT": "Draft", "VOIDED": "Void", "PAID": "Paid"}.get(self.status)

    @property
    def filename(self) -> str:
        seed = self.number or ("draft-credit-note" if self.is_credit else "draft-invoice")
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in seed)
        return f"{safe}.pdf"


def _money(value) -> str:
    amount = Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)
    return f"{amount:,.2f}"


UNIT_PLACES = Decimal("0.0001")  # the API stores unit prices to 4 places


def _unit_price(value) -> str:
    """A unit price as it was saved: at least 2 places, up to the 4 the invoice API accepts, so
    1,000 x 0.0125 prints as 0.0125 and reconciles to its 12.50 line amount."""
    amount = Decimal(str(value or 0)).quantize(UNIT_PLACES, rounding=ROUND_HALF_UP)
    places = max(2, -amount.normalize().as_tuple().exponent) if amount else 2
    return f"{amount:,.{places}f}"


def money_with_symbol(value: str, currency: str) -> str:
    return f"${value}" if currency in DOLLAR_CURRENCIES else f"{currency} {value}"


def _quantity(value) -> str:
    return f"{Decimal(str(value or 0)).normalize():f}"


def format_date(value: date | None) -> str | None:
    return f"{value.day} {value:%b %Y}" if value else None


def _text_lines(raw: str | None) -> list[str]:
    return [line.strip() for line in (raw or "").splitlines() if line.strip()]


def customer_address_lines(contact: XeroContact | None) -> list[str]:
    """The billing address as Xero prints it: the postal address first, else the street address."""
    addresses = [a for a in (contact.addresses if contact else None) or [] if isinstance(a, dict)]
    addresses.sort(key=lambda a: {"POBOX": 0, "STREET": 1}.get(str(a.get("type") or "").upper(), 2))
    for address in addresses:

        def part(key: str) -> str:
            return str(address.get(key) or "").strip()

        lines = [part(key) for key in ("line1", "line2", "line3", "line4", "region") if part(key)]
        town = " ".join(p for p in (part("city"), part("postal_code")) if p)
        if town:
            lines.append(town)
        if part("country"):
            lines.append(part("country"))
        if lines:
            return lines
    return []


def _contact(db: Session, org_id: UUID, contact_id: UUID | None) -> XeroContact | None:
    if contact_id is None:
        return None
    return db.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.id == contact_id).one_or_none()


def _issuer(db: Session, org_id: UUID, settings: SalesInvoiceSettings | None) -> dict:
    """The business, as the document's top right prints it."""
    org_name = None
    if settings is None or not ((settings.trading_name or "").strip() or (settings.legal_name or "").strip()):
        org = db.query(Organisation).filter(Organisation.id == org_id).one_or_none()
        org_name = org.name if org else None
    legal = (settings.legal_name or "").strip() if settings else ""
    trading = (settings.trading_name or "").strip() if settings else ""
    business_name = trading or legal or org_name or ""
    return {
        "business_name": business_name,
        "legal_name": legal if legal and legal != business_name else None,
        "business_address": _text_lines(settings.address if settings else None),
        "business_email": (settings.email if settings else None) or None,
        "business_phone": (settings.phone if settings else None) or None,
        "has_logo": bool(settings and settings.logo),
    }


def _customer(contact: XeroContact | None) -> dict:
    return {
        "customer_name": (contact.name if contact else None) or "",
        "customer_address": customer_address_lines(contact),
        "customer_email": (contact.email_address if contact else None) or None,
        "customer_phone": (contact.phone_number if contact else None) or None,
    }


def _document_lines(lines) -> list[DocumentLine]:
    return [
        DocumentLine(
            description=line.description or "",
            item_code=getattr(line, "item_code", None) or None,
            quantity=_quantity(line.quantity),
            unit_price=_unit_price(line.unit_amount),
            gst="15%" if line.tax_type == GST else "No GST",
            amount=_money(line.line_amount),
        )
        for line in lines
    ]


def _invoice_lines(db: Session, invoice: XeroInvoice) -> list[XeroInvoiceLineItem]:
    return (
        db.query(XeroInvoiceLineItem)
        .filter(XeroInvoiceLineItem.org_id == invoice.org_id, XeroInvoiceLineItem.invoice_id == invoice.id)
        .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
        .all()
    )


def build_credit_note_document(db: Session, org_id: UUID, note_id: UUID) -> InvoiceDocument:
    """The printable credit note, for this org only. Raises ``InvoiceNotFoundError`` for any credit
    note that is not one of this org's Biz-E ones."""
    note = (
        db.query(XeroCreditNote)
        .filter(XeroCreditNote.org_id == org_id, XeroCreditNote.id == note_id, XeroCreditNote.source == SOURCE)
        .one_or_none()
    )
    if note is None:
        logger.warning("access_denied", org_id=str(org_id), ref_kind="credit_note_id", ref_id=str(note_id))
        raise InvoiceNotFoundError("Credit note not found")
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == org_id).one_or_none()
    invoice = (
        db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.id == note.invoice_id).one_or_none()
    )
    lines = (
        db.query(XeroCreditNoteLine)
        .filter(
            XeroCreditNoteLine.org_id == org_id,
            XeroCreditNoteLine.credit_note_id == note.id,
            XeroCreditNoteLine.is_current.is_(True),
        )
        .order_by(XeroCreditNoteLine.created_at.asc(), XeroCreditNoteLine.id.asc())
        .all()
    )
    status = (note.status or "DRAFT").upper()
    # A credit gives back what its invoice charged, so it prints the registration the invoice was issued under.
    registered, gst_number = (
        issued_gst_registration(invoice, _invoice_lines(db, invoice), settings)
        if invoice is not None
        else (False, None)
    )
    totals = note.raw_fields or {}
    return InvoiceDocument(
        title=CREDIT_NOTE,
        status=status,
        number=note.number if status != "DRAFT" else None,
        issue_date=format_date(note.date) or "",
        due_date=None,
        reference=(note.reference or "").strip() or None,
        currency=(note.currency or "NZD").upper(),
        gst_number=gst_number,
        lines=_document_lines(lines),
        show_gst=registered,
        subtotal=_money(totals.get("sub_total")),
        gst_total=_money(totals.get("total_tax")),
        total=_money(note.total),
        amount_paid=None,
        amount_due=_money(note.total),
        is_credit=True,
        credited_invoice=invoice.invoice_number if invoice is not None else None,
        credited_invoice_date=format_date(invoice.date) if invoice is not None else None,
        **_issuer(db, org_id, settings),
        **_customer(_contact(db, org_id, note.contact_id)),
    )


def build_invoice_document(db: Session, org_id: UUID, invoice_id: UUID) -> InvoiceDocument:
    """The printable invoice, for this org only. Raises ``InvoiceNotFoundError`` for any invoice that
    is not one of this org's Biz-E invoices (another org's is "not found", never "forbidden")."""
    invoice = (
        db.query(XeroInvoice)
        .filter(XeroInvoice.org_id == org_id, XeroInvoice.id == invoice_id, XeroInvoice.source == SOURCE)
        .one_or_none()
    )
    if invoice is None:
        logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_id", ref_id=str(invoice_id))
        raise InvoiceNotFoundError("Invoice not found")

    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == org_id).one_or_none()
    lines = _invoice_lines(db, invoice)

    status = (invoice.status or "DRAFT").upper()
    # An issued invoice prints the GST registration and number it was approved under, never the
    # settings as they are now (review-nx !847 #1); editing it reads the same snapshot, so the lines
    # and the print can't disagree. A draft reads the settings.
    if status != "DRAFT":
        registered, gst_number = issued_gst_registration(invoice, lines, settings)
    else:
        registered = bool(settings and settings.gst_registered)
        gst_number = (settings.gst_number or None) if registered else None
    currency = (invoice.currency_code or "NZD").upper()
    total = invoice.total or 0
    paid = Decimal(str(invoice.amount_paid or 0))
    due = invoice.amount_due if status != "DRAFT" and invoice.amount_due is not None else total

    return InvoiceDocument(
        title=TAX_INVOICE if registered else PLAIN_INVOICE,
        status=status,
        number=invoice.invoice_number if status != "DRAFT" else None,
        issue_date=format_date(invoice.date) or "",
        due_date=format_date(invoice.due_date),
        reference=(invoice.reference or "").strip() or None,
        currency=currency,
        gst_number=gst_number,
        lines=_document_lines(lines),
        show_gst=registered,
        subtotal=_money(invoice.sub_total),
        gst_total=_money(invoice.total_tax),
        total=_money(total),
        amount_paid=_money(paid) if paid else None,
        amount_due=_money(due),
        payment_instructions=_text_lines(settings.payment_instructions if settings else None),
        footer_note=_text_lines(settings.footer_note if settings else None),
        **_issuer(db, org_id, settings),
        **_customer(_contact(db, org_id, invoice.contact_id)),
    )
