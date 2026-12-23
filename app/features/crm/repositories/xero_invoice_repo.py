"""Repository for XeroInvoice and XeroInvoiceLineItem records."""

import uuid
from collections import defaultdict
from datetime import date
from uuid import UUID

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.db.column_values import assign_changed, row_signature, values_signature
from app.core.utils.time import utc_now
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today

# The line fields a sync writes; compared even when an incoming line omits one (stored value vs None).
_LINE_KEYS = (
    "xero_line_item_id",
    "description",
    "item_code",
    "quantity",
    "unit_amount",
    "line_amount",
    "account_code",
    "tax_type",
    "tax_amount",
    "discount_rate",
    "tracking",
)


def note_customer(contact):
    """Join condition: ``contact`` is the customer of the credit note. A Xero note names its customer
    by Xero ContactID (``xero_contacts.xero_contact_id``); a biz-e note by ``contact_id``. Never by name.
    Each kind leaves the other column empty, so a note matches one customer at most."""
    return (contact.xero_contact_id == XeroCreditNote.xero_contact_id) | (contact.id == XeroCreditNote.contact_id)


def _has_customer():
    """``(invoice, credit note)`` expressions: the document has a contact here (revenue_basis's
    ``without_customer`` is the rest). A credit note's customer is ``note_customer``'s."""
    from sqlalchemy import exists

    from app.features.crm.models.xero_contact import XeroContact

    return (
        exists().where(XeroContact.org_id == XeroInvoice.org_id, XeroContact.id == XeroInvoice.contact_id),
        exists().where(XeroContact.org_id == XeroCreditNote.org_id, note_customer(XeroContact)),
    )


class XeroInvoiceRepository:
    def __init__(self, db: Session):
        self.db = db
        self._currencies: dict[UUID, str] = {}

    def _base_currency(self, org_id: UUID) -> str:
        """The org's revenue currency, read once per repository (one request): every revenue figure
        here asks for it, and the Sales overview builds several."""
        if org_id not in self._currencies:
            from app.features.crm.services.sales_sources import base_currency

            self._currencies[org_id] = base_currency(self.db, org_id)
        return self._currencies[org_id]

    def upsert_invoice(
        self,
        org_id: UUID,
        xero_invoice_id: str,
        xero_tenant_id: str,
        contact_id: UUID | None,
        **fields,
    ) -> XeroInvoice:
        # The Xero sync's write path: it only ever reads or updates an invoice that came from Xero
        # (founder decision 1). A biz-e row is never found here, so it is never overwritten.
        inv = (
            self.db.query(XeroInvoice)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.source == "xero",
                XeroInvoice.xero_invoice_id == xero_invoice_id,
            )
            .first()
        )

        if inv:
            # Only a real change is written (spec xero_sync AC5): this used to rewrite updated_at on every
            # upsert, which bumped the be-cache generation on every sync.
            if assign_changed(inv, {"xero_tenant_id": xero_tenant_id, "contact_id": contact_id, **fields}):
                inv.last_synced_at = utc_now()
                inv.updated_at = utc_now()
        else:
            inv = XeroInvoice(
                id=uuid.uuid4(),  # generate now so inv.id is available before flush
                org_id=org_id,
                xero_invoice_id=xero_invoice_id,
                xero_tenant_id=xero_tenant_id,
                contact_id=contact_id,
                last_synced_at=utc_now(),
                **fields,
            )
            self.db.add(inv)

        return inv

    def replace_line_items(self, invoice_id: UUID, org_id: UUID, line_items: list[dict]) -> bool:
        """Replace the invoice's lines with ``line_items`` unless they are already exactly those (as a
        multiset: stored order isn't reliable). True if anything was written."""
        existing = (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.invoice_id == invoice_id, XeroInvoiceLineItem.org_id == org_id)
            .all()
        )
        keys = sorted({k for item in line_items for k in item} | set(_LINE_KEYS))
        stored = sorted((row_signature(row, keys) for row in existing), key=repr)
        incoming = sorted((values_signature(XeroInvoiceLineItem, item, keys) for item in line_items), key=repr)
        if stored == incoming:
            return False
        self.db.query(XeroInvoiceLineItem).filter(
            XeroInvoiceLineItem.invoice_id == invoice_id, XeroInvoiceLineItem.org_id == org_id
        ).delete(synchronize_session=False)

        for item in line_items:
            li = XeroInvoiceLineItem(
                org_id=org_id,
                invoice_id=invoice_id,
                **item,
            )
            self.db.add(li)
        return True

    def mark_missing_as_deleted(self, org_id: UUID, xero_tenant_id: str, seen_xero_invoice_ids: set[str]) -> int:
        """During a full sync, mark local ACCREC invoices as DELETED if they are absent from Xero snapshot.

        Only invoices that came from Xero: a biz-e invoice is never marked DELETED by a sync, or
        reconcile would put its stock back (founder decision 1)."""
        q = self.db.query(XeroInvoice).filter(
            XeroInvoice.org_id == org_id,
            XeroInvoice.source == "xero",
            XeroInvoice.xero_tenant_id == xero_tenant_id,
            XeroInvoice.invoice_type == "ACCREC",
            XeroInvoice.status.in_(["DRAFT", "SUBMITTED", "AUTHORISED", "PAID", "VOIDED"]),
        )
        if seen_xero_invoice_ids:
            q = q.filter(~XeroInvoice.xero_invoice_id.in_(list(seen_xero_invoice_ids)))

        now = utc_now()
        updated = q.update(
            {
                XeroInvoice.status: "DELETED",
                XeroInvoice.amount_due: 0,
                XeroInvoice.updated_at: now,
                XeroInvoice.last_synced_at: now,
            },
            synchronize_session=False,
        )
        return int(updated or 0)

    def get_by_id(self, invoice_id: UUID, org_id: UUID) -> XeroInvoice | None:
        return (
            self.db.query(XeroInvoice)
            .filter(
                XeroInvoice.id == invoice_id,
                XeroInvoice.org_id == org_id,
            )
            .first()
        )

    def list_for_contact(
        self,
        contact_id: UUID,
        org_id: UUID,
        page: int = 1,
        page_size: int = 25,
    ) -> tuple[list[XeroInvoice], int]:
        q = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.contact_id == contact_id, XeroInvoice.org_id == org_id)
            .order_by(XeroInvoice.date.desc().nulls_last(), XeroInvoice.id.desc())
        )
        total = q.count()
        return q.offset((page - 1) * page_size).limit(page_size).all(), total

    def list_for_org(
        self,
        org_id: UUID,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        outstanding_only: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[XeroInvoice], int]:
        q = self._org_invoice_query(org_id, start_date, end_date, outstanding_only)
        total = q.count()
        rows = (
            q.order_by(XeroInvoice.date.desc().nulls_last(), XeroInvoice.updated_at.desc().nulls_last())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return rows, total

    # The Invoices page's status choices, over biz-e and Xero invoices alike.
    LIST_STATUSES = {
        "draft": ("DRAFT", "SUBMITTED"),
        "awaiting": ("AUTHORISED",),
        "overdue": ("AUTHORISED",),
        "paid": ("PAID",),
        "void": ("VOIDED", "DELETED"),
    }

    def search_for_org(
        self,
        org_id: UUID,
        *,
        status: str | None = None,
        source: str | None = None,
        search: str | None = None,
        today: date | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[tuple[XeroInvoice, str | None]], int]:
        """One page of the org's sales invoices with each customer's name, newest first."""
        from app.features.crm.models.xero_contact import XeroContact

        q = (
            self.db.query(XeroInvoice, XeroContact.name)
            .outerjoin(XeroContact, (XeroContact.id == XeroInvoice.contact_id) & (XeroContact.org_id == org_id))
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.invoice_type == "ACCREC")
        )
        if status:
            q = q.filter(XeroInvoice.status.in_(self.LIST_STATUSES[status]))
        if status == "overdue":
            q = q.filter(XeroInvoice.due_date < today, XeroInvoice.amount_due > 0)
        if source:
            q = q.filter(XeroInvoice.source == source)
        if search:
            q = q.filter(
                or_(
                    XeroInvoice.invoice_number.icontains(search, autoescape=True),
                    XeroInvoice.reference.icontains(search, autoescape=True),
                    XeroContact.name.icontains(search, autoescape=True),
                )
            )
        total = q.count()
        rows = (
            q.order_by(
                XeroInvoice.date.desc().nulls_last(), XeroInvoice.created_at.desc().nulls_last(), XeroInvoice.id.desc()
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return [(row[0], row[1]) for row in rows], total

    def _org_invoice_query(self, org_id, start_date, end_date, outstanding_only):
        q = self.db.query(XeroInvoice).filter(
            XeroInvoice.org_id == org_id,
            XeroInvoice.invoice_type == "ACCREC",
        )
        if start_date:
            q = q.filter(XeroInvoice.date >= start_date)
        if end_date:
            q = q.filter(XeroInvoice.date < end_date)
        if outstanding_only:
            q = q.filter(
                XeroInvoice.status == "AUTHORISED",
                XeroInvoice.amount_due > 0,
                XeroInvoice.overlap.is_(None),
            )
        return q

    def list_revenue(self, org_id, *, start_date, end_date, outstanding_only):
        from app.features.crm.services.sales_sources import RevenueTotal

        revenue = RevenueTotal(currency=self._base_currency(org_id))
        rows = (
            self._org_invoice_query(org_id, start_date, end_date, outstanding_only)
            .filter(XeroInvoice.status.in_(["AUTHORISED", "PAID"]), XeroInvoice.overlap.is_(None))
            .with_entities(XeroInvoice.sub_total, XeroInvoice.total, XeroInvoice.total_tax, XeroInvoice.currency_code)
            .yield_per(1000)
        )
        for row in rows:
            revenue.add(sub_total=row.sub_total, total=row.total, total_tax=row.total_tax, currency=row.currency_code)
        return revenue.as_json()

    def get_line_items(self, invoice_id: UUID, org_id: UUID) -> list[XeroInvoiceLineItem]:
        return (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.invoice_id == invoice_id, XeroInvoiceLineItem.org_id == org_id)
            # Lines in the order entered: without this an update to a line can reorder them on screen.
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .all()
        )

    def line_item_options_for_contact(self, contact_id: UUID, org_id: UUID) -> list[dict]:
        """Return distinct line item description/code combinations for a contact."""
        rows = (
            self.db.query(
                XeroInvoiceLineItem.description,
                XeroInvoiceLineItem.item_code,
            )
            .join(XeroInvoice, XeroInvoiceLineItem.invoice_id == XeroInvoice.id)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.contact_id == contact_id,
                XeroInvoiceLineItem.org_id == org_id,
                or_(
                    XeroInvoiceLineItem.description.isnot(None),
                    XeroInvoiceLineItem.item_code.isnot(None),
                ),
            )
            .group_by(XeroInvoiceLineItem.description, XeroInvoiceLineItem.item_code)
            .order_by(
                XeroInvoiceLineItem.description.asc().nulls_last(), XeroInvoiceLineItem.item_code.asc().nulls_last()
            )
            .all()
        )
        return [
            {
                "description": row.description,
                "item_code": row.item_code,
                "display_label": f"{row.description or 'No description'}{f' ({row.item_code})' if row.item_code else ''}",
            }
            for row in rows
            if row.description or row.item_code
        ]

    def line_item_options_for_org(self, org_id: UUID) -> list[dict]:
        rows = (
            self.db.query(
                XeroInvoiceLineItem.description,
                XeroInvoiceLineItem.item_code,
            )
            .join(XeroInvoice, XeroInvoiceLineItem.invoice_id == XeroInvoice.id)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoiceLineItem.org_id == org_id,
                or_(
                    XeroInvoiceLineItem.description.isnot(None),
                    XeroInvoiceLineItem.item_code.isnot(None),
                ),
            )
            .group_by(XeroInvoiceLineItem.description, XeroInvoiceLineItem.item_code)
            .order_by(
                XeroInvoiceLineItem.description.asc().nulls_last(), XeroInvoiceLineItem.item_code.asc().nulls_last()
            )
            .all()
        )
        return [
            {
                "description": row.description,
                "item_code": row.item_code,
                "display_label": f"{row.description or 'No description'}{f' ({row.item_code})' if row.item_code else ''}",
            }
            for row in rows
            if row.description or row.item_code
        ]

    def line_item_pricing_for_contact(
        self,
        contact_id: UUID,
        org_id: UUID,
        *,
        description: str | None = None,
        item_code: str | None = None,
    ) -> dict | None:
        q = (
            self.db.query(
                XeroInvoiceLineItem.description,
                XeroInvoiceLineItem.item_code,
                XeroInvoiceLineItem.unit_amount,
                XeroInvoiceLineItem.tax_type,
                XeroInvoiceLineItem.account_code,
                XeroInvoice.date,
            )
            .join(XeroInvoice, XeroInvoiceLineItem.invoice_id == XeroInvoice.id)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.contact_id == contact_id,
                XeroInvoiceLineItem.org_id == org_id,
            )
        )
        if description:
            q = q.filter(XeroInvoiceLineItem.description == description)
        if item_code:
            q = q.filter(XeroInvoiceLineItem.item_code == item_code)
        # The newest invoice, then its first matching line in the order it lists them: one product at two
        # prices on one invoice always suggests the same one (wb SALES-LAST-PRICE-TIE).
        row = q.order_by(
            XeroInvoice.date.desc().nulls_last(),
            XeroInvoice.updated_at.desc().nulls_last(),
            XeroInvoice.id.desc(),
            XeroInvoiceLineItem.created_at.asc(),
            XeroInvoiceLineItem.id.asc(),
        ).first()
        if not row:
            return None
        return {
            "description": row.description,
            "item_code": row.item_code,
            "unit_amount": float(row.unit_amount) if row.unit_amount is not None else None,
            "tax_type": row.tax_type,
            "account_code": row.account_code,
            "source_invoice_date": row.date.isoformat() if row.date else None,
        }

    def inferred_due_day_for_contact(self, contact_id: UUID, org_id: UUID, sample_size: int = 50) -> int | None:
        rows = (
            self.db.query(XeroInvoice.due_date)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.contact_id == contact_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.due_date.isnot(None),
            )
            .order_by(XeroInvoice.date.desc().nulls_last(), XeroInvoice.updated_at.desc().nulls_last())
            .limit(sample_size)
            .all()
        )
        days = [int(r.due_date.day) for r in rows if getattr(r, "due_date", None) is not None]
        if not days:
            return None
        from collections import Counter

        counter = Counter(days)
        return counter.most_common(1)[0][0]

    def _revenue_by(
        self, org_id: UUID, key, *filters, credits: bool = True, credit_filters=(), orphans=None, every=None
    ) -> dict:
        """Invoice revenue per ``key(date)`` through the one rule in ``sales_sources`` (X1): ex GST,
        base currency, credit notes taken off. Authorised and paid sales invoices (ACCREC) only.

        With ``orphans`` (a key and an ``(invoice, credit note)`` pair of "has a customer" expressions),
        documents with no known customer are also added to that bucket, in the same queries. With
        ``every`` (a key), every document is also added to that bucket: the window total beside the
        per-key buckets, in the same queries."""
        from sqlalchemy import literal

        from app.features.crm.services.sales_sources import RevenueTotal

        orphan_key, (invoice_has_customer, note_has_customer) = orphans or (None, (literal(True), literal(True)))

        currency = self._base_currency(org_id)
        buckets: dict = {}

        def bucket(day):
            k = key(day)
            if k not in buckets:
                buckets[k] = RevenueTotal(currency=currency)
            return buckets[k]

        invoices = (
            self.db.query(
                XeroInvoice.date,
                XeroInvoice.sub_total,
                XeroInvoice.total,
                XeroInvoice.total_tax,
                XeroInvoice.currency_code,
                invoice_has_customer.label("has_customer"),
            )
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status.in_(["AUTHORISED", "PAID"]),
                XeroInvoice.overlap.is_(None),
                XeroInvoice.date.isnot(None),
                *filters,
            )
            .all()
        )
        notes = (
            self.db.query(
                XeroCreditNote.date,
                XeroCreditNote.total,
                XeroCreditNote.currency,
                XeroCreditNote.raw_fields,
                note_has_customer.label("has_customer"),
            )
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
                XeroCreditNote.overlap.is_(None),
                XeroCreditNote.date.isnot(None),
                *credit_filters,
            )
            .all()
            if credits
            else []
        )

        def targets(row):
            yield bucket(row.date)
            if every is not None:
                if every not in buckets:
                    buckets[every] = RevenueTotal(currency=currency)
                yield buckets[every]
            if orphan_key is not None and not row.has_customer:
                if orphan_key not in buckets:
                    buckets[orphan_key] = RevenueTotal(currency=currency)
                yield buckets[orphan_key]

        for row in invoices:
            for total in targets(row):
                total.add(sub_total=row.sub_total, total=row.total, total_tax=row.total_tax, currency=row.currency_code)
        for note in notes:
            raw = note.raw_fields or {}
            for total in targets(note):
                total.add(
                    sub_total=raw.get("sub_total"),
                    total=note.total,
                    total_tax=raw.get("total_tax"),
                    currency=note.currency,
                    credit=True,
                )
        return buckets

    def revenue_basis(self, org_id: UUID, start_date: date | None = None, end_date: date | None = None) -> dict:
        """The rule's figures for a window (or all time): what the rankings beside it add up to.

        Rankings report it so the documents they couldn't add (``not_converted``, ``ex_gst_unknown``)
        are shown beside them, never folded in silently. ``without_customer`` is the same rule over the
        invoices and credit notes with no known customer (no contact, or a Xero ContactID no contact
        here has): customer views leave them out, so the customers plus it come to ``total``."""
        from app.features.crm.services.sales_sources import RevenueTotal

        filters, credit_filters = [], []
        if start_date:
            filters.append(XeroInvoice.date >= start_date)
            credit_filters.append(XeroCreditNote.date >= start_date)
        if end_date:
            filters.append(XeroInvoice.date < end_date)
            credit_filters.append(XeroCreditNote.date < end_date)
        empty = RevenueTotal(currency=self._base_currency(org_id))
        buckets = self._revenue_by(
            org_id,
            lambda _day: "window",
            *filters,
            credit_filters=tuple(credit_filters),
            orphans=("without_customer", _has_customer()),
        )
        window = buckets.get("window") or empty
        return {**window.as_json(), "without_customer": (buckets.get("without_customer") or empty).as_json()}

    def monthly_revenue_and_basis(self, org_id: UUID) -> tuple[dict, dict]:
        """All-time ``{"YYYY-MM": RevenueTotal}`` and ``revenue_basis(org_id)``, from one pair of queries.

        The Sales overview needs this month, last month, the newest months' trend and the all-time
        basis. Each document is added to its month, to the window and, with no known customer, to
        ``without_customer``: the same ``add`` on the same rows as the separate calls, so the same
        figures (Decimal sums do not depend on order)."""
        from app.features.crm.services.sales_sources import RevenueTotal

        empty = RevenueTotal(currency=self._base_currency(org_id))
        # The month keys are "YYYY-MM"; the two extra buckets' keys can never be one.
        buckets = self._revenue_by(
            org_id,
            lambda day: day.strftime("%Y-%m"),
            every="window",
            orphans=("without_customer", _has_customer()),
        )
        window = buckets.pop("window", None) or empty
        orphaned = buckets.pop("without_customer", None) or empty
        return buckets, {**window.as_json(), "without_customer": orphaned.as_json()}

    def _matched_sizes(self, org_id: UUID) -> dict:
        """The pack sizes each sale line was matched to batches at, by Xero invoice id and line key."""
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

        sizes = defaultdict(set)
        for invoice_id, line_key, size in (
            self.db.query(
                SalesFifoAllocation.xero_invoice_id,
                SalesFifoAllocation.xero_line_key,
                SalesFifoAllocation.units_per_line,
            )
            .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.units_per_line.isnot(None))
            .distinct()
            .all()
        ):
            sizes[invoice_id, line_key] |= {size}
        return sizes

    def _line_revenue(
        self,
        org_id: UUID,
        key,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        contact_id: UUID | None = None,
        by_customer: bool = False,
        sizes: bool = False,
    ) -> dict:
        """Invoice and credit-note lines grouped by ``key(line)`` into ``LineRevenue`` (the X1 rule).

        Authorised and paid sales invoices and credit notes dated in [start, end). A credit note belongs
        to a customer through its Xero ContactID (``xero_contacts.xero_contact_id``), or a biz-e note
        through its ``contact_id``; never its contact name. ``by_customer`` (or ``contact_id``) leaves out documents with no known customer. Each line
        passed to ``key`` carries ``contact_id``, ``contact_name``, ``item_code``, ``description``,
        ``product_mapping_id`` (the product a biz-e line names; None otherwise), ``source`` ('xero' or
        'bize': a biz-e line with no product is revenue only, never matched by its words) and
        ``document_id``. ``sizes`` also splits the units by the pack size recorded with each sale."""
        from types import SimpleNamespace

        from app.features.crm.models.xero_contact import XeroContact
        from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
        from app.features.crm.services.sales_sources import (
            LineRevenue,
            _tax_inclusive,
            credit_line_amounts,
            document_revenue,
            invoice_line_amounts,
            sold_size,
        )

        currency = self._base_currency(org_id)
        need_contact = by_customer or contact_id is not None
        groups: dict = {}

        def add(line, **amounts):
            k = key(line)
            if k not in groups:
                groups[k] = LineRevenue(currency=currency)
            groups[k].add(document_id=line.document_id, **amounts)

        invoice_contact = (XeroContact.org_id == XeroInvoice.org_id) & (XeroContact.id == XeroInvoice.contact_id)
        q = (
            self.db.query(
                XeroInvoice.id.label("document_id"),
                XeroInvoice.sub_total,
                XeroInvoice.total_tax,
                XeroInvoice.total,
                XeroInvoice.currency_code,
                XeroContact.id.label("contact_id"),
                XeroContact.name.label("contact_name"),
                XeroInvoiceLineItem.item_code,
                XeroInvoiceLineItem.description,
                XeroInvoiceLineItem.product_mapping_id,
                XeroInvoice.source,
                XeroInvoiceLineItem.quantity,
                XeroInvoiceLineItem.line_amount,
                XeroInvoiceLineItem.tax_amount,
                XeroInvoiceLineItem.units_per_line,
                XeroInvoiceLineItem.xero_line_item_id,
                XeroInvoice.xero_invoice_id,
            )
            .join(
                XeroInvoiceLineItem,
                (XeroInvoiceLineItem.org_id == XeroInvoice.org_id) & (XeroInvoiceLineItem.invoice_id == XeroInvoice.id),
            )
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status.in_(["AUTHORISED", "PAID"]),
                XeroInvoice.overlap.is_(None),
                XeroInvoice.date.isnot(None),  # as _revenue_by: an undated invoice is in no window
            )
        )
        q = q.join(XeroContact, invoice_contact) if need_contact else q.outerjoin(XeroContact, invoice_contact)
        if contact_id is not None:
            q = q.filter(XeroInvoice.contact_id == contact_id)
        if start_date:
            q = q.filter(XeroInvoice.date >= start_date)
        if end_date:
            q = q.filter(XeroInvoice.date < end_date)
        # The order matching numbers an invoice's lines in, for the ones Xero gave no id.
        q = q.order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
        matched_at = self._matched_sizes(org_id) if sizes else defaultdict(set)
        by_invoice: dict = {}
        for row in q.all():
            by_invoice.setdefault(row.document_id, []).append(row)
        for rows in by_invoice.values():
            invoice = rows[0]
            known = document_revenue(invoice.sub_total, invoice.total, invoice.total_tax) is not None
            inclusive = _tax_inclusive(invoice, rows)  # the invoice's lines are all here: date is per invoice
            for index, row in enumerate(rows):
                ex_gst, inc_gst = invoice_line_amounts(row, inclusive)
                line_key = (row.xero_line_item_id or f"position:{index + 1}").strip()
                add(
                    row,
                    ex_gst=ex_gst if known else None,
                    inc_gst=inc_gst,
                    currency=row.currency_code,
                    quantity=row.quantity,
                    size=sold_size(row.units_per_line, matched_at[row.xero_invoice_id, line_key]),
                )

        note_contact = (XeroContact.org_id == XeroCreditNote.org_id) & note_customer(XeroContact)
        q = (
            self.db.query(
                XeroCreditNote.id.label("document_id"),
                XeroCreditNote.total.label("note_total"),
                XeroCreditNote.currency,
                XeroCreditNote.raw_fields,
                XeroContact.id.label("contact_id"),
                XeroContact.name.label("contact_name"),
                XeroCreditNoteLine.line_key,
                XeroCreditNoteLine.item_code,
                XeroCreditNoteLine.description,
                XeroCreditNoteLine.line_amount,
                XeroCreditNoteLine.product_mapping_id,
                XeroCreditNote.source,
            )
            .join(
                XeroCreditNoteLine,
                (XeroCreditNoteLine.org_id == XeroCreditNote.org_id)
                & (XeroCreditNoteLine.credit_note_id == XeroCreditNote.id),
            )
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
                XeroCreditNote.overlap.is_(None),
                XeroCreditNote.date.isnot(None),
                XeroCreditNoteLine.is_current.is_(True),
            )
        )
        q = q.join(XeroContact, note_contact) if need_contact else q.outerjoin(XeroContact, note_contact)
        if contact_id is not None:
            q = q.filter(XeroContact.id == contact_id)
        if start_date:
            q = q.filter(XeroCreditNote.date >= start_date)
        if end_date:
            q = q.filter(XeroCreditNote.date < end_date)
        by_note: dict = {}
        for row in q.all():
            by_note.setdefault(row.document_id, []).append(row)
        for rows in by_note.values():
            raw = rows[0].raw_fields or {}
            known = document_revenue(raw.get("sub_total"), rows[0].note_total, raw.get("total_tax")) is not None
            current = {row.line_key: row.line_amount for row in rows}
            for row in rows:
                ex_gst, inc_gst = credit_line_amounts(
                    line_key=row.line_key,
                    line_amount=row.line_amount,
                    note_total=row.note_total,
                    raw_fields=row.raw_fields,
                    current_lines=current,
                )
                line = SimpleNamespace(
                    document_id=row.document_id,
                    contact_id=row.contact_id,
                    contact_name=row.contact_name,
                    item_code=row.item_code,
                    description=row.description,
                    # A biz-e credit line names its product as a biz-e invoice line does; a Xero
                    # credit line is grouped by its words, as it always has been.
                    product_mapping_id=row.product_mapping_id if row.source == "bize" else None,
                    source=row.source,
                )
                add(line, ex_gst=ex_gst if known else None, inc_gst=inc_gst, currency=row.currency, credit=True)
        return groups

    def home_revenue(
        self, org_id: UUID, previous_start: date, month_start: date, next_start: date, today: date
    ) -> tuple[dict, list[dict]]:
        """Home's two revenue views from one read of invoices and one of credit notes (X1 rules).

        Returns ``(monthly, daily_mtd)``: exactly ``monthly_revenue_between(org_id, previous_start,
        next_start)`` and ``daily_sales_totals_for_period(org_id, month_start, today + 1 day)``. The
        month-to-date days are a subset of the two months, so there is no need to read them twice.
        """
        from datetime import timedelta

        from app.features.crm.services.sales_sources import RevenueTotal

        currency = self._base_currency(org_id)
        day_end = today + timedelta(days=1)
        monthly: dict = {}
        daily: dict = {}

        def buckets_for(day):
            out = [monthly.setdefault(day.strftime("%Y-%m"), RevenueTotal(currency=currency))]
            if month_start <= day < day_end:
                out.append(daily.setdefault(day.isoformat(), RevenueTotal(currency=currency)))
            return out

        invoices = (
            self.db.query(
                XeroInvoice.date,
                XeroInvoice.sub_total,
                XeroInvoice.total,
                XeroInvoice.total_tax,
                XeroInvoice.currency_code,
            )
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status.in_(["AUTHORISED", "PAID"]),
                XeroInvoice.overlap.is_(None),
                XeroInvoice.date.isnot(None),
                XeroInvoice.date >= previous_start,
                XeroInvoice.date < next_start,
            )
            .all()
        )
        notes = (
            self.db.query(XeroCreditNote.date, XeroCreditNote.total, XeroCreditNote.currency, XeroCreditNote.raw_fields)
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
                XeroCreditNote.overlap.is_(None),
                XeroCreditNote.date.isnot(None),
                XeroCreditNote.date >= previous_start,
                XeroCreditNote.date < next_start,
            )
            .all()
        )
        for row in invoices:
            for total in buckets_for(row.date):
                total.add(sub_total=row.sub_total, total=row.total, total_tax=row.total_tax, currency=row.currency_code)
        for note in notes:
            raw = note.raw_fields or {}
            for total in buckets_for(note.date):
                total.add(
                    sub_total=raw.get("sub_total"),
                    total=note.total,
                    total_tax=raw.get("total_tax"),
                    currency=note.currency,
                    credit=True,
                )
        return monthly, [{"day": day, **daily[day].as_json()} for day in sorted(daily)]

    def sales_totals_for_period(self, org_id: UUID, start_date: date, end_date: date) -> dict:
        """Invoice revenue in [start, end): ``total`` ex GST in the base currency, as a Decimal."""
        from app.features.crm.services.sales_sources import RevenueTotal

        buckets = self._revenue_by(
            org_id,
            lambda _day: "period",
            XeroInvoice.date >= start_date,
            XeroInvoice.date < end_date,
            credit_filters=(XeroCreditNote.date >= start_date, XeroCreditNote.date < end_date),
        )
        period = buckets.get("period") or RevenueTotal(currency=self._base_currency(org_id))
        return {
            "total": period.revenue,
            "invoiced_inc_gst": period.invoiced_inc_gst,
            "invoice_count": period.invoice_count,
            "not_converted": period.not_converted,
        }

    def monthly_revenue_between(self, org_id: UUID, start_date: date, end_date: date) -> dict:
        """``{"YYYY-MM": RevenueTotal}`` for [start, end) in one pass: Home and the Sales overview
        compare this month with last without a query pair per month."""
        return self._revenue_by(
            org_id,
            lambda day: day.strftime("%Y-%m"),
            XeroInvoice.date >= start_date,
            XeroInvoice.date < end_date,
            credit_filters=(XeroCreditNote.date >= start_date, XeroCreditNote.date < end_date),
        )

    def outstanding_receivables(self, org_id: UUID) -> dict:
        row = (
            self.db.query(
                func.sum(XeroInvoice.amount_due).label("total"),
                func.count(XeroInvoice.id).label("invoice_count"),
            )
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status == "AUTHORISED",
                XeroInvoice.amount_due > 0,
                XeroInvoice.overlap.is_(None),
            )
            .one()
        )
        return {"total": float(row.total or 0), "invoice_count": row.invoice_count or 0}

    def top_products(
        self,
        org_id: UUID,
        limit: int | None = 8,
        start_date: date | None = None,
        end_date: date | None = None,
        descending: bool = True,
        *,
        contact_id: UUID | None = None,
    ) -> list[dict]:
        """Line revenue per Xero item (code and description), by the X1 rule: ex GST, base currency,
        credit-note lines taken off. ``invoiced_inc_gst`` keeps the old GST-inclusive figure."""
        groups = self._line_revenue(
            org_id,
            lambda line: (line.item_code, line.description, line.product_mapping_id, line.source),
            start_date=start_date,
            end_date=end_date,
            contact_id=contact_id,
            sizes=True,
        )
        rows = _ranked(
            groups,
            descending,
            lambda k: ((k[1] or "").casefold(), (k[0] or "").casefold(), str(k[2] or ""), k[3] or ""),
        )
        if limit is not None:
            rows = rows[:limit]
        return [
            {
                "item_code": item_code,
                "description": description,
                "product_mapping_id": str(product_mapping_id) if product_mapping_id else None,
                "source": source,
                **_line_figures(line),
            }
            for (item_code, description, product_mapping_id, source), line in rows
        ]

    def product_sales_summary(self, org_id: UUID) -> dict:
        """Totals for every authorised customer-sales line, independent of a ranked view: units sold
        and line revenue by the X1 rule (ex GST, base currency, credit-note lines taken off)."""
        from app.features.crm.services.sales_sources import LineRevenue

        groups = self._line_revenue(org_id, lambda _line: "all")
        total = groups.get("all") or LineRevenue(currency=self._base_currency(org_id))
        return {
            "total_qty": float(total.quantity),
            "total_revenue": _money_float(total.revenue),
            "invoiced_inc_gst": _money_float(total.invoiced_inc_gst),
        }

    def monthly_sales_totals(self, org_id: UUID, months: int = 12) -> list[dict]:
        """Monthly invoice revenue (ex GST, base currency, credit notes off), newest month first."""
        buckets = self._revenue_by(org_id, lambda day: day.strftime("%Y-%m"))
        return [{"month": month, **buckets[month].as_json()} for month in sorted(buckets, reverse=True)[:months]]

    def daily_sales_totals_for_period(self, org_id: UUID, start_date: date, end_date: date) -> list[dict]:
        """Daily invoice revenue in [start, end), by the same rule as ``monthly_sales_totals``."""
        buckets = self._revenue_by(
            org_id,
            lambda day: day.isoformat(),
            XeroInvoice.date >= start_date,
            XeroInvoice.date < end_date,
            credit_filters=(XeroCreditNote.date >= start_date, XeroCreditNote.date < end_date),
        )
        return [{"day": day, **buckets[day].as_json()} for day in sorted(buckets)]

    def monthly_sales_totals_for_contact(
        self,
        contact_id: UUID,
        org_id: UUID,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[dict]:
        """One customer's monthly invoice revenue, oldest first, by the same rule. A credit note comes
        off the customer its Xero ContactID names (``xero_contacts.xero_contact_id``), or a biz-e note's
        ``contact_id`` names, in its own month."""
        from app.features.crm.models.xero_contact import XeroContact

        filters = [XeroInvoice.contact_id == contact_id]
        xero_contact_id = (
            self.db.query(XeroContact.xero_contact_id)
            .filter(XeroContact.org_id == org_id, XeroContact.id == contact_id)
            .scalar()
        )
        # A biz-e credit note names its customer; a Xero one, its Xero ContactID. Never ``== None``:
        # that would read as IS NULL and take every other customer's biz-e credit too.
        mine = XeroCreditNote.contact_id == contact_id
        if xero_contact_id is not None:
            mine = mine | (XeroCreditNote.xero_contact_id == xero_contact_id)
        credit_filters = [mine]
        if start_date:
            filters.append(XeroInvoice.date >= start_date)
            credit_filters.append(XeroCreditNote.date >= start_date)
        if end_date:
            filters.append(XeroInvoice.date < end_date)
            credit_filters.append(XeroCreditNote.date < end_date)
        buckets = self._revenue_by(
            org_id,
            lambda day: day.strftime("%Y-%m"),
            *filters,
            credit_filters=tuple(credit_filters),
        )
        return [{"month": month, **buckets[month].as_json()} for month in sorted(buckets)]

    def customer_sales_breakdown(
        self,
        org_id: UUID,
        top_n: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        descending: bool = True,
    ) -> list[dict]:
        """Per-customer invoice revenue by the X1 rule (``RevenueTotal``): ex GST, base currency, the
        customer's credit notes (matched by Xero ContactID, or a biz-e note's ``contact_id``) taken off. ``total`` is a 2-dp float, as this
        has always returned; ``invoiced_inc_gst`` keeps the old figure (Xero totals, every currency)."""
        from app.features.crm.models.xero_contact import XeroContact
        from app.features.crm.services.sales_sources import RevenueTotal

        currency = self._base_currency(org_id)
        customers: dict = {}

        def customer(contact_id, name) -> dict:
            if contact_id not in customers:
                customers[contact_id] = {"name": name, "revenue": RevenueTotal(currency=currency), "last": None}
            return customers[contact_id]

        invoices = (
            self.db.query(
                XeroInvoice.contact_id,
                XeroContact.name,
                XeroInvoice.date,
                XeroInvoice.sub_total,
                XeroInvoice.total,
                XeroInvoice.total_tax,
                XeroInvoice.currency_code,
            )
            .join(XeroContact, (XeroContact.org_id == XeroInvoice.org_id) & (XeroContact.id == XeroInvoice.contact_id))
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status.in_(["AUTHORISED", "PAID"]),
                XeroInvoice.overlap.is_(None),
                XeroInvoice.date.isnot(None),  # as _revenue_by: an undated invoice is in no window
            )
        )
        notes = (
            self.db.query(
                XeroContact.id,
                XeroContact.name,
                XeroCreditNote.total,
                XeroCreditNote.currency,
                XeroCreditNote.raw_fields,
            )
            .join(XeroContact, (XeroContact.org_id == XeroCreditNote.org_id) & note_customer(XeroContact))
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
                XeroCreditNote.overlap.is_(None),
                XeroCreditNote.date.isnot(None),
            )
        )
        if start_date:
            invoices = invoices.filter(XeroInvoice.date >= start_date)
            notes = notes.filter(XeroCreditNote.date >= start_date)
        if end_date:
            invoices = invoices.filter(XeroInvoice.date < end_date)
            notes = notes.filter(XeroCreditNote.date < end_date)
        for row in invoices.all():
            entry = customer(row.contact_id, row.name)
            entry["revenue"].add(
                sub_total=row.sub_total, total=row.total, total_tax=row.total_tax, currency=row.currency_code
            )
            if row.date and (entry["last"] is None or row.date > entry["last"]):
                entry["last"] = row.date
        for row in notes.all():
            raw = row.raw_fields or {}
            customer(row.id, row.name)["revenue"].add(
                sub_total=raw.get("sub_total"),
                total=row.total,
                total_tax=raw.get("total_tax"),
                currency=row.currency,
                credit=True,
            )

        # Names break ties for display order only; the customer is its id.
        ordered = sorted(customers.items(), key=lambda item: ((item[1]["name"] or "").casefold(), str(item[0])))
        ordered.sort(key=lambda item: item[1]["revenue"].revenue, reverse=descending)
        return [
            {
                "contact_id": str(contact_id),
                "contact_name": entry["name"],
                "total": _money_float(entry["revenue"].revenue),
                "invoiced_inc_gst": _money_float(entry["revenue"].invoiced_inc_gst),
                "invoice_count": entry["revenue"].invoice_count,
                "not_converted": entry["revenue"].not_converted,
                "ex_gst_unknown": entry["revenue"].ex_gst_unknown,
                "last_invoice_date": entry["last"].isoformat() if entry["last"] else None,
            }
            for contact_id, entry in ordered[:top_n]
        ]

    def authorised_customer_count(self, org_id: UUID) -> int:
        """Count distinct customers with an authorised (including subsequently paid) sale."""
        count = (
            self.db.query(func.count(func.distinct(XeroInvoice.contact_id)))
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status.in_(["AUTHORISED", "PAID"]),
                XeroInvoice.overlap.is_(None),
            )
            .scalar()
        )
        return int(count or 0)

    def customer_product_breakdown(
        self,
        org_id: UUID,
        limit: int | None = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        descending: bool = True,
        *,
        include_invoice_ids: bool = False,
    ) -> list[dict]:
        """Line revenue per customer and Xero item by the X1 rule, as ``top_products``. A credit note
        counts against the customer its Xero ContactID names; one with no known customer is left out."""
        groups = self._line_revenue(
            org_id,
            lambda line: (
                line.contact_id,
                line.contact_name,
                line.item_code,
                line.description,
                line.product_mapping_id,
                line.source,
            ),
            start_date=start_date,
            end_date=end_date,
            by_customer=True,
            sizes=True,
        )
        rows = _ranked(
            groups,
            descending,
            lambda k: (
                (k[1] or "").casefold(),
                str(k[0]),
                (k[3] or "").casefold(),
                (k[2] or "").casefold(),
                str(k[4] or ""),
                k[5] or "",
            ),
        )
        if limit is not None:
            rows = rows[:limit]
        return [
            {
                "contact_id": str(contact_id) if contact_id else None,
                "contact_name": contact_name,
                "item_code": item_code,
                "description": description,
                "product_mapping_id": str(product_mapping_id) if product_mapping_id else None,
                "source": source,
                **_line_figures(line),
                "invoice_count": len(line.invoice_ids),
                **({"invoice_ids": sorted(line.invoice_ids, key=str)} if include_invoice_ids else {}),
            }
            for (contact_id, contact_name, item_code, description, product_mapping_id, source), line in rows
        ]

    def churn_risk_data(self, org_id: UUID) -> list[dict]:
        """Last purchase date + avg repeat interval per customer."""

        from app.features.crm.models.xero_contact import XeroContact

        rows = (
            self.db.query(
                XeroInvoice.contact_id,
                XeroContact.name.label("contact_name"),
                func.max(XeroInvoice.date).label("last_invoice_date"),
                func.min(XeroInvoice.date).label("first_invoice_date"),
                func.count(XeroInvoice.id).label("invoice_count"),
                func.sum(XeroInvoice.total).label("lifetime_value"),
            )
            .join(XeroContact, XeroInvoice.contact_id == XeroContact.id)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == "ACCREC",
                XeroInvoice.status.in_(["AUTHORISED", "PAID"]),
                XeroInvoice.overlap.is_(None),
            )
            .group_by(XeroInvoice.contact_id, XeroContact.name)
            .having(func.count(XeroInvoice.id) >= 1)
            .order_by(func.max(XeroInvoice.date).asc())
            .all()
        )

        today = sales_today()

        results = []
        for row in rows:
            days_since = (today - row.last_invoice_date).days if row.last_invoice_date else None
            count = row.invoice_count
            avg_days_between = None
            if count > 1 and row.first_invoice_date and row.last_invoice_date:
                span = (row.last_invoice_date - row.first_invoice_date).days
                avg_days_between = round(span / (count - 1)) if count > 1 else None

            risk_tier = "low"
            if days_since is not None and avg_days_between is not None:
                if days_since > avg_days_between * 2:
                    risk_tier = "high"
                elif days_since > avg_days_between * 1.5:
                    risk_tier = "medium"
            elif days_since is not None and days_since > 90:
                risk_tier = "high"
            elif days_since is not None and days_since > 45:
                risk_tier = "medium"

            results.append(
                {
                    "contact_id": str(row.contact_id),
                    "contact_name": row.contact_name,
                    "last_invoice_date": row.last_invoice_date.isoformat() if row.last_invoice_date else None,
                    "days_since_last_invoice": days_since,
                    "invoice_count": count,
                    "avg_days_between_purchases": avg_days_between,
                    "lifetime_value": float(row.lifetime_value or 0),
                    "risk_tier": risk_tier,
                }
            )

        return results

    def count_for_org(self, org_id: UUID) -> int:
        return self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id).count()


def _money_float(value) -> float:
    from app.features.crm.services.sales_sources import money_float

    return money_float(value)


def _ranked(groups: dict, descending: bool, tie_key) -> list:
    """``(key, LineRevenue)`` pairs by revenue; ``tie_key(key)`` orders equal revenue for display."""
    ordered = sorted(groups.items(), key=lambda item: tie_key(item[0]))
    ordered.sort(key=lambda item: item[1].revenue, reverse=descending)
    return ordered


def _line_figures(line) -> dict:
    return {
        "total_qty": float(line.quantity),
        "qty_by_size": dict(line.quantity_by_size),
        "total_revenue": _money_float(line.revenue),
        "invoiced_inc_gst": _money_float(line.invoiced_inc_gst),
    }
