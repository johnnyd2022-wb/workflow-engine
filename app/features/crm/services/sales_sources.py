"""Sales lines from accounting software, in one shape whatever the source.

Reports that need "what was sold" (Sales -> Excise) read ``sale_lines()`` and never touch
a provider's tables. Sources today: Xero (synced invoices) and Biz-E (invoices issued in Biz-E,
spec sales_without_xero). Both live in ``xero_invoices``, told apart by ``source``. To add another (MYOB, Hnry, ...),
write a class with ``name``, ``connected()`` and ``lines()`` that returns ``SaleLine``s
already mapped to Biz-E products in stock units, then add it to ``SALES_SOURCES``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Protocol
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem


@dataclass
class SaleLine:
    source: str
    sold_on: date
    reference: str  # invoice number, for drill-down
    product_name: str  # the Biz-E final product
    units: Decimal  # in the product's stock units: a "Case of 6" line of 2 is 12
    # Batches this line was matched to, with the units each gave. Units not covered
    # (sale before go-live, not yet matched) are units - sum(batches).
    batches: list[tuple[InventoryItem, Decimal]] = field(default_factory=list)
    # Ex GST in the invoice's currency; None when it can't be told (live-cogs 8.1f-2 margins).
    revenue: Decimal | None = None
    currency: str | None = None
    # The workflow output the product mapping sells (wb NAMEID-FIFO): the product's identity.
    # None when the mapping names no output yet; product_name is display text only.
    source_output_id: UUID | None = None
    # The mapping that matched the line: totals key on it when it names no output (NAMEID-MARGINS).
    product_mapping_id: UUID | None = None


@dataclass
class UnmappedLine:
    source: str
    sold_on: date
    reference: str
    description: str
    quantity: Decimal | None
    # Ex GST in the invoice's currency, by the same rule as SaleLine.revenue; None when it can't be told.
    revenue: Decimal | None = None
    currency: str | None = None


class SalesSource(Protocol):
    name: str
    label: str

    def connected(self, session: Session, org_id: UUID) -> bool: ...

    def lines(
        self, session: Session, org_id: UUID, start: date, end: date
    ) -> tuple[list[SaleLine], list[UnmappedLine]]: ...

    def first_sale(self, session: Session, org_id: UUID) -> date | None: ...


def _decimal(value) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() else None


def sold_size(on_line, on_sale_lines) -> int | None:
    """Stock units in one unit of a past sale's line (a case of 6 is 6), as recorded when it was sold.

    A Biz-E line keeps its own (``on_line``); any line matched to batches keeps the size it was matched at
    (``on_sale_lines``). None when neither says, or its sale lines disagree: only then does the mapping's size
    now decide, so editing a pack size never changes what a past sale is reported as."""
    if on_line is not None:
        return int(on_line)
    sizes = {size for size in on_sale_lines if size is not None}
    return int(next(iter(sizes))) if len(sizes) == 1 else None


def stock_units(row: dict, mapping) -> Decimal:
    """Stock units in a row of grouped sales (``top_products``, ``customer_product_breakdown``)."""
    size_now = int(getattr(mapping, "units_per_line", None) or 1)
    by_size = row["qty_by_size"] if "qty_by_size" in row else {None: row["total_qty"]}
    return sum((Decimal(str(quantity)) * (size or size_now) for size, quantity in by_size.items()), Decimal("0"))


class XeroSalesSource:
    """Authorised and paid Xero sales invoices (ACCREC), mapped through Sales -> Batch matching."""

    name = "xero"
    label = "Xero"
    # The ``xero_invoices.source`` this source reads.
    invoice_source = "xero"

    def connected(self, session: Session, org_id: UUID) -> bool:
        from app.features.crm.models.xero_invoice import XeroInvoice
        from app.features.crm.models.xero_tenant import XeroTenant

        return (
            session.query(XeroTenant.id).filter(XeroTenant.org_id == org_id).first() is not None
            or session.query(XeroInvoice.id)
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.source == self.invoice_source)
            .first()
            is not None
        )

    def _sales(self, session: Session, org_id: UUID):
        from app.features.crm.models.xero_invoice import XeroInvoice
        from app.features.crm.services.sales_traceability_service import _SALE_INVOICE_TYPE, _SALE_STATUSES

        return session.query(XeroInvoice).filter(
            XeroInvoice.org_id == org_id,
            XeroInvoice.source == self.invoice_source,
            XeroInvoice.invoice_type == _SALE_INVOICE_TYPE,
            XeroInvoice.status.in_(sorted(_SALE_STATUSES)),
            XeroInvoice.overlap.is_(None),
            XeroInvoice.date.isnot(None),
        )

    def first_sale(self, session: Session, org_id: UUID) -> date | None:
        from app.features.crm.models.xero_invoice import XeroInvoice

        first = self._sales(session, org_id).order_by(XeroInvoice.date.asc()).first()
        return first.date if first else None

    def lines(
        self, session: Session, org_id: UUID, start: date, end: date
    ) -> tuple[list[SaleLine], list[UnmappedLine]]:
        from app.features.crm.models.product_mapping import ProductMapping
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
        from app.features.crm.models.xero_invoice import XeroInvoice
        from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
        from app.features.crm.repositories.sales_traceability_repo import SalesTraceabilityConfigRepository
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        invoices = (
            self._sales(session, org_id)
            .filter(XeroInvoice.date >= start, XeroInvoice.date < end)
            .order_by(XeroInvoice.date.asc(), XeroInvoice.created_at.asc())
            .all()
        )
        if not invoices:
            return [], []
        config = SalesTraceabilityConfigRepository(session).get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            session.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        by_invoice: dict[UUID, list] = {}
        for line in (
            session.query(XeroInvoiceLineItem)
            .filter(
                XeroInvoiceLineItem.org_id == org_id,
                XeroInvoiceLineItem.invoice_id.in_([i.id for i in invoices]),
            )
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .all()
        ):
            by_invoice.setdefault(line.invoice_id, []).append(line)

        allocations: dict[tuple[str, str], list[SalesFifoAllocation]] = {}
        for a in (
            session.query(SalesFifoAllocation)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_([i.xero_invoice_id for i in invoices]),
            )
            .all()
        ):
            allocations.setdefault((a.xero_invoice_id, a.xero_line_key), []).append(a)
        item_ids = {a.inventory_item_id for rows in allocations.values() for a in rows}
        items = (
            {
                i.id: i
                for i in session.query(InventoryItem)
                .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(item_ids))
                .all()
            }
            if item_ids
            else {}
        )

        out: list[SaleLine] = []
        unmapped: list[UnmappedLine] = []
        for invoice in invoices:
            reference = invoice.invoice_number or "Unnumbered invoice"
            inclusive = _tax_inclusive(invoice, by_invoice.get(invoice.id, []))
            for index, line in enumerate(by_invoice.get(invoice.id, [])):
                quantity = _decimal(line.quantity)
                if quantity is None or quantity <= 0:
                    continue
                match = SalesTraceabilityService._find_mapping(line, mappings, strict)
                if match is None:
                    unmapped.append(
                        UnmappedLine(
                            self.name,
                            invoice.date,
                            reference,
                            (line.description or line.item_code or "").strip()[:200],
                            quantity,
                            revenue=_ex_gst(line, inclusive),
                            currency=invoice.currency_code,
                        )
                    )
                    continue
                # Same key reconcile uses, so batches line up with the line they came from.
                line_key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                sold = allocations.get((invoice.xero_invoice_id, line_key), [])
                batches = [
                    (items[a.inventory_item_id], Decimal(str(a.quantity))) for a in sold if a.inventory_item_id in items
                ]
                size = sold_size(line.units_per_line, {a.units_per_line for a in sold})
                out.append(
                    SaleLine(
                        source=self.name,
                        sold_on=invoice.date,
                        reference=reference,
                        product_name=match.biz_e_product_name,
                        source_output_id=match.biz_e_source_output_id,
                        product_mapping_id=match.id,
                        units=quantity * (size or int(match.units_per_line or 1)),
                        batches=batches,
                        revenue=_ex_gst(line, inclusive),
                        currency=invoice.currency_code,
                    )
                )
        return out, unmapped


class BizeSalesSource(XeroSalesSource):
    """Authorised and paid invoices issued in Biz-E (spec sales_without_xero). Same rows and matching
    as Xero's, its own label, so the excise page never calls a Biz-E sale "Xero"."""

    name = "bize"
    label = "Biz-E"
    invoice_source = "bize"

    def connected(self, session: Session, org_id: UUID) -> bool:
        from app.features.crm.models.xero_invoice import XeroInvoice

        return (
            session.query(XeroInvoice.id)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.source == self.invoice_source,
                XeroInvoice.authorised_at.isnot(None),
            )
            .first()
            is not None
        )


def _tax_inclusive(invoice, lines) -> bool | None:
    """Xero doesn't keep an invoice's line-amount type here; its totals tell: line amounts that add
    up to the total are tax-inclusive, to the sub-total exclusive. None when neither fits."""
    amounts = [_decimal(li.line_amount) for li in lines]
    if not amounts or any(a is None for a in amounts):
        return None
    total_lines = sum(amounts, Decimal("0"))
    cent = Decimal("0.01")
    sub_total, total = _decimal(invoice.sub_total), _decimal(invoice.total)
    off_sub = abs(total_lines - sub_total) if sub_total is not None else None
    off_total = abs(total_lines - total) if total is not None else None
    fits_sub = off_sub is not None and off_sub <= cent
    fits_total = off_total is not None and off_total <= cent
    if fits_sub and fits_total:  # a one-cent tax: the closer total decides, exact wins
        if off_total == off_sub:
            return None
        return off_total < off_sub
    if fits_sub:
        return False
    if fits_total:
        return True
    return None


def _ex_gst(line, inclusive: bool | None) -> Decimal | None:
    amount = _decimal(line.line_amount)
    if amount is None:
        return None
    if inclusive:
        tax = _decimal(line.tax_amount)
        return None if tax is None else amount - tax
    return amount


def base_currency(session: Session, org_id: UUID) -> str:
    """The currency revenue is reported in: the org's costing base currency, NZD by default."""
    from app.features.costing.models import CostingSettings

    settings = session.query(CostingSettings).filter(CostingSettings.org_id == org_id).one_or_none()
    return (settings.base_currency if settings and settings.base_currency else "NZD").upper()


def document_revenue(sub_total, total, total_tax) -> Decimal | None:
    """Ex-GST revenue of a whole invoice or credit note, in its own currency.

    Xero's sub-total is ex tax whichever way the lines were entered, and it equals the sum of
    ``_ex_gst`` over the lines under either ``_tax_inclusive`` reading (inclusive: Σ(amount − tax) =
    total − tax; exclusive: Σ amount = sub-total). Without a sub-total, total less its tax; with
    neither, None (never the GST-inclusive total passed off as revenue)."""
    sub = _decimal(sub_total)
    if sub is not None:
        return sub
    gross, tax = _decimal(total), _decimal(total_tax)
    return None if gross is None or tax is None else gross - tax


def money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):f}"


@dataclass
class RevenueTotal:
    """Invoice revenue for a period (live-cogs X1): ex GST, base currency, credit notes taken off.

    Includes every line of an invoice (freight, other charges), unlike margins, which count only
    lines mapped to a product. A foreign-currency document is never added unconverted: it is counted
    in ``not_converted``. One whose ex-GST amount can't be told is counted in ``ex_gst_unknown``."""

    currency: str
    revenue: Decimal = Decimal("0")
    invoiced_inc_gst: Decimal = Decimal("0")  # the old figure: Xero totals, every currency
    invoice_count: int = 0
    not_converted: int = 0
    ex_gst_unknown: int = 0

    def add(self, *, sub_total, total, total_tax, currency, credit: bool = False) -> None:
        sign = -1 if credit else 1
        if not credit:
            self.invoice_count += 1
        gross = _decimal(total)
        if gross is not None:
            self.invoiced_inc_gst += sign * gross
        if currency and currency.upper() != self.currency:
            self.not_converted += 1
            return
        value = document_revenue(sub_total, total, total_tax)
        if value is None:
            self.ex_gst_unknown += 1
            return
        self.revenue += sign * value

    def as_json(self) -> dict:
        return {
            "total": money(self.revenue),
            "invoiced_inc_gst": money(self.invoiced_inc_gst),
            "invoice_count": self.invoice_count,
            "currency": self.currency,
            "not_converted": self.not_converted,
            "ex_gst_unknown": self.ex_gst_unknown,
        }


def invoice_line_amounts(line, inclusive: bool | None) -> tuple[Decimal | None, Decimal | None]:
    """``(ex GST, GST-inclusive)`` of one invoice line, in the invoice's currency.

    Ex GST is ``_ex_gst`` (the rule margins use). The GST-inclusive figure is the line as entered when
    the lines were tax-inclusive, the line plus its tax otherwise, so a whole invoice's lines add up to
    Xero's ``total``."""
    amount = _decimal(line.line_amount)
    if amount is None:
        return None, None
    return _ex_gst(line, inclusive), amount if inclusive else amount + (_decimal(line.tax_amount) or Decimal("0"))


def credit_line_amounts(
    *, line_key: str, line_amount, note_total, raw_fields: dict | None, current_lines: dict
) -> tuple[Decimal | None, Decimal | None]:
    """``(ex GST, GST-inclusive)`` of one credit-note line, in the note's currency.

    Credit-note lines keep no tax column: their tax is in the note's ``raw_fields`` snapshot
    (``line_tax_amounts``), keyed like the line. ``current_lines`` maps each current line's key to its
    amount, used when the snapshot has no ``line_amounts``. Whether the lines were tax-inclusive is read
    from the note's totals as for an invoice. A tax-inclusive line whose tax isn't known is unknown ex GST
    (None), never the GST-inclusive amount; with one line, the note's tax is that line's."""
    raw = raw_fields or {}
    amount = _decimal(line_amount)
    if amount is None:
        return None, None
    amounts = raw.get("line_amounts") or current_lines
    inclusive = _tax_inclusive(
        SimpleNamespace(sub_total=raw.get("sub_total"), total=note_total),
        [SimpleNamespace(line_amount=a) for a in amounts.values()],
    )
    tax = (raw.get("line_tax_amounts") or {}).get(line_key)
    if tax is None and len(amounts) == 1:
        tax = raw.get("total_tax")
    tax = _decimal(tax)
    if inclusive:
        return (None if tax is None else amount - tax), amount
    return amount, amount + (tax or Decimal("0"))


@dataclass
class LineRevenue:
    """Revenue of a group of invoice and credit-note lines (a product, a customer's product) by the
    rule ``RevenueTotal`` applies to whole documents: ex GST, base currency, credit lines taken off.

    A foreign-currency line is never added to ``revenue``; its document is counted once in
    ``not_converted``. A line whose ex-GST amount can't be told is not added either; its document is
    counted in ``ex_gst_unknown``. Units sold (``quantity``) count in any currency, invoices only: a
    credit note may be a price adjustment, not a return. ``invoiced_inc_gst`` is the old figure."""

    currency: str
    revenue: Decimal = Decimal("0")
    invoiced_inc_gst: Decimal = Decimal("0")
    quantity: Decimal = Decimal("0")
    # The same units by the pack size recorded with the sale (``sold_size``); None where there is none.
    quantity_by_size: dict = field(default_factory=lambda: defaultdict(Decimal))
    invoice_ids: set = field(default_factory=set)
    foreign_documents: set = field(default_factory=set)
    unknown_documents: set = field(default_factory=set)

    def add(self, *, document_id, ex_gst, inc_gst, currency, quantity=None, size=None, credit: bool = False) -> None:
        sign = -1 if credit else 1
        if not credit:
            self.invoice_ids |= {document_id}  # set unions, not .add: nothing here reads data
            units = _decimal(quantity) or Decimal("0")
            self.quantity += units
            self.quantity_by_size[size] += units
        if inc_gst is not None:
            self.invoiced_inc_gst += sign * inc_gst
        if currency and currency.upper() != self.currency:
            self.foreign_documents |= {document_id}
            return
        if ex_gst is None:
            self.unknown_documents |= {document_id}
            return
        self.revenue += sign * ex_gst


def money_float(value: Decimal) -> float:
    """A 2-dp revenue figure as a float, for the ranking APIs that have always returned numbers."""
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


SALES_SOURCES: dict[str, SalesSource] = {"xero": XeroSalesSource(), "bize": BizeSalesSource()}


def connected_sources(session: Session, org_id: UUID) -> list[SalesSource]:
    return [s for s in SALES_SOURCES.values() if s.connected(session, org_id)]


def sale_lines(session: Session, org_id: UUID, start: date, end: date) -> tuple[list[SaleLine], list[UnmappedLine]]:
    """Every connected source's sales dated in [start, end)."""
    lines: list[SaleLine] = []
    unmapped: list[UnmappedLine] = []
    for source in connected_sources(session, org_id):
        got, missing = source.lines(session, org_id, start, end)
        lines.extend(got)
        unmapped.extend(missing)
    return lines, unmapped


def first_sale(session: Session, org_id: UUID) -> date | None:
    dates = [d for s in connected_sources(session, org_id) if (d := s.first_sale(session, org_id))]
    return min(dates) if dates else None
