"""Apply mapped Xero sales to labelled final-product inventory using FIFO."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository, producer_stock_predicate
from app.core.services.lot_holds import held_lot_ids_subquery
from app.core.utils.inventory_quantity import parse_stored_quantity_to_decimal
from app.core.utils.unit_conversion import is_count_unit
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.repositories.sales_traceability_repo import SalesTraceabilityConfigRepository

_SALE_INVOICE_TYPE = "ACCREC"
_SALE_STATUSES = {"AUTHORISED", "PAID"}


class ReturnedSaleLineError(ValueError):
    """A Biz-E sale line has a customer return recorded against its batches. The return put its
    units back already: reversing the line's sale would put them back a second time."""

    def __init__(self):
        super().__init__(
            "A customer return is recorded against this sale line, so the batches it came from can't change"
        )


class SalesTraceabilityService:
    """Keep local Xero sales and labelled inventory in a durable, reversible agreement."""

    def __init__(self, db: Session):
        self.db = db
        self.inventory = InventoryRepository(db)
        self.config_repo = SalesTraceabilityConfigRepository(db)

    def reconcile_org(
        self, org_id: UUID, *, sync_job_id: UUID | None = None, source: str | None = None
    ) -> dict[str, int]:
        """Backfill and incrementally maintain FIFO allocations for all synced sales.

        Reconciliation intentionally examines the local invoice snapshot, rather than
        only records returned by this Xero request. Adding a product mapping after an
        initial sync therefore becomes effective on the next ordinary sync, without a
        special historical-import path.

        ``source`` limits it to one kind of invoice: the Xero sync passes ``"xero"`` so it never
        touches a Biz-E invoice's stock (founder decision 1). A user's "re-run matching" passes None.
        """
        query = self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id)
        if source is not None:
            query = query.filter(XeroInvoice.source == source)
        invoices = query.order_by(XeroInvoice.date.asc().nulls_last(), XeroInvoice.created_at.asc()).all()
        summary = defaultdict(int)
        confirmed = self._confirm_due_reviews(org_id, source=source)
        if confirmed:
            summary["auto_confirmed"] += confirmed
        for invoice in invoices:
            if invoice.source != "bize":
                result = self._reconcile_invoice(org_id, invoice, sync_job_id=sync_job_id)
            else:
                # A Biz-E sale with a customer return can't be put back (ReturnedSaleLineError): it
                # keeps its batches, and the rest of the run goes on.
                try:
                    with self.db.begin_nested():
                        result = self._reconcile_invoice(org_id, invoice, sync_job_id=sync_job_id)
                except ReturnedSaleLineError:
                    summary["kept_for_return"] += 1
                    continue
            for key, value in result.items():
                summary[key] += value
        return dict(summary)

    def _reconcile_invoice(
        self,
        org_id: UUID,
        invoice: XeroInvoice,
        *,
        sync_job_id: UUID | None = None,
        only: frozenset[str] | None = None,
    ) -> dict[str, int]:
        """Match the invoice's lines to batches. With ``only``, just those lines are matched, reversed
        or counted, and every other line's stock stays exactly as it is: a Biz-E edit passes the lines
        whose product or quantity it changed, so an edit never moves another line's stock, whatever
        changed around the sale since (go-live, free stock, pack size) (!852 review)."""
        line_items = (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id == invoice.id)
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .all()
        )
        keys = [(line.xero_line_item_id or f"position:{index + 1}").strip() for index, line in enumerate(line_items)]
        if only is not None:
            picked = [(key, line) for key, line in zip(keys, line_items, strict=True) if key in only]
            keys = [key for key, _line in picked]
            line_items = [line for _key, line in picked]
        active_sale = (invoice.invoice_type or "").upper() == _SALE_INVOICE_TYPE and (
            invoice.status or ""
        ).upper() in _SALE_STATUSES
        if not active_sale:
            restored = self._reverse_invoice_allocations(
                org_id, invoice.xero_invoice_id, invoice=invoice, sync_job_id=sync_job_id
            )
            return {"reversed": restored} if restored else {}

        # Plan 1.3: tracing starts at go-live. An earlier sale stays in sales reporting but
        # isn't matched to batches (the opening stocktake already reflects it); any match
        # made before the go-live date was set is undone.
        go_live = self._go_live_date(org_id)
        if go_live is not None and invoice.date is not None and invoice.date < go_live:
            if only is None:
                restored = self._reverse_invoice_allocations(org_id, invoice.xero_invoice_id)
            else:
                restored = sum(
                    self._reverse_allocations(self._line_allocations(org_id, invoice.xero_invoice_id, key))
                    for key in keys
                )
            summary = {"before_go_live": len(line_items)}
            if restored:
                summary["reversed"] = restored
            return summary

        config = self.config_repo.get_for_org(org_id)
        strategy = (config.matching_strategy if config is not None else "fifo") or "fifo"
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        contact = (
            self.db.query(XeroContact)
            .filter(XeroContact.org_id == org_id, XeroContact.id == invoice.contact_id)
            .first()
            if invoice.contact_id
            else None
        )
        summary = defaultdict(int)
        for line_key, line in zip(keys, line_items, strict=True):
            match = self._find_mapping(line, mappings, strict)
            existing = self._line_allocations(org_id, invoice.xero_invoice_id, line_key)
            if any(a.tasting_allocation_id for a in existing):
                # Sold at a tasting or event: recorded against that outing's stock, which left
                # the warehouse when it was taken out. Never re-matched to warehouse stock.
                summary["sold_at_outing"] += 1
                continue
            if match is None:
                # An existing allocation remains a historical fact even if somebody
                # later removes/edits its mapping. Do not silently put stock back.
                if not existing:
                    summary["unmapped"] += 1
                continue
            quantity = _positive_quantity(line.quantity)
            if quantity is None:
                if not existing:
                    summary["invalid_quantity"] += 1
                continue
            # Plan 1.2: a "Case of 6" line takes 6 stock units per quantity.
            quantity = quantity * _units_per_line(invoice, line, match)
            if match.biz_e_source_output_id is None:
                # NAMEID-FIFO: a mapping that names a product but not its workflow output can't
                # say whose stock to take. Never guess by name: the line waits in review (reason
                # "needs_product") until the owner picks the product. Earlier matches stand.
                if not existing:
                    summary["needs_product"] += 1
                continue
            if self._matches_existing(existing, match, quantity):
                summary["already_allocated"] += 1
                continue
            if existing and invoice.source == "bize" and self._returned_allocation_ids(existing):
                # A customer return already put some of this line back; its batches stand.
                summary["kept_for_return"] += 1
                continue
            if strategy == "manual":
                # Plan 1.1: the owner picks the batch for each line (see assign_line).
                # A line already assigned keeps its batches unless its quantity changed.
                if existing:
                    self._reverse_allocations(existing)
                summary["awaiting_assignment"] += 1
                continue
            if existing:
                self._reverse_allocations(existing, invoice=invoice, contact=contact, sync_job_id=sync_job_id)
            reference = _line_reference(invoice.xero_invoice_id, line_key)
            try:
                consumed = self.inventory.consume_final_product_fifo(
                    org_id,
                    match.biz_e_source_output_id,
                    quantity,
                    reference=reference,
                    label=match.biz_e_product_name,
                    sale_context={
                        "product_name": match.biz_e_product_name,
                        "action": "sale",
                        "quantity_sold": str(quantity),
                        "invoice_number": invoice.invoice_number or invoice.xero_invoice_id,
                        "customer_name": contact.name if contact else "Unknown customer",
                        "item_code": line.item_code,
                        "sync_job_id": str(sync_job_id) if sync_job_id else None,
                    },
                    correlation_id=sync_job_id,
                    commit=False,
                )
            except ValueError as exc:
                # FIFO refuses partial consumption, and counted stock moves in whole units.
                # Leave this line unallocated so a later stock correction/replay can safely
                # retry it in date order.
                summary["fractional_quantity" if "whole numbers" in str(exc) else "insufficient_stock"] += 1
                continue
            review = strategy == "hybrid" and (match.match_type or "exact") != "exact"
            created = [self._new_allocation(org_id, invoice, line_key, match, row) for row in consumed]
            presold = any(a.presold for a in created)
            for allocation in created:
                if strategy == "hybrid" and (review or presold):
                    allocation.status = "pending_review"
                    allocation.review_due_at = _now() + timedelta(days=self._review_days(config))
                self.db.add(allocation)
            self.db.flush()
            summary["allocated"] += 1
            if presold:
                summary["presold"] += 1
        return dict(summary)

    # --- plan 1.1: pre-sales, hybrid review, manual assignment ----------------------------

    def _new_allocation(self, org_id, invoice, line_key, match, row) -> SalesFifoAllocation:
        item_id = UUID(row["inventory_item_id"])
        return SalesFifoAllocation(
            org_id=org_id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key=line_key,
            inventory_item_id=item_id,
            product_mapping_id=match.id,
            product_name=match.biz_e_product_name,
            quantity=Decimal(row["quantity_consumed"]),
            unit=row["unit"],
            presold=_is_presold(self.db, org_id, item_id, invoice.date),
        )

    @staticmethod
    def _review_days(config) -> int:
        try:
            return max(1, min(90, int(getattr(config, "manual_review_days", None) or 7)))
        except (TypeError, ValueError):
            return 7

    def _confirm_due_reviews(self, org_id: UUID, *, source: str | None = None) -> int:
        """Hybrid matches nobody changed within the review window confirm themselves."""
        query = self.db.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.org_id == org_id,
            SalesFifoAllocation.status == "pending_review",
            SalesFifoAllocation.review_due_at <= _now(),
        )
        if source is not None:
            query = query.filter(
                SalesFifoAllocation.xero_invoice_id.in_(
                    self.db.query(XeroInvoice.xero_invoice_id).filter(
                        XeroInvoice.org_id == org_id, XeroInvoice.source == source
                    )
                )
            )
        due = query.all()
        for allocation in due:
            allocation.status = "confirmed"
        if due:
            self.db.flush()
        return len({(a.xero_invoice_id, a.xero_line_key) for a in due})

    def _line_and_match(self, org_id: UUID, invoice_id: str, line_key: str):
        invoice = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id == invoice_id)
            .one_or_none()
        )
        if invoice is None:
            raise ValueError("Invoice not found")
        if not _is_active_sale(invoice):
            # A draft, void or deleted sale has no stock to take: a batch picked for it would stay
            # consumed when the draft is deleted (cross-review !845).
            raise ValueError("Only an approved or paid sale can be matched to batches")
        lines = (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id == invoice.id)
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .all()
        )
        line = next(
            (ln for i, ln in enumerate(lines) if (ln.xero_line_item_id or f"position:{i + 1}").strip() == line_key),
            None,
        )
        if line is None:
            raise ValueError("Invoice line not found")
        config = self.config_repo.get_for_org(org_id)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        match = self._find_mapping(line, mappings, True if config is None else bool(config.strict_mapping))
        if match is None:
            raise ValueError("This line isn't mapped to a product yet")
        quantity = _positive_quantity(line.quantity)
        if quantity is None:
            raise ValueError("This line has no quantity")
        return invoice, line, match, quantity * _units_per_line(invoice, line, match)

    def confirm_line(self, org_id: UUID, invoice_id: str, line_key: str) -> int:
        allocations = self._line_allocations(org_id, invoice_id, line_key)
        for allocation in allocations:
            allocation.status = "confirmed"
            allocation.review_due_at = None
        self.db.flush()
        return len(allocations)

    def assign_line(
        self, org_id: UUID, invoice_id: str, line_key: str, picks: list[dict], site_id: UUID | None = None
    ) -> list[SalesFifoAllocation]:
        """Put a sale line on the batches the owner chose (replacing any earlier match)."""
        invoice, _line, match, needed = self._line_and_match(org_id, invoice_id, line_key)
        if match.biz_e_source_output_id is None:
            raise ValueError("Pick which product this sale is for before choosing its batches")
        parsed = []
        for pick in picks or []:
            try:
                item_id = UUID(str(pick.get("inventory_item_id")))
                qty = Decimal(str(pick.get("quantity")))
            except (InvalidOperation, ValueError, TypeError, AttributeError):
                raise ValueError("Each pick needs an inventory_item_id and a quantity") from None
            if qty > 0:
                parsed.append((item_id, qty))
        if not parsed:
            raise ValueError("Choose at least one batch")
        total = sum((q for _, q in parsed), Decimal("0"))
        if total != needed:
            raise ValueError(f"The batches must add up to {needed.normalize():f}; they add up to {total.normalize():f}")

        existing = self._line_allocations(org_id, invoice_id, line_key)
        if any(a.tasting_allocation_id for a in existing):
            raise ValueError("This line was sold at a tasting or event; its bottles came from that outing's stock")
        if existing:
            self._reverse_allocations(existing)
        reference = _line_reference(invoice_id, line_key)
        created = []
        for item_id, qty in parsed:
            row = self.inventory.consume_final_product_lot(
                org_id, item_id, qty, reference=reference, commit=False, site_id=site_id
            )
            # The batch must be the mapped product by identity (the output it was made from), never
            # a same-named batch of another workflow. The caller rolls back on refusal.
            item = _own_row(self.db, InventoryItem, org_id, item_id)
            if item is None or item.source_output_id != match.biz_e_source_output_id:
                raise ValueError(f"That batch isn't {match.biz_e_product_name}")
            allocation = self._new_allocation(org_id, invoice, line_key, match, row)
            self.db.add(allocation)
            created.append(allocation)
        self.db.flush()
        return created

    def lot_candidates(self, org_id: UUID, source_output_id: UUID, site_id: UUID | None = None) -> list[dict]:
        """Batches made from workflow output ``source_output_id`` in stock, oldest first, for the
        owner to pick from. By identity, never by name (wb NAMEID-FIFO)."""
        from app.core.db.site_operations import resolve_site

        selected_site = resolve_site(self.db, org_id, site_id)
        items = self.db.query(InventoryItem).filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_output_id == source_output_id,
            InventoryItem.inventory_type == "final_product",
            producer_stock_predicate(),
            InventoryItem.quantity > 0,
            InventoryItem.id.not_in(held_lot_ids_subquery(org_id)),
        )
        if selected_site is not None:
            items = items.filter(InventoryItem.site_id == selected_site)
        items = items.all()
        rows = []
        for i in items:
            made = _made_on(self.db, i)
            rows.append(
                {
                    "inventory_item_id": str(i.id),
                    "batch": i.supplier_batch_number or (i.extra_data or {}).get("batch_number"),
                    "available": f"{Decimal(str(i.quantity)).normalize():f}",
                    "unit": i.unit,
                    "made_on": made.isoformat() if made else None,
                }
            )
        return sorted(rows, key=lambda r: (r["made_on"] or "9999", r["batch"] or ""))

    def review_queue(self, org_id: UUID, limit: int = 200) -> dict:
        """Hybrid matches waiting for review, and (manual mode) lines waiting for a batch."""
        config = self.config_repo.get_for_org(org_id)
        strategy = (config.matching_strategy if config is not None else "fifo") or "fifo"
        pending = (
            self.db.query(SalesFifoAllocation)
            .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.status == "pending_review")
            .order_by(SalesFifoAllocation.review_due_at.asc())
            .limit(limit)
            .all()
        )
        invoices = {
            inv.xero_invoice_id: inv
            for inv in self.db.query(XeroInvoice)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.xero_invoice_id.in_({a.xero_invoice_id for a in pending} or {""}),
            )
            .all()
        }
        grouped: dict = {}
        for a in pending:
            key = (a.xero_invoice_id, a.xero_line_key)
            inv = invoices.get(a.xero_invoice_id)
            entry = grouped.setdefault(
                key,
                {
                    "invoice_id": a.xero_invoice_id,
                    "line_key": a.xero_line_key,
                    "invoice_number": getattr(inv, "invoice_number", None),
                    "invoice_date": inv.date.isoformat() if inv is not None and inv.date else None,
                    "product_name": a.product_name,
                    "product_mapping_id": str(a.product_mapping_id) if a.product_mapping_id else None,
                    "source_output_id": None,
                    "review_due_at": a.review_due_at.isoformat() if a.review_due_at else None,
                    "presold": False,
                    "batches": [],
                },
            )
            item = _own_row(self.db, InventoryItem, org_id, a.inventory_item_id)
            if item is not None and item.source_output_id is not None:
                entry["source_output_id"] = str(item.source_output_id)
            entry["presold"] = entry["presold"] or bool(a.presold)
            entry["batches"].append(
                {
                    "inventory_item_id": str(a.inventory_item_id),
                    "batch": getattr(item, "supplier_batch_number", None),
                    "quantity": f"{Decimal(str(a.quantity)).normalize():f}",
                    "unit": a.unit,
                }
            )
        to_assign = self._lines_to_assign(org_id, limit) if strategy == "manual" else []
        unmatched = self._unmatched_sales_lines(org_id, limit)
        # Labels say which product is which when two share a name ("Workflow – Output").
        from app.core.services.product_identity import NEEDS_PRODUCT_MESSAGE, product_outputs

        products = product_outputs(self.db, org_id)
        labels = {p["source_output_id"]: p["label"] for p in products}
        for row in [*to_assign, *unmatched]:
            row["product_label"] = labels.get(row.get("source_output_id") or "", row.get("product_name"))
            if row.get("reason") == "needs_product":
                row["message"] = NEEDS_PRODUCT_MESSAGE
        for entry in grouped.values():
            entry["product_label"] = labels.get(entry.get("source_output_id") or "", entry["product_name"])
        return {
            "mode": strategy,
            "pending_review": list(grouped.values()),
            "to_assign": to_assign,
            "unmatched": unmatched,
            "products": [{"source_output_id": p["source_output_id"], "label": p["label"]} for p in products],
        }

    def _unmatched_sales_lines(self, org_id: UUID, limit: int) -> list[dict]:
        """Return active post-go-live sale lines that have no mapping or enough stock."""
        go_live = self._go_live_date(org_id)
        config = self.config_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        strategy = (config.matching_strategy if config is not None else "fifo") or "fifo"
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        allocated: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        for invoice_id, line_key, amount in (
            self.db.query(
                SalesFifoAllocation.xero_invoice_id,
                SalesFifoAllocation.xero_line_key,
                SalesFifoAllocation.quantity,
            )
            .filter(SalesFifoAllocation.org_id == org_id)
            .all()
        ):
            allocated[(invoice_id, line_key)] += Decimal(str(amount))
        invoices = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id)
            .order_by(XeroInvoice.date.asc().nulls_last(), XeroInvoice.created_at.asc())
            .all()
        )
        lines_by_invoice = self._invoice_lines_by_id(org_id, invoices)
        # Stock per workflow output, the same key FIFO drains by (wb NAMEID-FIFO).
        stock_items_by_output: dict[UUID, list[InventoryItem]] = defaultdict(list)
        output_ids = {m.biz_e_source_output_id for m in mappings if m.biz_e_source_output_id is not None}
        if output_ids:
            stock_items = (
                self.db.query(InventoryItem)
                .filter(
                    InventoryItem.org_id == org_id,
                    InventoryItem.source_output_id.in_(output_ids),
                    InventoryItem.inventory_type == "final_product",
                    InventoryItem.quantity > 0,
                    producer_stock_predicate(),
                    InventoryItem.id.not_in(held_lot_ids_subquery(org_id)),
                )
                .all()
            )
            for item in stock_items:
                stock_items_by_output[item.source_output_id].append(item)
        stock_cache: dict[UUID, Decimal] = {}
        rows = []
        for invoice in invoices:
            if (invoice.invoice_type or "").upper() != _SALE_INVOICE_TYPE or (
                invoice.status or ""
            ).upper() not in _SALE_STATUSES:
                continue
            if go_live is not None and invoice.date is not None and invoice.date < go_live:
                continue
            lines = lines_by_invoice.get(invoice.id, [])
            for index, line in enumerate(lines):
                line_key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                match = self._find_mapping(line, mappings, strict)
                quantity = _positive_quantity(line.quantity)
                existing = allocated.get((invoice.xero_invoice_id, line_key))
                if existing is not None:
                    # Removing a mapping does not undo historical allocations, but an
                    # allocation for only part of an otherwise valid line is a gap.
                    if (
                        match is None
                        or quantity is None
                        or existing == quantity * _units_per_line(invoice, line, match)
                    ):
                        continue
                    rows.append(
                        {
                            "invoice_id": invoice.xero_invoice_id,
                            "line_key": line_key,
                            "invoice_number": invoice.invoice_number,
                            "invoice_date": invoice.date.isoformat() if invoice.date else None,
                            "description": line.description,
                            "item_code": line.item_code,
                            "product_name": match.biz_e_product_name,
                            "quantity": f"{(quantity * _units_per_line(invoice, line, match)).normalize():f}",
                            "available": f"{existing.normalize():f}",
                            "reason": "allocation_mismatch",
                        }
                    )
                    if len(rows) >= limit:
                        return rows
                    continue
                if quantity is None:
                    rows.append(
                        {
                            "invoice_id": invoice.xero_invoice_id,
                            "line_key": line_key,
                            "invoice_number": invoice.invoice_number,
                            "invoice_date": invoice.date.isoformat() if invoice.date else None,
                            "description": line.description,
                            "item_code": line.item_code,
                            "product_name": None,
                            "quantity": str(line.quantity),
                            "available": "0",
                            "reason": "invalid_quantity",
                        }
                    )
                    if len(rows) >= limit:
                        return rows
                    continue
                reason = "unmapped"
                product_name = None
                needed = quantity
                available = Decimal("0")
                if match is not None and match.biz_e_source_output_id is None:
                    product_name = match.biz_e_product_name
                    needed = quantity * _units_per_line(invoice, line, match)
                    reason = "needs_product"
                elif match is not None:
                    product_name = match.biz_e_product_name
                    needed = quantity * _units_per_line(invoice, line, match)
                    stock_key = match.biz_e_source_output_id
                    if stock_key not in stock_cache:
                        available = Decimal("0")
                        for item in stock_items_by_output.get(stock_key, []):
                            item_quantity = parse_stored_quantity_to_decimal(item.quantity)
                            if is_count_unit(item.unit):
                                item_quantity = item_quantity.to_integral_value(rounding=ROUND_FLOOR)
                            available += item_quantity
                        stock_cache[stock_key] = available
                    available = stock_cache[stock_key]
                    if not available.is_finite() or not needed.is_finite():
                        continue
                    if available >= needed:
                        # Earlier unallocated invoice lines would consume this stock
                        # first during replay. Reserve it before assessing later lines.
                        stock_cache[stock_key] = available - needed
                        reason = "awaiting_assignment" if strategy == "manual" else "awaiting_replay"
                    else:
                        reason = "no_stock"
                else:
                    reason = "unmapped"
                rows.append(
                    {
                        "invoice_id": invoice.xero_invoice_id,
                        "line_key": line_key,
                        "invoice_number": invoice.invoice_number,
                        "invoice_date": invoice.date.isoformat() if invoice.date else None,
                        "description": line.description,
                        "item_code": line.item_code,
                        "product_name": product_name,
                        **_product_ref(match),
                        "quantity": f"{needed.normalize():f}",
                        "available": f"{available.normalize():f}",
                        "reason": reason,
                    }
                )
                if len(rows) >= limit:
                    return rows
        return rows

    def _lines_to_assign(self, org_id: UUID, limit: int) -> list[dict]:
        go_live = self._go_live_date(org_id)
        config = self.config_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        allocated = {
            (a.xero_invoice_id, a.xero_line_key)
            for a in self.db.query(SalesFifoAllocation.xero_invoice_id, SalesFifoAllocation.xero_line_key)
            .filter(SalesFifoAllocation.org_id == org_id)
            .all()
        }
        out = []
        invoices = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id)
            .order_by(XeroInvoice.date.asc().nulls_last())
            .all()
        )
        lines_by_invoice = self._invoice_lines_by_id(org_id, invoices)
        for inv in invoices:
            if (inv.invoice_type or "").upper() != _SALE_INVOICE_TYPE or (
                inv.status or ""
            ).upper() not in _SALE_STATUSES:
                continue
            if go_live is not None and inv.date is not None and inv.date < go_live:
                continue
            lines = lines_by_invoice.get(inv.id, [])
            for index, line in enumerate(lines):
                key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                if (inv.xero_invoice_id, key) in allocated:
                    continue
                match = self._find_mapping(line, mappings, strict)
                quantity = _positive_quantity(line.quantity)
                if match is None or quantity is None or match.biz_e_source_output_id is None:
                    # A mapping with no workflow output is listed under "unmatched" as
                    # needs_product: no batch can be chosen until its product is.
                    continue
                out.append(
                    {
                        "invoice_id": inv.xero_invoice_id,
                        "line_key": key,
                        "invoice_number": inv.invoice_number,
                        "invoice_date": inv.date.isoformat() if inv.date else None,
                        "description": line.description,
                        "product_name": match.biz_e_product_name,
                        **_product_ref(match),
                        "quantity": f"{(quantity * _units_per_line(inv, line, match)).normalize():f}",
                    }
                )
                if len(out) >= limit:
                    return out
        return out

    def _invoice_lines_by_id(self, org_id: UUID, invoices: list[XeroInvoice]) -> dict[UUID, list[XeroInvoiceLineItem]]:
        lines_by_invoice: dict[UUID, list[XeroInvoiceLineItem]] = defaultdict(list)
        invoice_ids = [invoice.id for invoice in invoices]
        if invoice_ids:
            lines = (
                self.db.query(XeroInvoiceLineItem)
                .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id.in_(invoice_ids))
                .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
                .all()
            )
            for line in lines:
                lines_by_invoice[line.invoice_id].append(line)
        return lines_by_invoice

    def _go_live_date(self, org_id: UUID):
        cache = self.__dict__.setdefault("_go_live_cache", {})
        if org_id not in cache:
            from app.core.db.models.organisation import Organisation

            org = self.db.get(Organisation, org_id)
            cache[org_id] = getattr(org, "go_live_date", None)
        return cache[org_id]

    def _line_allocations(self, org_id: UUID, invoice_id: str, line_key: str) -> list[SalesFifoAllocation]:
        return (
            self.db.query(SalesFifoAllocation)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id == invoice_id,
                SalesFifoAllocation.xero_line_key == line_key,
            )
            .order_by(SalesFifoAllocation.created_at.asc(), SalesFifoAllocation.id.asc())
            .all()
        )

    def _matches_existing(
        self, existing: list[SalesFifoAllocation], mapping: ProductMapping, quantity: Decimal
    ) -> bool:
        """The line's batches still answer this mapping: same mapping, same product by identity
        (the lots were made from the mapping's workflow output), same quantity. Re-pointing a
        mapping at another output re-matches the line; renaming a product does not. A lot with
        no output id (stock from before outputs were linked) can't be told apart, so a match
        already made on it stands rather than being undone on a guess."""
        if not existing or any(a.product_mapping_id != mapping.id for a in existing):
            return False
        if sum((parse_stored_quantity_to_decimal(row.quantity) for row in existing), Decimal("0")) != quantity:
            return False
        lot_ids = {a.inventory_item_id for a in existing}
        outputs = {
            output_id
            for (output_id,) in self.db.query(InventoryItem.source_output_id).filter(
                InventoryItem.org_id == existing[0].org_id, InventoryItem.id.in_(lot_ids)
            )
        }
        return outputs <= {mapping.biz_e_source_output_id, None}

    def _reverse_invoice_allocations(
        self,
        org_id: UUID,
        invoice_id: str,
        *,
        invoice: XeroInvoice | None = None,
        sync_job_id: UUID | None = None,
    ) -> int:
        allocations = (
            self.db.query(SalesFifoAllocation)
            .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == invoice_id)
            .order_by(SalesFifoAllocation.created_at.desc(), SalesFifoAllocation.id.desc())
            .all()
        )
        return self._reverse_allocations(allocations, invoice=invoice, sync_job_id=sync_job_id)

    def _reverse_allocations(
        self,
        allocations: list[SalesFifoAllocation],
        *,
        invoice: XeroInvoice | None = None,
        contact: XeroContact | None = None,
        sync_job_id: UUID | None = None,
    ) -> int:
        # A sale made at a tasting or event took nothing from the warehouse; there is nothing
        # to put back, and its record stays.
        allocations = [a for a in allocations if a.tasting_allocation_id is None]
        if allocations and invoice is None:
            invoice = (
                self.db.query(XeroInvoice)
                .filter(
                    XeroInvoice.org_id == allocations[0].org_id,
                    XeroInvoice.xero_invoice_id == allocations[0].xero_invoice_id,
                )
                .first()
            )
        if allocations and invoice is not None and invoice.source == "bize":
            # The boundary every Biz-E path reaches (batch reassignment, edit, void, re-matching):
            # lock the rows first, so a return being recorded (record_return locks the same row)
            # either commits before this looks, or finds the allocation gone after.
            ids = sorted(a.id for a in allocations)
            self.db.query(SalesFifoAllocation.id).filter(
                SalesFifoAllocation.org_id == allocations[0].org_id, SalesFifoAllocation.id.in_(ids)
            ).order_by(SalesFifoAllocation.id).with_for_update().all()
            if self._returned_allocation_ids(allocations):
                raise ReturnedSaleLineError()
        if invoice is not None and contact is None and invoice.contact_id:
            contact = (
                self.db.query(XeroContact)
                .filter(XeroContact.org_id == invoice.org_id, XeroContact.id == invoice.contact_id)
                .first()
            )
        for allocation in allocations:
            self.inventory.reverse_final_product_fifo_consumption(
                allocation.org_id,
                allocation.inventory_item_id,
                allocation.quantity,
                reference=_line_reference(allocation.xero_invoice_id, allocation.xero_line_key),
                sale_context={
                    "product_name": allocation.product_name,
                    "action": "reversal",
                    "quantity_sold": str(allocation.quantity),
                    "invoice_number": (invoice.invoice_number or invoice.xero_invoice_id) if invoice else "",
                    "customer_name": contact.name if contact else "Unknown customer",
                    "sync_job_id": str(sync_job_id) if sync_job_id else None,
                },
                correlation_id=sync_job_id,
                commit=False,
            )
            self.db.delete(allocation)
        self.db.flush()
        return len(allocations)

    def _returned_allocation_ids(self, allocations: list[SalesFifoAllocation]) -> set[UUID]:
        from app.features.crm.models.sales_return import SalesReturn

        if not allocations:
            return set()
        rows = (
            self.db.query(SalesReturn.allocation_id)
            .filter(
                SalesReturn.org_id == allocations[0].org_id,
                SalesReturn.allocation_id.in_([a.id for a in allocations]),
            )
            .distinct()
        )
        return {allocation_id for (allocation_id,) in rows}

    @staticmethod
    def _find_mapping(
        line: XeroInvoiceLineItem,
        mappings: list[ProductMapping],
        strict: bool,
    ) -> ProductMapping | None:
        # A Biz-E line names its product (spec sales_without_xero): that mapping, while it is
        # active, and never a text rule. A line whose product was turned off waits unmatched, and a
        # free-text Biz-E line (no product) is revenue only: never matched by its words.
        picked = getattr(line, "product_mapping_id", None)
        if picked is not None:
            return next((mapping for mapping in mappings if str(mapping.id) == str(picked)), None)
        if _is_bize_line(line):
            return None
        values = [str(value).strip() for value in (line.description, line.item_code) if str(value or "").strip()]
        exact_matches = []
        contains_matches = []
        for mapping in mappings:
            pattern = mapping.xero_description_pattern.strip()
            if not pattern:
                continue
            exact = any(value.casefold() == pattern.casefold() for value in values)
            if exact and mapping.match_type in {"exact", "alias"}:
                exact_matches.append(mapping)
                continue
            if (
                not strict
                and mapping.match_type in {"contains", "alias"}
                and any(pattern.casefold() in value.casefold() for value in values)
            ):
                contains_matches.append(mapping)

        # A precise product rule must take precedence over a broad phrase such as
        # "Wildflower". Otherwise adding a partial rule would make existing exact
        # mappings ambiguous instead of extending coverage to price variants.
        if exact_matches:
            return exact_matches[0] if len(exact_matches) == 1 else None
        return contains_matches[0] if len(contains_matches) == 1 else None


def _is_active_sale(invoice: XeroInvoice) -> bool:
    return (invoice.invoice_type or "").upper() == _SALE_INVOICE_TYPE and (
        invoice.status or ""
    ).upper() in _SALE_STATUSES


def _is_bize_line(line) -> bool:
    """A line of an invoice issued in Biz-E: its source says so (report rows carry it), or its
    permanent key does ('bize:<line id>', set when the line is made and never changed)."""
    if getattr(line, "source", None) == "bize":
        return True
    return str(getattr(line, "xero_line_item_id", None) or "").startswith("bize:")


def _product_ref(match: ProductMapping | None) -> dict:
    """Ids the matching page acts on (the mapping and its workflow output); never shown."""
    if match is None:
        return {"product_mapping_id": None, "source_output_id": None}
    return {
        "product_mapping_id": str(match.id),
        "source_output_id": str(match.biz_e_source_output_id) if match.biz_e_source_output_id else None,
    }


def _now() -> datetime:
    return datetime.now(UTC)


def _made_on(db, item) -> date | None:
    """When a finished batch came into being: its producing step, else its bottling date."""
    step_id = getattr(item, "source_execution_step_id", None)
    if step_id is not None:
        from app.core.db.models.execution_step import ExecutionStep

        step = _own_row(db, ExecutionStep, item.org_id, step_id)
        if step is not None and step.completed_at is not None:
            return step.completed_at.date()
    bottled = (getattr(item, "extra_data", None) or {}).get("bottled_on")
    if bottled:
        try:
            return date.fromisoformat(str(bottled))
        except ValueError:
            pass
    if getattr(item, "purchase_date", None):
        return item.purchase_date
    created = getattr(item, "created_at", None)
    return created.date() if created else None


def _own_row(db, model, org_id: UUID, row_id: UUID):
    """``db.get`` that only ever returns ``org_id``'s own row, else None.

    ``Session.get()`` can answer from the identity map without a query, so neither the global
    tenant filter nor a WHERE clause applies; and with no tenant context that filter fails open.
    Checking the row's own ``org_id`` closes both.
    """
    row = db.get(model, row_id)
    return row if row is not None and row.org_id == org_id else None


def _is_presold(db, org_id: UUID, item_id: UUID, invoice_date: date | None) -> bool:
    """A sale filled from a batch made after the invoice date (plan 1.1)."""
    if invoice_date is None:
        return False
    item = _own_row(db, InventoryItem, org_id, item_id)
    made = _made_on(db, item) if item is not None else None
    return made is not None and made > invoice_date


def _units_per_line(invoice: XeroInvoice, line: XeroInvoiceLineItem, match: ProductMapping) -> int:
    """Stock units one quantity of ``line`` takes. A Biz-E invoice line records its pack size when
    the invoice is approved (and again only when an edit matches its sale afresh), so its stock is
    matched at that size, never at a mapping edited since (!852 review). A Xero line records none
    and takes the mapping's."""
    if invoice.source == "bize" and getattr(line, "units_per_line", None) is not None:
        return int(line.units_per_line)
    return int(getattr(match, "units_per_line", None) or 1)


def _positive_quantity(raw: Any) -> Decimal | None:
    try:
        quantity = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return quantity if quantity.is_finite() and quantity > 0 else None


def _line_reference(invoice_id: str, line_key: str) -> str:
    return f"xero:{invoice_id}:{line_key}"


def _contact_address(contact: XeroContact | None) -> str | None:
    """One line from the contact's recorded addresses, preferring the street address."""
    addresses = [a for a in (contact.addresses if contact else None) or [] if isinstance(a, dict)]
    addresses.sort(key=lambda a: {"STREET": 0, "POBOX": 1}.get(str(a.get("type") or "").upper(), 2))
    for address in addresses:
        parts = [
            str(address.get(key)).strip()
            for key in ("line1", "line2", "city", "region", "postal_code", "country")
            if address.get(key) and str(address.get(key)).strip()
        ]
        if parts:
            return ", ".join(parts)
    return None


def append_sales_to_dag(
    db: Session,
    org_id: UUID,
    inventory_item_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return terminal sale nodes and exact inventory-batch allocation edges.

    Sales are deliberately virtual DAG nodes: the persisted fact remains the durable
    ``SalesFifoAllocation`` row, while a grouped node represents the customer-facing
    Xero invoice line. This keeps one sale visible even when FIFO fulfilled it from
    several labelled batches.
    """
    item_ids = []
    for item_id in inventory_item_ids:
        try:
            item_ids.append(UUID(str(item_id)))
        except (TypeError, ValueError):
            continue
    if not item_ids:
        return [], []

    allocations = (
        db.query(SalesFifoAllocation)
        .filter(
            SalesFifoAllocation.org_id == org_id,
            SalesFifoAllocation.inventory_item_id.in_(item_ids),
        )
        .all()
    )
    if not allocations:
        return [], []

    invoice_ids = {allocation.xero_invoice_id for allocation in allocations}
    invoices = (
        db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id.in_(invoice_ids)).all()
    )
    invoices_by_external_id = {invoice.xero_invoice_id: invoice for invoice in invoices}
    invoice_row_ids = [invoice.id for invoice in invoices]
    line_items = (
        db.query(XeroInvoiceLineItem)
        .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id.in_(invoice_row_ids))
        .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
        .all()
        if invoice_row_ids
        else []
    )
    lines_by_invoice_and_key: dict[tuple[str, str], XeroInvoiceLineItem] = {}
    lines_by_invoice: dict[UUID, list[XeroInvoiceLineItem]] = defaultdict(list)
    for line in line_items:
        lines_by_invoice[line.invoice_id].append(line)
    for invoice in invoices:
        for position, line in enumerate(lines_by_invoice.get(invoice.id, []), start=1):
            line_key = (line.xero_line_item_id or f"position:{position}").strip()
            lines_by_invoice_and_key[(invoice.xero_invoice_id, line_key)] = line

    contact_ids = {invoice.contact_id for invoice in invoices if invoice.contact_id}
    contacts_by_id = {
        contact.id: contact
        for contact in (
            db.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.id.in_(contact_ids)).all()
            if contact_ids
            else []
        )
    }

    grouped: dict[tuple[str, str], list[SalesFifoAllocation]] = defaultdict(list)
    for allocation in allocations:
        grouped[(allocation.xero_invoice_id, allocation.xero_line_key)].append(allocation)

    sale_nodes: list[dict[str, Any]] = []
    sale_edges: list[dict[str, Any]] = []
    for (invoice_external_id, line_key), line_allocations in grouped.items():
        invoice = invoices_by_external_id.get(invoice_external_id)
        line = lines_by_invoice_and_key.get((invoice_external_id, line_key))
        contact = contacts_by_id.get(invoice.contact_id) if invoice and invoice.contact_id else None
        sale_id = f"sale:{invoice_external_id}:{line_key}"
        allocated_quantity = sum((Decimal(str(row.quantity)) for row in line_allocations), Decimal("0"))
        sale_nodes.append(
            {
                "id": sale_id,
                "node_type": "sale",
                "inventory_type": "sale",
                "name": (line.description if line and line.description else line_allocations[0].product_name),
                "quantity": str(line.quantity if line and line.quantity is not None else allocated_quantity),
                "unit": line_allocations[0].unit,
                "sale_date": invoice.date.isoformat() if invoice and invoice.date else None,
                "invoice_number": invoice.invoice_number if invoice else None,
                "invoice_status": invoice.status if invoice else None,
                "customer_name": contact.name if contact else None,
                # Profile details for recall mode, which contacts each unique customer once.
                "customer_id": str(contact.id) if contact else None,
                "customer_primary_contact": (
                    " ".join(part for part in (contact.first_name, contact.last_name) if part) or None
                    if contact
                    else None
                ),
                "customer_email": contact.email_address if contact else None,
                "customer_phone": contact.phone_number if contact else None,
                "customer_address": _contact_address(contact),
                "item_code": line.item_code if line else None,
                "xero_invoice_id": invoice_external_id,
                "xero_line_key": line_key,
                # Plan 1.1: filled from a batch made after the invoice (a pre-sale), and
                # whether the owner still has to review the match (hybrid mode).
                "presold": any(bool(getattr(row, "presold", False)) for row in line_allocations),
                "match_status": (
                    "pending_review"
                    if any(getattr(row, "status", "confirmed") == "pending_review" for row in line_allocations)
                    else "confirmed"
                ),
            }
        )
        for allocation in line_allocations:
            sale_edges.append(
                {
                    "from_id": str(allocation.inventory_item_id),
                    "to_id": sale_id,
                    "execution_id": None,
                    "edge_type": "sale",
                    "quantity": str(allocation.quantity),
                }
            )
    return sale_nodes, sale_edges
