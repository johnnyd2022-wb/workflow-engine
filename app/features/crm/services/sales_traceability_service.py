"""Apply mapped Xero sales to labelled final-product inventory using FIFO."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import (
    InventoryRepository,
    physical_stock_predicate,
    producer_goods_predicate,
)
from app.core.services.lot_holds import held_lot_ids_subquery
from app.core.utils.inventory_quantity import parse_stored_quantity_to_decimal
from app.core.utils.unit_conversion import is_count_unit
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.repositories.sales_traceability_repo import SalesTraceabilityConfigRepository
from app.features.crm.services import waiting_words
from app.features.crm.services.credited_sales import CreditedSale, credited_sales, save_answer
from app.features.crm.services.mapping_rules import agreed, text_matches, why_unmatched
from app.features.crm.services.ship_from import SeveralSitesError, ShipFrom, ShipFromError

_SALE_INVOICE_TYPE = "ACCREC"
_SALE_STATUSES = {"AUTHORISED", "PAID"}


class ReturnedSaleLineError(ValueError):
    """A biz-e sale line has a customer return recorded against its batches. The return put its
    units back already: reversing the line's sale would put them back a second time."""

    def __init__(self):
        super().__init__(
            "A customer return is recorded against this sale line, so the batches it came from can't change"
        )


class SaleLinesChangedError(ValueError):
    """The sale lines kept changing while they were being locked; the caller can try again."""


_LOCK_ATTEMPTS = 3


def require_held(allocations, held: set[UUID]) -> None:
    """Refuse to move stock for a sale line this writer didn't lock first.

    A writer reads the rows it will undo after its lock returns. Another writer can commit a new
    sale line in between (the first one on a line that had none, so the lock set was empty and
    stable). Undoing that row would take its batch before its sale line, the order every other
    writer avoids, and can deadlock (wb XERO-VOID-AFTER-RETURN). Nothing has moved yet, so the
    caller rolls back and the person tries again.
    """
    if any(a.id not in held for a in allocations):
        raise SaleLinesChangedError("This sale changed while it was being saved. Try again.")


def lock_sale_lines_stably(service: SalesTraceabilityService, org_id: UUID, current) -> set[UUID]:
    """Lock the sale lines ``current()`` names, in id order, and make sure they are all of them.

    Locking the ids read beforehand isn't enough on its own (wb XERO-VOID-AFTER-RETURN): if
    another writer replaces those rows while this waits, the lock returns without the old ones
    and the replacement was never locked. A writer that then moves its stock would take a batch
    before a sale line, the order every other writer avoids, and can deadlock. So ``current()``
    is read again once the locks are held; if it changed, the locks are let go (the savepoint is
    rolled back, which releases them) and taken again. Raises ``SaleLinesChangedError`` if it never
    settles. No stock may have moved yet: call this before any batch.
    """
    for _ in range(_LOCK_ATTEMPTS):
        savepoint = service.db.begin_nested()
        locked = service.lock_sale_lines(org_id, current())
        if current() == locked:
            savepoint.commit()
            return locked
        savepoint.rollback()
    raise SaleLinesChangedError("This sale changed while it was being saved. Try again.")


def what_was_saved(summary: dict) -> str:
    """What a run of matching that stopped part way had saved, for the message about it."""
    matched, back = summary.get("allocated", 0), summary.get("reversed", 0)
    kept = {0: "No new lines were matched", 1: "The 1 line it matched is saved"}.get(
        matched, f"The {matched} lines it matched are saved"
    )
    if back:
        kept += f". Stock from {back} earlier {'match' if back == 1 else 'matches'} was put back"
    return kept


class SalesTraceabilityService:
    """Keep local Xero sales and labelled inventory in a durable, reversible agreement."""

    def __init__(self, db: Session):
        self.db = db
        self.inventory = InventoryRepository(db)
        self.config_repo = SalesTraceabilityConfigRepository(db)

    def reconcile_org(
        self, org_id: UUID, *, sync_job_id: UUID | None = None, source: str | None = None, commit: bool = False
    ) -> dict[str, int]:
        """Backfill and incrementally maintain FIFO allocations for all synced sales.

        Reconciliation intentionally examines the local invoice snapshot, rather than
        only records returned by this Xero request. Adding a product mapping after an
        initial sync therefore becomes effective on the next ordinary sync, without a
        special historical-import path.

        ``source`` limits it to one kind of invoice: the Xero sync passes ``"xero"`` so it never
        touches a biz-e invoice's stock (founder decision 1). A user's "re-run matching" passes None.

        ``commit`` saves what the caller has written, then each invoice as it is matched, so the stock is only ever
        locked for one invoice. The caller must hold the org's sync lock for its session, not its transaction.
        Without it, everything is locked at once and the caller commits.
        """
        # First: a sale biz-e already has must not take stock, or count, a second time (SALES-NX-OVERLAP).
        from app.features.crm.services.sale_overlaps import SaleOverlapService

        overlaps = SaleOverlapService(self.db)
        staged = overlaps.stage(org_id, locks_after=True)
        query = self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id)
        if source is not None:
            query = query.filter(XeroInvoice.source == source)
        invoices = query.order_by(XeroInvoice.date.asc().nulls_last(), XeroInvoice.created_at.asc()).all()
        # With ``commit``, only what must be saved with the invoices goes first: a sale just held gives its stock back.
        first = [i for i in staged if i.overlap is not None] if commit else invoices
        # Only the sale lines this pass may change are locked, in id order, before any stock moves
        # (wb XERO-VOID-AFTER-RETURN): sale lines by id, then batches, the order every writer of
        # sale lines keeps (returns, batch reassignment, outing links). Unchanged invoices take no
        # lock, so an hourly sync over a long history doesn't hold up unrelated returns. Taken
        # before any savepoint below, so a biz-e invoice rolled back to its savepoint keeps them.
        self._credited = credited_sales(self, org_id)
        self._held = self.lock_sale_lines(org_id, self._changing_sale_lines(org_id, first))
        overlaps.release_tied(org_id)
        self._ship_from = ShipFrom(self.db, org_id)
        summary = defaultdict(int)
        try:
            self.lock_batches(org_id, first)
            confirmed = self._confirm_due_reviews(org_id, source=source)
            if confirmed:
                summary["auto_confirmed"] += confirmed
            for invoice in first:
                self._add_match(summary, org_id, invoice, sync_job_id)
            overlaps.write_events(org_id)
            if commit:
                self.db.commit()
                self.saved = dict(summary)
                done = {invoice.id for invoice in first}
                self._match_one_by_one(summary, org_id, [i for i in invoices if i.id not in done], sync_job_id)
        finally:
            self._held = self._batches = self._ship_from = self._credited = None
        return dict(summary)

    def _match_one_by_one(self, summary, org_id: UUID, invoices: list[XeroInvoice], sync_job_id: UUID | None) -> None:
        """Match each invoice in a transaction of its own, oldest first.

        Any stock change in the business waits for the one that wrote the last stock event, so a long backlog in one
        transaction stopped everybody selling, moving and counting until it ended (wb SALE-LINES-LOCK-ONE-BY-ONE). If
        this stops part way, what is matched stays matched, and the next run carries on from there: it looks at every
        invoice, in the same order."""
        changing = set(self._changing_sale_lines(org_id, invoices).values())
        matched = set(
            self.db.query(SalesFifoAllocation.xero_invoice_id, SalesFifoAllocation.xero_line_key).filter(
                SalesFifoAllocation.org_id == org_id
            )
        )
        changing |= {key[0] for key in self._products_sold(org_id, invoices) if key not in matched}
        for invoice in invoices:
            if invoice.xero_invoice_id not in changing:
                # Counted, not changed: nothing is locked, and a line somebody changes meanwhile waits for the next run.
                self._held = self._batches = set()
                self._add_match(summary, org_id, invoice, sync_job_id)
                continue
            self._held = self._batches = None  # ``_reconcile_invoice`` locks what this one needs
            try:
                self._add_match(summary, org_id, invoice, sync_job_id)
            except SaleLinesChangedError:
                summary["deferred"] += 1  # raised before anything moved
            self.db.commit()
            self.saved = dict(summary)
            self.db.expire_all()  # other people's changes are visible from here

    def _add_match(self, summary, org_id: UUID, invoice: XeroInvoice, sync_job_id: UUID | None) -> None:
        if invoice.source != "bize":
            result = self._reconcile_invoice(org_id, invoice, sync_job_id=sync_job_id)
        else:
            # A biz-e sale with a customer return can't be put back (ReturnedSaleLineError):
            # it keeps its batches, and the rest of the run goes on.
            try:
                with self.db.begin_nested():
                    result = self._reconcile_invoice(org_id, invoice, sync_job_id=sync_job_id)
            except ReturnedSaleLineError:
                result = {"kept_for_return": 1}
        for key, value in result.items():
            summary[key] += value

    # What a ``commit`` run has saved so far, for a caller to report if it stops. None until its first save.
    saved: dict[str, int] | None = None
    _held: set[UUID] | None = None
    # The batches locked by ``lock_batches``: the only ones a sale takes from, or goes back to, until it is done.
    _batches: set[UUID] | None = None
    _ship_from: ShipFrom | None = None
    # Sale lines with credited units, read once for a whole run (credited_sales.py).
    _credited: dict[tuple[str, str], CreditedSale] | None = None

    def _credited_sales(self, org_id: UUID) -> dict[tuple[str, str], CreditedSale]:
        return self._credited if self._credited is not None else credited_sales(self, org_id)

    def lock_sale_lines(self, org_id: UUID, allocation_ids) -> set[UUID]:
        """Lock these sale lines ``FOR UPDATE`` in id order; returns the ids that still exist.

        Every writer of sale lines takes them this way before it moves any stock, then batches
        (by id, in the inventory repository). One order, so no two writers wait on each other.
        """
        ids = sorted(set(allocation_ids))
        if not ids:
            return set()
        return {
            allocation_id
            for (allocation_id,) in self.db.query(SalesFifoAllocation.id)
            .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.id.in_(ids))
            .order_by(SalesFifoAllocation.id)
            .with_for_update()
        }

    def lock_invoice_lines(self, org_id: UUID, lines) -> set[UUID]:
        """Lock all the sale lines of these ``(xero_invoice_id, line_key)`` pairs, in id order.

        Every one of them: a line reassigned while this waited has new sale lines, which are
        locked too before this returns (``lock_sale_lines_stably``)."""
        pairs = set(lines)
        if not pairs:
            return set()

        def current() -> set[UUID]:
            rows = self.db.query(
                SalesFifoAllocation.id, SalesFifoAllocation.xero_invoice_id, SalesFifoAllocation.xero_line_key
            ).filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_({invoice_id for invoice_id, _ in pairs}),
            )
            return {a_id for a_id, inv, key in rows if (inv, key) in pairs}

        return lock_sale_lines_stably(self, org_id, current)

    def _changing_sale_lines(self, org_id: UUID, invoices: list[XeroInvoice]) -> dict[UUID, str]:
        """Work out, without locking, which sale lines reconciliation may undo: ``{sale line: its invoice}``.

        Mirrors ``_reconcile_invoice``: a line's sale lines are undone when its invoice is no
        longer an approved sale, is dated before go-live, or the line no longer matches them.
        Hybrid matches due to confirm themselves are written too, so they are locked with them.
        A sale line that turns up needing change later (written by someone else meanwhile) is
        left for the next sync rather than locked after a batch (``_holds``).
        """
        allocations = (
            self.db.query(
                SalesFifoAllocation.id,
                SalesFifoAllocation.xero_invoice_id,
                SalesFifoAllocation.xero_line_key,
                SalesFifoAllocation.product_mapping_id,
                SalesFifoAllocation.inventory_item_id,
                SalesFifoAllocation.quantity,
                SalesFifoAllocation.tasting_allocation_id,
                SalesFifoAllocation.status,
                SalesFifoAllocation.review_due_at,
                SalesFifoAllocation.units_per_line,
            )
            .filter(SalesFifoAllocation.org_id == org_id)
            .all()
        )
        now = _now()
        changing = {
            a.id
            for a in allocations
            if a.status == "pending_review" and a.review_due_at is not None and a.review_due_at <= now
        }
        by_line: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        for a in allocations:
            by_line[a.xero_invoice_id][a.xero_line_key].append(a)
        allocated = [invoice for invoice in invoices if invoice.xero_invoice_id in by_line]
        if allocated:
            go_live = self._go_live_date(org_id)
            config = self.config_repo.get_for_org(org_id)
            strict = True if config is None else bool(config.strict_mapping)
            mappings = (
                self.db.query(ProductMapping)
                .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
                .all()
            )
            outputs = dict(
                self.db.query(InventoryItem.id, InventoryItem.source_output_id).filter(
                    InventoryItem.org_id == org_id,
                    InventoryItem.id.in_({a.inventory_item_id for a in allocations}),
                )
            )
            rows = (
                self.db.query(XeroInvoiceLineItem)
                .filter(
                    XeroInvoiceLineItem.org_id == org_id,
                    XeroInvoiceLineItem.invoice_id.in_([invoice.id for invoice in allocated]),
                )
                .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
                .all()
            )
            line_items = defaultdict(list)
            for line in rows:
                line_items[line.invoice_id].append(line)
            for invoice in allocated:
                lines_of = by_line[invoice.xero_invoice_id]
                active_sale = _is_active_sale(invoice)
                before_go_live = go_live is not None and invoice.date is not None and invoice.date < go_live
                if not active_sale or before_go_live:
                    changing.update(a.id for group in lines_of.values() for a in group)
                    continue
                for index, line in enumerate(line_items[invoice.id]):
                    existing = lines_of.get((line.xero_line_item_id or f"position:{index + 1}").strip())
                    key = (invoice.xero_invoice_id, (line.xero_line_item_id or f"position:{index + 1}").strip())
                    not_sent = _not_sent(self._credited, key)
                    if existing and not self._line_stands(invoice, line, existing, mappings, strict, outputs, not_sent):
                        changing.update(a.id for a in existing)
        return {a.id: a.xero_invoice_id for a in allocations if a.id in changing}

    def _line_stands(self, invoice, line, existing, mappings, strict, outputs, not_sent: Decimal) -> bool:
        """``_reconcile_invoice``'s verdict on a line with sale lines: True when it leaves them be."""
        if any(a.tasting_allocation_id for a in existing):
            return True
        match = self._find_mapping(line, mappings, strict)
        quantity = _positive_quantity(line.quantity)
        if match is None or quantity is None or match.biz_e_source_output_id is None:
            return True
        same = _same_sale(existing, match, {outputs.get(a.inventory_item_id) for a in existing})
        quantity, size = _line_units(invoice, line, quantity, match, existing, same, not_sent)
        if sum((parse_stored_quantity_to_decimal(a.quantity) for a in existing), Decimal("0")) != quantity:
            # A line whose size was never recorded is held for the owner, not re-matched.
            return _size_unknown(existing, quantity, same)
        if not _same_outputs(existing, match, {outputs.get(a.inventory_item_id) for a in existing}):
            return False
        # Same bottles, but now a sale at another size (or a size never recorded): the sale lines
        # are written (their size, no stock), so they are locked with the rest.
        return not _needs_size(existing, size)

    def _holds(self, allocations) -> bool:
        """Inside a sync: are all these sale lines among those it locked up front? A line that
        isn't waits for the next sync; locking it now, after a batch, could deadlock."""
        return self._held is None or all(a.id in self._held for a in allocations)

    def _products_sold(self, org_id: UUID, invoices) -> dict[tuple[str, str], UUID]:
        """``{(invoice, line): workflow output}`` for each line whose sale takes stock by itself."""
        config = self.config_repo.get_for_org(org_id)
        go_live = self._go_live_date(org_id)
        selling = [
            i for i in invoices if _is_active_sale(i) and not (go_live and i.date is not None and i.date < go_live)
        ]
        if not selling or (config is not None and config.matching_strategy == "manual"):
            return {}
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        lines_of = self._invoice_lines_by_id(org_id, selling)
        sold = {}
        for invoice in selling:
            for index, line in enumerate(lines_of.get(invoice.id, ())):
                match = self._find_mapping(line, mappings, strict)
                if match is not None and match.biz_e_source_output_id is not None:
                    key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                    sold[invoice.xero_invoice_id, key] = match.biz_e_source_output_id
        return sold

    def lock_batches(
        self, org_id: UUID, invoices, *, only: frozenset[str] | None = None, outputs=(), wait: bool = True
    ) -> bool:
        """Lock every batch these sales may put stock back on or take it from, in id order, before any changes.

        The first stock event takes a lock that every other stock writer in the business needs before it can finish.
        Taking a batch after that can deadlock: a move that holds the batch waits for the event lock, and this waits
        for the batch (wb SALE-LINES-LOCK-ONE-BY-ONE). So one call covers all the lines, and all the invoices, of one
        transaction, after their sale lines are locked and before anything is written.

        ``only`` limits it to those lines, ``outputs`` adds products the invoices don't have yet (an edit). False
        only with ``wait=False``, when somebody else holds one of the batches.
        """
        self.db.flush()
        sold = self._products_sold(org_id, invoices)
        sale_lines = self.db.query(
            SalesFifoAllocation.id,
            SalesFifoAllocation.xero_invoice_id,
            SalesFifoAllocation.xero_line_key,
            SalesFifoAllocation.inventory_item_id,
            SalesFifoAllocation.tasting_allocation_id,
        ).filter(
            SalesFifoAllocation.org_id == org_id,
            SalesFifoAllocation.xero_invoice_id.in_({i.xero_invoice_id for i in invoices}),
        )

        def find() -> list[UUID]:
            found, stands = set(), set()
            for sale_line in sale_lines:
                key = (sale_line.xero_invoice_id, sale_line.xero_line_key)
                if sale_line.tasting_allocation_id or not self._holds([sale_line]):
                    stands.add(key)
                elif only is None or key[1] in only:
                    found.add(sale_line.inventory_item_id)
            products = {o for key, o in sold.items() if key not in stands and (only is None or key[1] in only)}
            if products := products.union(outputs):
                found.update(lot_id for (lot_id,) in self.inventory.sellable_lots(org_id, products))
            return sorted(found)

        locked = self.inventory.lock_lots(org_id, find, wait=wait)
        if locked is None:
            return False
        self._batches = {lot.id for lot in locked}
        return True

    def _reconcile_invoice(
        self,
        org_id: UUID,
        invoice: XeroInvoice,
        *,
        sync_job_id: UUID | None = None,
        only: frozenset[str] | None = None,
        chosen: dict[str, UUID] | None = None,
        shipped: dict[str, tuple[UUID, UUID]] | None = None,
    ) -> dict[str, int]:
        """``_match_lines``, once its sale lines and batches are locked. A caller that changes stock of its own first,
        or matches several invoices in one transaction, locks them itself (``lock_batches``)."""
        options = {"sync_job_id": sync_job_id, "only": only, "chosen": chosen, "shipped": shipped}
        if self._batches is not None:
            return self._match_lines(org_id, invoice, **options)
        if self._held is None:

            def current() -> set[UUID]:
                rows = self.db.query(SalesFifoAllocation.id, SalesFifoAllocation.xero_line_key).filter(
                    SalesFifoAllocation.org_id == org_id,
                    SalesFifoAllocation.xero_invoice_id == invoice.xero_invoice_id,
                )
                return {row_id for row_id, key in rows if only is None or key in only}

            lock_sale_lines_stably(self, org_id, current)
        self.lock_batches(org_id, [invoice], only=only)
        try:
            return self._match_lines(org_id, invoice, **options)
        finally:
            self._batches = None

    def _match_lines(
        self,
        org_id: UUID,
        invoice: XeroInvoice,
        *,
        sync_job_id: UUID | None = None,
        only: frozenset[str] | None = None,
        chosen: dict[str, UUID] | None = None,
        shipped: dict[str, tuple[UUID, UUID]] | None = None,
    ) -> dict[str, int]:
        """Match the invoice's lines to batches. With ``only``, just those lines are matched, reversed
        or counted, and every other line's stock stays exactly as it is: a biz-e edit passes the lines
        whose product or quantity it changed, so an edit never moves another line's stock, whatever
        changed around the sale since (go-live, free stock, pack size) (!852 review).

        ``chosen`` is the site a person said each line ships from; ``shipped`` is ``_shipped_from`` for lines
        whose stock the caller has already put back."""
        if invoice.overlap is not None:
            from app.features.crm.services.sale_overlaps import SaleOverlapService

            if SaleOverlapService(self.db).stock_stays(org_id, invoice):
                return {"kept_for_return": 1}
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
        active_sale = _is_active_sale(invoice)
        if not active_sale:
            restored = self._reverse_invoice_allocations(
                org_id, invoice.xero_invoice_id, invoice=invoice, sync_job_id=sync_job_id
            )
            if restored is None:
                return {"deferred": 1}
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
            if restored is None:
                summary["deferred"] = 1
            elif restored:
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
        credited = self._credited_sales(org_id)
        ships = self._ship_from or ShipFrom(self.db, org_id)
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
            # Plan 1.2: a "Case of 6" line takes 6 stock units per quantity, at the size its sale
            # was matched at while Xero's quantity is unchanged (wb XERO-PACK-SIZE-RESYNC).
            outputs = self._lot_outputs(existing)
            same = self._same_sale(existing, match, outputs)
            sale = credited.get((invoice.xero_invoice_id, line_key))
            quantity, size = _line_units(
                invoice, line, quantity, match, existing, same, sale.not_sent if sale else Decimal("0")
            )
            if match.biz_e_source_output_id is None:
                # NAMEID-FIFO: a mapping that names a product but not its workflow output can't
                # say whose stock to take. Never guess by name: the line waits in review (reason
                # "needs_product") until the owner picks the product. Earlier matches stand.
                if not existing:
                    summary["needs_product"] += 1
                continue
            if sale is not None and sale.asks and not existing:
                # Credited before it took any stock: only a person knows whether the goods went out.
                # It waits on Batch matching (wb CRM-MATCH-CREDITED-SALE).
                summary["credited_unanswered"] += 1
                continue
            if quantity <= 0 and not existing:
                summary["never_sent"] += 1
                continue
            if self._matches_existing(existing, match, quantity, outputs):
                if _needs_size(existing, size):
                    # The same bottles at another size (Xero's quantity and the pack size changed
                    # together), or a size never recorded: no stock moves, but the line is now a
                    # sale at this size, so a later size edit leaves it be (Codex on !874).
                    if not self._holds(existing):
                        summary["deferred"] += 1
                        continue
                    _record_size(existing, size)
                    summary["size_recorded"] += 1
                summary["already_allocated"] += 1
                continue
            if existing and invoice.source == "bize" and self._returned_allocation_ids(existing):
                # A customer return already put some of this line back; its batches stand.
                summary["kept_for_return"] += 1
                continue
            if _size_unknown(existing, quantity, same):
                # Sold before sizes were recorded, and its bottles don't agree with the size now:
                # nothing proves which size it sold at, so nothing moves. The matching queue lists
                # it (allocation_mismatch, size_unknown) for the owner to choose its batches.
                summary["size_unknown"] += 1
                continue
            if not self._holds(existing):
                summary["deferred"] += 1
                continue
            # Units a customer already sent back on this line (wb XERO-EDIT-AFTER-RETURN). That
            # return moved them already, and its record points at the sale line it came off, so
            # an edit keeps them there: only the rest of the line is put back and taken again.
            # Counted after reconcile_org locked the line, so a return committed meanwhile is seen.
            returned = self._returned_by_allocation(org_id, existing)
            kept = _kept(existing, returned)
            if self._return_conflict(existing, match, quantity, strategy, returned, outputs):
                # Xero and the returns disagree (fewer sold than came back, or another product
                # now), or the owner picks the batches for the rest of the line (manual). The line
                # keeps its batches and its returns until someone looks: nothing moves. The
                # matching queue lists it as "returned_conflict", whatever the quantities say.
                summary["returned_needs_review"] += 1
                continue
            if strategy == "manual":
                # Plan 1.1: the owner picks the batch for each line (see assign_line).
                # A line already assigned keeps its batches unless its quantity changed.
                if existing and (restored := self._reverse_allocations(existing)):
                    summary["reversed"] += restored
                summary["awaiting_assignment"] += 1
                continue
            before = (shipped or {}).get(line_key) or (self._shipped_from(org_id, existing) if ships.on else None)
            # All or nothing per line: if the new quantity can't be taken, the units just put back
            # go back to the customer's sale line (the savepoint is rolled back), so no other sale
            # can take stock the customer still holds. The sale lines stay locked (taken earlier).
            line_savepoint = self.db.begin_nested()
            if existing:
                self._reverse_allocations(
                    existing,
                    invoice=invoice,
                    contact=contact,
                    sync_job_id=sync_job_id,
                    returned=returned,
                    keep_returned=True,
                )
            # What the line keeps is now part of a sale at this size.
            _record_size(existing, size)
            if quantity == kept:
                # Every unit the line still sells already came back on the sale lines kept.
                self.db.flush()
                line_savepoint.commit()
                summary["allocated"] += 1
                continue
            reference = _line_reference(invoice.xero_invoice_id, line_key)
            site = None
            if ships.on:
                try:
                    site = ships.site((chosen or {}).get(line_key)) or ships.settle(
                        line,
                        self.inventory.final_product_stock_by_site(org_id, match.biz_e_source_output_id),
                        quantity - kept,
                        shipped=_still_ships_from(ships, before, match),
                    )
                except ShipFromError as error:
                    # Which site it ships from isn't settled, so nothing moves: it waits on Batch matching,
                    # which asks (several sites have stock) or says why (the links disagree).
                    line_savepoint.rollback()
                    summary["site_to_choose" if isinstance(error, SeveralSitesError) else "site_unclear"] += 1
                    continue
            try:
                consumed = self.inventory.consume_final_product_fifo(
                    org_id,
                    match.biz_e_source_output_id,
                    quantity - kept,
                    reference=reference,
                    label=match.biz_e_product_name,
                    sale_context={
                        "product_name": match.biz_e_product_name,
                        "action": "sale",
                        "quantity_sold": str(quantity - kept),
                        **({"quantity_already_returned": str(kept)} if kept else {}),
                        "invoice_number": invoice.invoice_number or invoice.xero_invoice_id,
                        "customer_name": contact.name if contact else "Unknown customer",
                        "item_code": line.item_code,
                        "sync_job_id": str(sync_job_id) if sync_job_id else None,
                    },
                    correlation_id=sync_job_id,
                    commit=False,
                    site_id=site.id if site is not None else None,
                    within=self._batches,
                )
            except ValueError as exc:
                # FIFO refuses partial consumption, and counted stock moves in whole units. The
                # line keeps what it had (rolled back above), so a later stock correction/replay
                # can safely retry it in date order.
                line_savepoint.rollback()
                summary["fractional_quantity" if "whole numbers" in str(exc) else "insufficient_stock"] += 1
                continue
            review = strategy == "hybrid" and (match.match_type or "exact") != "exact"
            # A batch the line kept returned units on takes the new units on that same sale line
            # (one sale line per batch per invoice line), so its returns still count against it.
            created = self._onto_kept(org_id, invoice, line_key, match, existing, returned, consumed)
            presold = any(a.presold for a in created)
            _record_size(created, size)
            for allocation in created:
                if strategy == "hybrid" and (review or presold):
                    allocation.status = "pending_review"
                    allocation.review_due_at = _now() + timedelta(days=self._review_days(config))
                self.db.add(allocation)
            self.db.flush()
            line_savepoint.commit()
            summary["allocated"] += 1
            if presold:
                summary["presold"] += 1
        return dict(summary)

    # --- plan 1.1: pre-sales, hybrid review, manual assignment ----------------------------

    def _shipped_from(self, org_id: UUID, allocations) -> tuple[UUID, UUID] | None:
        """The product and site a line's stock came from, when it was all one product from one site."""
        if not allocations:
            return None
        places = {
            (output_id, site_id)
            for output_id, site_id in self.db.query(InventoryItem.source_output_id, InventoryItem.site_id).filter(
                InventoryItem.org_id == org_id, InventoryItem.id.in_({a.inventory_item_id for a in allocations})
            )
        }
        return next(iter(places)) if len(places) == 1 else None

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

    def _onto_kept(self, org_id, invoice, line_key, match, existing, returned, rows) -> list[SalesFifoAllocation]:
        """Sale lines for the units just taken. A batch the line kept returned units on takes them on
        that same sale line (one sale line per batch per invoice line), so its returns still count
        against it; any other batch gets a new one."""
        kept_on = {a.inventory_item_id: a for a in existing if returned.get(a.id)}
        created = []
        for row in rows:
            held = kept_on.get(UUID(row["inventory_item_id"]))
            if held is None:
                created.append(self._new_allocation(org_id, invoice, line_key, match, row))
                continue
            held.quantity = parse_stored_quantity_to_decimal(held.quantity) + Decimal(row["quantity_consumed"])
            created.append(held)
        return created

    def _return_conflict(
        self, existing, match, quantity: Decimal, strategy: str, returned, outputs: dict | None = None
    ) -> str | None:
        """Why an edited line with returns can't be re-matched on its own (wb XERO-EDIT-AFTER-RETURN),
        or None. ``fewer_than_returned``: Xero now sells fewer than came back. ``product_changed``:
        the line sells another product than the one returned. ``pick_batches``: manual matching,
        so the owner picks batches for the units not returned (``assign_line`` keeps the rest)."""
        kept = _kept(existing, returned)
        if not kept:
            return None
        if quantity < kept:
            return "fewer_than_returned"
        if not self._same_product(existing, match, outputs):
            return "product_changed"
        if strategy == "manual":
            return "pick_batches"
        return None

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
        due = query.populate_existing().all()
        due = [a for a in due if self._holds([a])]
        for allocation in due:
            allocation.status = "confirmed"
        if due:
            self.db.flush()
        return len({(a.xero_invoice_id, a.xero_line_key) for a in due})

    def _line_and_match(self, org_id: UUID, invoice_id: str, line_key: str, *, at_outing: bool = False):
        """The sale line, its mapping, and the stock units it takes at which pack size. ``at_outing``: its bottles
        left with a tasting or event, so a credit can't mean they never went out."""
        # populate_existing: a second read after locking must see an edit committed meanwhile.
        invoice = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id == invoice_id)
            .populate_existing()
            .one_or_none()
        )
        if invoice is None:
            raise ValueError("Invoice not found")
        if invoice.overlap is not None:
            raise ValueError("biz-e already has this sale, so this Xero invoice takes no stock")
        if not _is_active_sale(invoice):
            # A draft, void or deleted sale has no stock to take: a batch picked for it would stay
            # consumed when the draft is deleted (cross-review !845).
            raise ValueError("Only an approved or paid sale can be matched to batches")
        lines = (
            self.db.query(XeroInvoiceLineItem)
            .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id == invoice.id)
            .order_by(XeroInvoiceLineItem.created_at.asc(), XeroInvoiceLineItem.id.asc())
            .populate_existing()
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
        existing = self._line_allocations(org_id, invoice_id, line_key)
        same = self._same_sale(existing, match)
        sale = None if at_outing else self._credited_sales(org_id).get((invoice_id, line_key))
        if sale is not None and sale.asks and not existing:
            raise ValueError("Part or all of this sale was credited. Say whether the goods went out first")
        needed, size = _line_units(
            invoice, line, quantity, match, existing, same, sale.not_sent if sale else Decimal("0")
        )
        if needed <= 0:
            raise ValueError("None of this sale went out, so it takes no stock")
        return invoice, line, match, needed, size

    def confirm_line(self, org_id: UUID, invoice_id: str, line_key: str) -> int:
        allocations = self._line_allocations(org_id, invoice_id, line_key)
        for allocation in allocations:
            allocation.status = "confirmed"
            allocation.review_due_at = None
        self.db.flush()
        return len(allocations)

    def confirm_sites(self, org_id: UUID, invoice_id: str, chosen: dict[str, UUID]) -> dict[str, int]:
        """Take each of these waiting lines' stock from the site a person said it ships from: all of them, or none."""
        # Their own sale lines first, before any batch, as every writer of them takes them.
        self.lock_invoice_lines(org_id, {(invoice_id, key) for key in chosen})
        ships = ShipFrom(self.db, org_id)
        if not ships.on:
            raise ValueError("Several sites are switched off, so every sale ships from one place")
        config = self.config_repo.get_for_org(org_id)
        if config is not None and config.matching_strategy == "manual":
            raise ValueError("You choose the batches for each sale, so choose them for this one")
        for line_key, site_id in chosen.items():
            self._line_and_match(org_id, invoice_id, line_key)  # refuses a line there is nothing to match on
            if ships.site(site_id) is None:
                raise ValueError("Choose a site that is in use")
        invoice = self.db.query(XeroInvoice).filter_by(org_id=org_id, xero_invoice_id=invoice_id).one()
        summary = self._reconcile_invoice(org_id, invoice, only=frozenset(chosen), chosen=chosen)
        if summary.get("already_allocated"):
            raise SaleLinesChangedError("This sale has been matched since you opened it. Reload and check it")
        if summary.get("fractional_quantity"):
            raise ValueError("This product is sold in whole units, and this sale isn't. Correct the invoice first")
        if summary.get("allocated", 0) != len(chosen):
            raise ValueError("That site doesn't have enough stock for this sale now. Reload and choose again")
        return summary

    def sites_to_choose(self, org_id: UUID, invoice: XeroInvoice) -> list[dict]:
        """What approving this biz-e draft has to ask: each line that several sites have stock for."""
        ships = ShipFrom(self.db, org_id)
        config = self.config_repo.get_for_org(org_id)
        if not ships.on or (config is not None and config.matching_strategy == "manual"):
            return []
        go_live = self._go_live_date(org_id)
        if go_live is not None and invoice.date is not None and invoice.date < go_live:
            return []
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        strict = True if config is None else bool(config.strict_mapping)
        stock: dict[UUID, dict[UUID, Decimal]] = {}
        out = []
        for index, line in enumerate(self._invoice_lines_by_id(org_id, [invoice])[invoice.id]):
            match, quantity = self._find_mapping(line, mappings, strict), _positive_quantity(line.quantity)
            if match is None or quantity is None or match.biz_e_source_output_id is None:
                continue
            output_id = match.biz_e_source_output_id
            needed, _size = _line_units(invoice, line, quantity, match, [], False)
            if output_id not in stock:
                stock[output_id] = self.inventory.final_product_stock_by_site(org_id, output_id)
            try:
                site = ships.settle(line, stock[output_id], needed)
            except SeveralSitesError as choice:
                out.append(
                    {
                        "line_key": (line.xero_line_item_id or f"position:{index + 1}").strip(),
                        "description": line.description or match.biz_e_product_name,
                        "units": f"{needed.normalize():f}",
                        **choice.as_dict(),
                    }
                )
            except ShipFromError:
                continue  # Batch matching says why
            else:
                _take(stock[output_id], site, needed)
        return out

    def assign_line(
        self, org_id: UUID, invoice_id: str, line_key: str, picks: list[dict], site_id: UUID | None = None
    ) -> list[SalesFifoAllocation]:
        """Put a sale line on the batches the owner chose (replacing any earlier match)."""
        invoice, _line, match, needed, _size = self._line_and_match(org_id, invoice_id, line_key)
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
        total = sum((q for _, q in parsed), Decimal("0"))

        # Its sale lines first, by id, then batches: the order a Xero sync and a return keep, so a
        # reassignment can't hold a batch while it waits on a sale line a sync has locked.
        existing = self._line_allocations(org_id, invoice_id, line_key, lock=True)
        # The owner chose for the quantity read above; a Xero edit that held these sale lines while
        # this waited may have changed it. Read the line again now it can't change, and refuse
        # (retryably) rather than save picks made for another quantity.
        try:
            _invoice, _line, fresh, fresh_needed, size = self._line_and_match(org_id, invoice_id, line_key)
        except ValueError as error:
            raise SaleLinesChangedError(f"This sale changed in Xero meanwhile: {error}") from None
        if fresh.id != match.id or fresh_needed != needed:
            raise SaleLinesChangedError(
                "This sale changed in Xero while you were choosing batches. Reload and choose again"
            )
        if any(a.tasting_allocation_id for a in existing):
            raise ValueError("This line was sold at a tasting or event; its bottles came from that outing's stock")
        # Units a customer already sent back on this line, counted only now the line is locked (wb
        # XERO-EDIT-AFTER-RETURN). They moved when they came back, and their returns point at the
        # sale lines they came off: those sale lines stay, cut to what came back, and the owner
        # picks batches only for the rest. Undoing them whole would put the returned units back a
        # second time when the sale is later voided.
        returned = self._returned_by_allocation(org_id, existing)
        if returned and invoice.source == "bize":
            # A biz-e sale line with a customer return keeps its batches whole (ReturnedSaleLineError),
            # stricter than a Xero line, whose rest can be re-picked below. Refused here, before the
            # count below would ask for picks that _reverse_allocations then refuses anyway.
            raise ReturnedSaleLineError()
        kept = _kept(existing, returned)
        if kept and needed < kept:
            raise ValueError(
                f"{kept.normalize():f} came back from this sale, more than the {needed.normalize():f} the invoice "
                "now sells. Correct the invoice in Xero (or credit it) before choosing batches"
            )
        if kept and not self._same_product(existing, match):
            raise ValueError(
                f"{kept.normalize():f} of this sale came back as another product. Put that product back on the "
                "line in Xero, and sell this one on a line of its own"
            )
        to_pick = needed - kept
        if not parsed and to_pick:
            raise ValueError("Choose at least one batch")
        if total != to_pick:
            if kept:
                raise ValueError(
                    f"{kept.normalize():f} of this sale came back and stay on their batches; choose batches for "
                    f"the other {to_pick.normalize():f} (you chose {total.normalize():f})"
                )
            raise ValueError(f"The batches must add up to {needed.normalize():f}; they add up to {total.normalize():f}")
        # Every batch this puts back on or takes from, before the first one changes (``lock_batches``).
        batches = {a.inventory_item_id for a in existing}.union(item_id for item_id, _qty in parsed)
        ours = {lot.id for lot in self.inventory.lock_lots(org_id, lambda: sorted(batches))}
        if any(item_id not in ours for item_id, _qty in parsed):
            raise ValueError("That batch isn't a finished product in this organisation")
        if existing:
            self._reverse_allocations(existing, returned=returned, keep_returned=True)
        reference = _line_reference(invoice_id, line_key)
        ships = ShipFrom(self.db, org_id)
        lot_sites: dict[UUID, UUID] = {}
        if site_id is None and parsed and ships.on:
            # Choosing a batch says which site it leaves from, so a sale can take from several.
            ships.linked(_line)
            lot_sites = dict(
                self.db.query(InventoryItem.id, InventoryItem.site_id).filter(
                    InventoryItem.org_id == org_id, InventoryItem.id.in_([item_id for item_id, _qty in parsed])
                )
            )
        rows = []
        for item_id, qty in parsed:
            row = self.inventory.consume_final_product_lot(
                org_id, item_id, qty, reference=reference, commit=False, site_id=site_id or lot_sites.get(item_id)
            )
            # The batch must be the mapped product by identity (the output it was made from), never
            # a same-named batch of another workflow. The caller rolls back on refusal.
            item = _own_row(self.db, InventoryItem, org_id, item_id)
            if item is None or item.source_output_id != match.biz_e_source_output_id:
                raise ValueError(f"That batch isn't {match.biz_e_product_name}")
            rows.append(row)
        created = self._onto_kept(org_id, invoice, line_key, match, existing, returned, rows)
        # ``size`` is what ``needed`` was worked out at (wb XERO-PACK-SIZE-RESYNC).
        for allocation in dict.fromkeys([*created, *(a for a in existing if returned.get(a.id))]):
            # The owner chose these batches: nothing left to review.
            allocation.status = "confirmed"
            allocation.review_due_at = None
            allocation.units_per_line = size
            self.db.add(allocation)
        self.db.flush()
        return created

    def lot_candidates(
        self,
        org_id: UUID,
        source_output_id: UUID,
        site_id: UUID | None = None,
        *,
        invoice_id: str | None = None,
        line_key: str | None = None,
    ) -> list[dict]:
        """Batches made from workflow output ``source_output_id`` in stock, oldest first, for the
        owner to pick from. By identity, never by name (wb NAMEID-FIFO).

        For one sale line (``invoice_id`` + ``line_key``), a batch also offers the units that line
        holds and the customer hasn't returned: choosing its batches frees them first
        (``assign_line``), so a batch the line used up is still a choice."""
        from app.core.db.site_operations import resolve_site

        ships = ShipFrom(self.db, org_id)
        prefer = line = None
        if site_id is None and invoice_id and line_key and ships.on:
            _invoice, line, _match, needed, _size = self._line_and_match(org_id, invoice_id, line_key)
            prefer = ships.linked(line)
        else:
            site_id = resolve_site(self.db, org_id, site_id)
        freed: dict[UUID, Decimal] = defaultdict(Decimal)
        came_back = Decimal("0")
        if invoice_id and line_key:
            existing = [
                a for a in self._line_allocations(org_id, invoice_id, line_key) if a.tasting_allocation_id is None
            ]
            returned = self._returned_by_allocation(org_id, existing)
            came_back = _kept(existing, returned)
            for a in existing:
                sold = parse_stored_quantity_to_decimal(a.quantity)
                left = sold - min(returned.get(a.id, Decimal("0")), sold)
                if left > 0:
                    freed[a.inventory_item_id] += left
        in_stock = InventoryItem.quantity > 0
        if freed:
            in_stock = or_(in_stock, InventoryItem.id.in_(list(freed)))
        items = self.db.query(InventoryItem).filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_output_id == source_output_id,
            InventoryItem.inventory_type == "final_product",
            producer_goods_predicate(),
            in_stock,
            InventoryItem.id.not_in(held_lot_ids_subquery(org_id)),
        )
        if site_id is not None:
            items = items.filter(InventoryItem.site_id == site_id)
        elif line is not None:
            items = items.filter(InventoryItem.site_id.in_([site.id for site in ships.in_use]))
        items = items.all()
        if line is not None:
            at_prefer = [i for i in items if prefer is not None and i.site_id == prefer.id]
            held = sum((Decimal(str(i.quantity)) + freed[i.id] for i in at_prefer), Decimal("0"))
            if held >= needed - came_back:
                items = at_prefer or items  # the linked site has enough, so only its batches are offered
        several = line is not None and len({i.site_id for i in items}) > 1
        first = prefer or ships.main if line is not None else None
        rows = []
        for i in items:
            made = _made_on(self.db, i)
            from_sale = freed[i.id]
            rows.append(
                {
                    "inventory_item_id": str(i.id),
                    "batch": i.supplier_batch_number or (i.extra_data or {}).get("batch_number"),
                    "available": f"{(Decimal(str(i.quantity)) + from_sale).normalize():f}",
                    "available_from_sale": f"{from_sale.normalize():f}",
                    "unit": i.unit,
                    "counted": is_count_unit(i.unit),
                    "made_on": made.isoformat() if made else None,
                    **({"site_name": ships.site(i.site_id).name} if several else {}),
                }
            )
        # One site's batches together, the likeliest site first, so "oldest first" doesn't mix sites for nothing.
        order = {str(i.id): (i.site_id != first.id, str(i.site_id)) if several and first else () for i in items}
        return sorted(rows, key=lambda r: (order[r["inventory_item_id"]], r["made_on"] or "9999", r["batch"] or ""))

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
        came_back = self._returned_by_allocation(org_id, pending)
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
                    "returned": "0",
                    "batches": [],
                },
            )
            if came_back.get(a.id):
                # Units back from the customer stay on their batch; a re-pick chooses the rest.
                entry["returned"] = f"{(Decimal(entry['returned']) + _kept([a], came_back)).normalize():f}"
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
        credited = self._credited_sales(org_id)
        to_assign = self._lines_to_assign(org_id, limit, credited) if strategy == "manual" else []
        unmatched = self._unmatched_sales_lines(org_id, limit, credited)
        answered = self._answered_credits(org_id, limit, credited)
        # Labels say which product is which when two share a name ("Workflow – Output").
        from app.core.services.product_identity import NEEDS_PRODUCT_MESSAGE, product_outputs

        products = product_outputs(self.db, org_id)
        labels = {p["source_output_id"]: p["label"] for p in products}
        for row in [*to_assign, *unmatched, *answered]:
            row["product_label"] = labels.get(row.get("source_output_id") or "", row.get("product_name"))
            if row.get("reason") == "needs_product":
                row["message"] = NEEDS_PRODUCT_MESSAGE
        for row in unmatched:
            row["status_label"] = waiting_words.status(row)
        for entry in grouped.values():
            entry["product_label"] = labels.get(entry.get("source_output_id") or "", entry["product_name"])
        return {
            "mode": strategy,
            "pending_review": list(grouped.values()),
            "to_assign": to_assign,
            "unmatched": unmatched,
            "answered_credits": answered,
            "products": [{"source_output_id": p["source_output_id"], "label": p["label"]} for p in products],
        }

    def _unmatched_sales_lines(
        self, org_id: UUID, limit: int, credited: dict[tuple[str, str], CreditedSale] | None = None
    ) -> list[dict]:
        """Return active post-go-live sale lines that have no mapping or enough stock."""
        credited = self._credited_sales(org_id) if credited is None else credited
        go_live = self._go_live_date(org_id)
        config = self.config_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        strategy = (config.matching_strategy if config is not None else "fifo") or "fifo"
        every_mapping = self.db.query(ProductMapping).filter(ProductMapping.org_id == org_id).all()
        mappings = [m for m in every_mapping if m.is_active]
        turned_off = [m for m in every_mapping if not m.is_active]
        allocated: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        allocation_rows: dict[tuple[str, str], list] = defaultdict(list)
        # What each sold lot was made as, read with the sale lines: a query per line never stops growing.
        outputs: dict[UUID, UUID | None] = {}
        for row in (
            self.db.query(
                SalesFifoAllocation.id,
                SalesFifoAllocation.xero_invoice_id,
                SalesFifoAllocation.xero_line_key,
                SalesFifoAllocation.quantity,
                SalesFifoAllocation.org_id,
                SalesFifoAllocation.inventory_item_id,
                SalesFifoAllocation.product_mapping_id,
                SalesFifoAllocation.units_per_line,
                InventoryItem.source_output_id,
                InventoryItem.site_id,
            )
            .outerjoin(
                InventoryItem,
                and_(InventoryItem.id == SalesFifoAllocation.inventory_item_id, InventoryItem.org_id == org_id),
            )
            .filter(SalesFifoAllocation.org_id == org_id)
            .all()
        ):
            outputs[row.inventory_item_id] = row.source_output_id
            allocated[(row.xero_invoice_id, row.xero_line_key)] += Decimal(str(row.quantity))
            allocation_rows[(row.xero_invoice_id, row.xero_line_key)].append(row)
        invoices = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id)
            .order_by(XeroInvoice.date.asc().nulls_last(), XeroInvoice.created_at.asc())
            .all()
        )
        lines_by_invoice = self._invoice_lines_by_id(org_id, invoices)
        with_returns, returned = self._lines_with_returns(org_id)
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
                    producer_goods_predicate(),
                    physical_stock_predicate(),
                    InventoryItem.id.not_in(held_lot_ids_subquery(org_id)),
                )
                .all()
            )
            for item in stock_items:
                stock_items_by_output[item.source_output_id].append(item)
        ships = ShipFrom(self.db, org_id)
        # What each site (None while there is one place) can still ship of each product.
        stock_by_output: dict[UUID, dict[UUID | None, Decimal]] = {}

        def stock_of(output_id: UUID) -> dict[UUID | None, Decimal]:
            if output_id not in stock_by_output:
                held: dict[UUID | None, Decimal] = defaultdict(Decimal)
                for item in stock_items_by_output.get(output_id, []):
                    item_quantity = parse_stored_quantity_to_decimal(item.quantity)
                    if is_count_unit(item.unit):
                        item_quantity = item_quantity.to_integral_value(rounding=ROUND_FLOOR)
                    held[item.site_id if ships.on else None] += item_quantity
                stock_by_output[output_id] = held
            return stock_by_output[output_id]

        rows = []
        for invoice in invoices:
            if not _is_active_sale(invoice):
                continue
            if go_live is not None and invoice.date is not None and invoice.date < go_live:
                continue
            lines = lines_by_invoice.get(invoice.id, [])
            for index, line in enumerate(lines):
                line_key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                match = self._find_mapping(line, mappings, strict)
                quantity = _positive_quantity(line.quantity)
                existing = allocated.get((invoice.xero_invoice_id, line_key))
                sale = credited.get((invoice.xero_invoice_id, line_key))
                not_sent = _not_sent(credited, (invoice.xero_invoice_id, line_key))
                conflict = self._returned_conflict_row(
                    invoice,
                    line,
                    with_returns.get((invoice.xero_invoice_id, line_key)),
                    returned,
                    match,
                    quantity,
                    strategy,
                    outputs,
                    not_sent,
                )
                if conflict is not None:
                    # Held by the sync (wb XERO-EDIT-AFTER-RETURN): listed by what is wrong, not by
                    # whether the quantities happen to agree (a product swap keeps the same count).
                    rows.append(
                        {
                            "invoice_id": invoice.xero_invoice_id,
                            "line_key": line_key,
                            "invoice_number": invoice.invoice_number,
                            "invoice_date": invoice.date.isoformat() if invoice.date else None,
                            "description": line.description,
                            "item_code": line.item_code,
                            "product_name": match.biz_e_product_name,
                            **_product_ref(match),
                            "available": f"{(existing or Decimal('0')).normalize():f}",
                            "reason": "returned_conflict",
                            **conflict,
                        }
                    )
                    if len(rows) >= limit:
                        return rows
                    continue
                if existing is not None:
                    # Removing a mapping does not undo historical allocations, but an
                    # allocation for only part of an otherwise valid line is a gap.
                    if match is None or quantity is None:
                        continue
                    sold = allocation_rows[(invoice.xero_invoice_id, line_key)]
                    same = self._same_sale(sold, match, outputs)
                    needed, _size = _line_units(invoice, line, quantity, match, sold, same, not_sent)
                    if existing == needed:
                        continue
                    ask = {}
                    if ships.on and strategy != "manual" and not _size_unknown(sold, needed, same):
                        # Putting back what it holds is part of matching it again.
                        came_back = _kept(sold, returned)
                        held = defaultdict(Decimal, stock_of(match.biz_e_source_output_id))
                        for a in sold:
                            held[a.site_id] += Decimal(str(a.quantity)) - _kept([a], returned)
                        places = {(a.source_output_id, a.site_id) for a in sold}
                        before = next(iter(places)) if len(places) == 1 else None
                        try:
                            ships.settle(
                                line, held, needed - came_back, shipped=_still_ships_from(ships, before, match)
                            )
                        except SeveralSitesError as choice:
                            ask = {**choice.as_dict(), "reason": "choose_site"}
                        except ShipFromError as error:
                            ask = {"reason": "site_unclear", "message": str(error)}
                    rows.append(
                        {
                            "invoice_id": invoice.xero_invoice_id,
                            "line_key": line_key,
                            "invoice_number": invoice.invoice_number,
                            "invoice_date": invoice.date.isoformat() if invoice.date else None,
                            "description": line.description,
                            "item_code": line.item_code,
                            "product_name": match.biz_e_product_name,
                            "quantity": f"{needed.normalize():f}",
                            "available": f"{existing.normalize():f}",
                            "reason": "allocation_mismatch",
                            "size_unknown": _size_unknown(sold, needed, same),
                            **ask,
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
                why: dict = {}
                product_name = None
                needed = quantity
                available = Decimal("0")
                if match is not None and match.biz_e_source_output_id is None:
                    product_name = match.biz_e_product_name
                    needed, _size = _line_units(invoice, line, quantity, match, [], False)
                    reason = "needs_product"
                elif match is not None:
                    product_name = match.biz_e_product_name
                    needed, _size = _line_units(invoice, line, quantity, match, [], False, not_sent)
                    if needed <= 0:
                        continue  # credited, and none of it went out: it takes no stock
                    if sale is not None and sale.asks:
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
                                "credited": f"{sale.credited.normalize():f}",
                                "reason": "credited",
                            }
                        )
                        if len(rows) >= limit:
                            return rows
                        continue
                    # Only the stock at the site this sale ships from counts, as FIFO takes it.
                    stock = stock_of(match.biz_e_source_output_id)
                    site, ask, linked = None, None, None
                    try:
                        linked = ships.linked(line) if ships.on else None
                        site = ships.settle(line, stock, needed)
                    except SeveralSitesError as choice:
                        ask = choice
                    except ShipFromError as error:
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
                                "available": "0",
                                "reason": "site_unclear",
                                "message": str(error),
                            }
                        )
                        if len(rows) >= limit:
                            return rows
                        continue
                    usable = [stock[place.id] for place in ships.in_use if stock.get(place.id, 0) > 0]
                    if ask is not None:
                        available = sum(usable, Decimal("0"))
                    elif site is not None and (linked is not None or len(usable) < 2 or stock[site.id] >= needed):
                        why, available = {"site_name": site.name}, stock.get(site.id, Decimal("0"))
                    else:  # one place, or several sites that are short even together
                        available = sum(usable, Decimal("0")) if ships.on else stock[None]
                    if not available.is_finite() or not needed.is_finite():
                        continue
                    if ask is not None:
                        reason = "awaiting_assignment" if strategy == "manual" else "choose_site"
                        why = {} if strategy == "manual" else ask.as_dict()
                    elif available >= needed:
                        # Earlier unallocated invoice lines would consume this stock
                        # first during replay. Reserve it before assessing later lines.
                        _take(stock, site, needed)
                        reason = "awaiting_assignment" if strategy == "manual" else "awaiting_replay"
                    else:
                        reason = "no_stock"
                else:
                    why = why_unmatched(
                        line, is_bize=_is_bize_line(line), active=mappings, off=turned_off, strict=strict
                    )
                    reason = why["reason"]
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
                        **{
                            key: why[key]
                            for key in ("message", "site_name", "sites", "suggested_site_id")
                            if why.get(key)
                        },
                    }
                )
                if len(rows) >= limit:
                    return rows
        return rows

    def sales_without_stock(self, org_id: UUID, *, since: date) -> list[dict]:
        """Lines of approved sales dated on or after ``since`` and the go-live date that sell a known product
        and have taken no stock yet, whether or not there is any: what the planner still has to make sure
        of. Units credited since are taken off, unless somebody said they went out (``credited_sales``). Nothing
        until a go-live date is set: before that, old sales can't be told from new orders. One dict per line:
        ``line`` (its stable key),
        ``invoice_id``, ``source_output_id``, ``units``, ``sold_on`` and the invoice's ``contact_id`` and
        ``xero_contact_id``."""
        go_live = self._go_live_date(org_id)
        if go_live is None:
            return []
        config = self.config_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        if not mappings:
            return []
        rows = (
            self.db.query(XeroInvoice)
            .filter(
                XeroInvoice.org_id == org_id,
                XeroInvoice.invoice_type == _SALE_INVOICE_TYPE,
                XeroInvoice.date >= max(since, go_live),
            )
            .all()
        )
        invoices = [invoice for invoice in rows if _is_active_sale(invoice)]
        if not invoices:
            return []
        matched = {
            (row.xero_invoice_id, row.xero_line_key)
            for row in self.db.query(SalesFifoAllocation.xero_invoice_id, SalesFifoAllocation.xero_line_key)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_([invoice.xero_invoice_id for invoice in invoices]),
            )
            .all()
        }
        lines_by_invoice = self._invoice_lines_by_id(org_id, invoices)
        credited = self._credited_sales(org_id)
        out = []
        for invoice in invoices:
            for index, line in enumerate(lines_by_invoice[invoice.id]):
                line_key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                quantity = _positive_quantity(line.quantity)
                if (invoice.xero_invoice_id, line_key) in matched or quantity is None:
                    continue
                match = self._find_mapping(line, mappings, strict)
                if match is None or match.biz_e_source_output_id is None:
                    continue
                units, _size = _line_units(invoice, line, quantity, match, [], False)
                sale = credited.get((invoice.xero_invoice_id, line_key))
                if sale is not None:
                    # Until somebody says, a credited customer isn't owed the goods.
                    units -= sale.credited if sale.asks else sale.not_sent
                if units <= 0:
                    continue
                out.append(
                    {
                        "line": f"{invoice.id}:{line_key}",
                        "invoice_id": invoice.id,
                        "xero_invoice_id": invoice.xero_invoice_id,
                        "contact_id": invoice.contact_id,
                        "xero_contact_id": invoice.xero_contact_id,
                        "source_output_id": match.biz_e_source_output_id,
                        "units": units,
                        "sold_on": invoice.date,
                    }
                )
        return out

    def credited_candidates(self, org_id: UUID, invoice_keys: set[str], answers) -> tuple[list[dict], set]:
        """The lines of these approved sales a credit may be about: ``(lines, keys of those with stock taken)``.
        Each has its ``key``, ``source_output_id``, ``units`` sold and ``sold_on``. A line that has taken stock is
        left out unless there is an answer about it: a credit never undoes a match."""
        invoices = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id.in_(invoice_keys))
            .all()
        )
        go_live = self._go_live_date(org_id)
        invoices = [
            i for i in invoices if _is_active_sale(i) and not (go_live is not None and i.date and i.date < go_live)
        ]
        if not invoices:
            return [], set()
        config = self.config_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .all()
        )
        taken: dict[tuple[str, str], list] = defaultdict(list)
        for a in (
            self.db.query(SalesFifoAllocation)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_([i.xero_invoice_id for i in invoices]),
            )
            .all()
        ):
            taken[(a.xero_invoice_id, a.xero_line_key)].append(a)
        outputs = self._lot_outputs([a for rows in taken.values() for a in rows])
        lines_by_invoice = self._invoice_lines_by_id(org_id, invoices)
        out = []
        for invoice in invoices:
            for index, line in enumerate(lines_by_invoice[invoice.id]):
                key = (invoice.xero_invoice_id, (line.xero_line_item_id or f"position:{index + 1}").strip())
                existing, answer = taken.get(key, []), answers.get(key)
                quantity = _positive_quantity(line.quantity)
                match = self._find_mapping(line, mappings, strict)
                if (existing and answer is None) or quantity is None or match is None:
                    continue
                if match.biz_e_source_output_id is None:
                    continue
                not_sent = Decimal(answer.units_not_sent) if existing else Decimal("0")
                same = self._same_sale(existing, match, outputs)
                _needed, size = _line_units(invoice, line, quantity, match, existing, same, not_sent)
                out.append(
                    {
                        "key": key,
                        "source_output_id": match.biz_e_source_output_id,
                        "units": quantity * size,
                        "sold_on": invoice.date,
                    }
                )
        return out, set(taken)

    def answer_credited(self, org_id: UUID, invoice_id: str, line_key: str, *, went_out: bool, user_id) -> dict:
        """Record whether a credited sale's goods went out, and match the line accordingly. Can be answered again."""
        key = (invoice_id, line_key)
        # The line's own sale lines first, before any batch, as every writer of them takes them.
        self._line_allocations(org_id, invoice_id, line_key, lock=True)
        sale = credited_sales(self, org_id).get(key)
        if sale is None or not (sale.asks or sale.answered):
            raise ValueError("This sale has no credit to ask about now. Reload and check it again")
        save_answer(self.db, org_id, key, sale, went_out=went_out, user_id=user_id)
        invoice = self.db.query(XeroInvoice).filter_by(org_id=org_id, xero_invoice_id=invoice_id).one()
        summary = self._reconcile_invoice(org_id, invoice, only=frozenset({line_key}))
        # "They never left" takes no stock, so no event says this sale has stopped waiting.
        from app.features.compliance_checks.system_findings_cache import invalidate

        invalidate(self.db, org_id)
        return summary

    def _answered_credits(self, org_id: UUID, limit: int, credited: dict[tuple[str, str], CreditedSale]) -> list[dict]:
        """The credited sales somebody has answered about, newest first, so an answer can be changed."""
        answered = {key: sale for key, sale in credited.items() if sale.answered}
        if not answered:
            return []
        invoices = (
            self.db.query(XeroInvoice)
            .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id.in_({key[0] for key in answered}))
            .order_by(XeroInvoice.date.desc().nulls_last(), XeroInvoice.id)
            .all()
        )
        lines_by_invoice = self._invoice_lines_by_id(org_id, invoices)
        out = []
        for invoice in invoices:
            for index, line in enumerate(lines_by_invoice[invoice.id]):
                line_key = (line.xero_line_item_id or f"position:{index + 1}").strip()
                sale = answered.get((invoice.xero_invoice_id, line_key))
                if sale is None:
                    continue
                out.append(
                    {
                        "invoice_id": invoice.xero_invoice_id,
                        "line_key": line_key,
                        "invoice_number": invoice.invoice_number,
                        "invoice_date": invoice.date.isoformat() if invoice.date else None,
                        "description": line.description,
                        "item_code": line.item_code,
                        "quantity": f"{sale.sold.normalize():f}",
                        "credited": f"{sale.credited.normalize():f}",
                        "not_sent": f"{sale.not_sent.normalize():f}",
                    }
                )
        return out[:limit]

    def _lines_with_returns(self, org_id: UUID):
        """Sale lines of every invoice line a customer has sent anything back on, by line, and what
        came back on each sale line. Lines sold at an outing are left out: never re-matched."""
        from app.features.crm.models.sales_return import SalesReturn

        returned_on = (
            self.db.query(SalesFifoAllocation.xero_invoice_id, SalesFifoAllocation.xero_line_key)
            .join(
                SalesReturn,
                (SalesReturn.org_id == SalesFifoAllocation.org_id)
                & (SalesReturn.allocation_id == SalesFifoAllocation.id),
            )
            .filter(SalesFifoAllocation.org_id == org_id)
            .distinct()
            .all()
        )
        pairs = set(returned_on)
        if not pairs:
            return {}, {}
        rows = (
            self.db.query(SalesFifoAllocation)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_({invoice_id for invoice_id, _ in pairs}),
            )
            .all()
        )
        by_line: dict[tuple[str, str], list[SalesFifoAllocation]] = defaultdict(list)
        for a in rows:
            if (a.xero_invoice_id, a.xero_line_key) in pairs:
                by_line[(a.xero_invoice_id, a.xero_line_key)].append(a)
        by_line = {k: v for k, v in by_line.items() if not any(a.tasting_allocation_id for a in v)}
        returned = self._returned_by_allocation(org_id, [a for group in by_line.values() for a in group])
        return by_line, returned

    def _returned_conflict_row(
        self, invoice, line, existing, returned, match, quantity, strategy, outputs: dict, not_sent: Decimal
    ) -> dict | None:
        """The matching-queue fields for a line the sync holds because of its returns, or None."""
        if not existing or match is None or quantity is None or match.biz_e_source_output_id is None:
            return None
        same = self._same_sale(existing, match, outputs)
        needed, _size = _line_units(invoice, line, quantity, match, existing, same, not_sent)
        if self._matches_existing(existing, match, needed, outputs):
            return None
        kind = self._return_conflict(existing, match, needed, strategy, returned, outputs)
        if kind is None:
            return None
        kept = _kept(existing, returned)
        was = existing[0].product_name
        k, n = f"{kept.normalize():f}", f"{needed.normalize():f}"
        if kind == "fewer_than_returned":
            message = (
                f"{k} came back before Xero cut this sale to {n}. Nothing has moved: correct the invoice "
                "in Xero (or credit it), then re-run matching."
            )
        elif kind == "product_changed":
            message = (
                f"{k} came back as {was} before Xero changed this line to {match.biz_e_product_name}. "
                f"Nothing has moved: put {was} back on this line in Xero and sell "
                f"{match.biz_e_product_name} on a line of its own."
            )
        else:
            message = f"{k} of this sale came back and stay on their batches; choose batches for the other {(needed - kept).normalize():f}."
        return {
            "conflict": kind,
            "quantity": n,
            "returned": k,
            "to_pick": f"{max(needed - kept, Decimal('0')).normalize():f}",
            "message": message,
        }

    def _lines_to_assign(self, org_id: UUID, limit: int, credited: dict[tuple[str, str], CreditedSale]) -> list[dict]:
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
            if not _is_active_sale(inv):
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
                sale = credited.get((inv.xero_invoice_id, key))
                needed, _size = _line_units(
                    inv, line, quantity, match, [], False, sale.not_sent if sale else Decimal("0")
                )
                if needed <= 0 or (sale is not None and sale.asks):
                    continue  # credited: nothing to pick, or somebody has to say first ("unmatched" lists it)
                out.append(
                    {
                        "invoice_id": inv.xero_invoice_id,
                        "line_key": key,
                        "invoice_number": inv.invoice_number,
                        "invoice_date": inv.date.isoformat() if inv.date else None,
                        "description": line.description,
                        "product_name": match.biz_e_product_name,
                        **_product_ref(match),
                        "quantity": f"{needed.normalize():f}",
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

    def _line_allocations(
        self, org_id: UUID, invoice_id: str, line_key: str, *, lock: bool = False
    ) -> list[SalesFifoAllocation]:
        """The line's sale lines, oldest first. ``lock`` takes them ``FOR UPDATE`` in id order, as
        a writer must before it moves stock (sale lines by id, then batches), and refuses with
        ``SaleLinesChangedError`` if the rows read afterwards include one it didn't lock."""
        query = self.db.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.org_id == org_id,
            SalesFifoAllocation.xero_invoice_id == invoice_id,
            SalesFifoAllocation.xero_line_key == line_key,
        )
        held = self.lock_invoice_lines(org_id, [(invoice_id, line_key)]) if lock else None
        rows = query.populate_existing().all()
        if held is not None:
            require_held(rows, held)
        return sorted(rows, key=lambda a: (a.created_at, a.id))

    def _matches_existing(
        self,
        existing: list[SalesFifoAllocation],
        mapping: ProductMapping,
        quantity: Decimal,
        outputs: dict | None = None,
    ) -> bool:
        """The line's batches still answer this mapping: same mapping, same product by identity
        (the lots were made from the mapping's workflow output), same quantity. Re-pointing a
        mapping at another output re-matches the line; renaming a product does not. A lot with
        no output id (stock from before outputs were linked) can't be told apart, so a match
        already made on it stands rather than being undone on a guess."""
        if not existing:
            return False
        if sum((parse_stored_quantity_to_decimal(row.quantity) for row in existing), Decimal("0")) != quantity:
            return False
        return self._same_product(existing, mapping, outputs)

    def _same_sale(self, existing, mapping: ProductMapping, outputs: dict | None = None) -> bool:
        """``_same_sale`` below, reading the lots only when these sale lines name another mapping."""
        if all(a.product_mapping_id == mapping.id for a in existing):
            return True
        return self._same_product(existing, mapping, outputs)

    def _same_product(self, existing, mapping: ProductMapping, outputs: dict | None = None) -> bool:
        """These sale lines were made from this mapping's workflow output, under this mapping (or
        from a lot with no output id, which can't be told apart) or another one for the same
        product: replacing a rule with one that says the same leaves past sales on their batches.
        ``outputs`` is ``_lot_outputs`` where the caller has it: pass it when checking many lines."""
        if outputs is None:
            outputs = self._lot_outputs(existing)
        lots = {a.inventory_item_id for a in existing}
        return _same_outputs(existing, mapping, {outputs[lot] for lot in lots if lot in outputs})

    def _lot_outputs(self, existing) -> dict[UUID, UUID | None]:
        """The workflow output each of these sale lines' lots was made as."""
        if not existing:
            return {}
        return dict(
            self.db.query(InventoryItem.id, InventoryItem.source_output_id)
            .filter(
                InventoryItem.org_id == existing[0].org_id,
                InventoryItem.id.in_({a.inventory_item_id for a in existing}),
            )
            .all()
        )

    def _reverse_invoice_allocations(
        self,
        org_id: UUID,
        invoice_id: str,
        *,
        invoice: XeroInvoice | None = None,
        sync_job_id: UUID | None = None,
    ) -> int | None:
        """Undo the invoice's sale lines; None when one wasn't locked up front (next sync's job).

        Locked by reconcile_org before any stock moved, as record_return locks the sale line it
        returns against: a return being recorded either commits before the count below, or finds
        the line gone after. Outside a sync they are locked here, in id order, first.
        """
        query = self.db.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == invoice_id
        )
        if self._held is None:
            query = query.order_by(SalesFifoAllocation.id).with_for_update()
        allocations = query.populate_existing().all()
        if not self._holds(allocations):
            return None
        allocations.sort(key=lambda a: (a.created_at, a.id), reverse=True)
        return self._reverse_allocations(
            allocations,
            invoice=invoice,
            sync_job_id=sync_job_id,
            returned=self._returned_by_allocation(org_id, allocations),
        )

    def _returned_by_allocation(self, org_id: UUID, allocations: list[SalesFifoAllocation]) -> dict[UUID, Decimal]:
        """Units a customer already sent back against each sale line (wb XERO-VOID-AFTER-RETURN).

        Whatever its condition, a return already moved those units (back into the batch, into a
        held lot, or onto the wastage register), so undoing the sale must not put them back again.
        """
        from app.features.crm.models.sales_return import SalesReturn

        if not allocations:
            return {}
        rows = (
            self.db.query(SalesReturn.allocation_id, func.sum(SalesReturn.quantity))
            .filter(SalesReturn.org_id == org_id, SalesReturn.allocation_id.in_([a.id for a in allocations]))
            .group_by(SalesReturn.allocation_id)
        )
        return {allocation_id: parse_stored_quantity_to_decimal(total) for allocation_id, total in rows}

    def _reverse_allocations(
        self,
        allocations: list[SalesFifoAllocation],
        *,
        invoice: XeroInvoice | None = None,
        contact: XeroContact | None = None,
        sync_job_id: UUID | None = None,
        returned: dict[UUID, Decimal] | None = None,
        keep_returned: bool = False,
    ) -> int:
        """Undo these sale lines, putting back only what the customer still holds (``returned``
        counts what came back on each). ``keep_returned`` keeps a sale line with returns, cut to
        the units that came back, so its returns still point at it (an edited line); otherwise
        it goes (a void)."""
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
            # The boundary every biz-e path reaches (batch reassignment, edit, void, re-matching):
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
            # Only what the customer still has comes back: units already returned moved then.
            sold = parse_stored_quantity_to_decimal(allocation.quantity)
            came_back = min((returned or {}).get(allocation.id, Decimal("0")), sold)
            restore = sold - came_back
            if keep_returned and came_back > 0:
                allocation.quantity = came_back
            if restore <= 0:
                if not (keep_returned and came_back > 0):
                    self.db.delete(allocation)
                continue
            self.inventory.reverse_final_product_fifo_consumption(
                allocation.org_id,
                allocation.inventory_item_id,
                restore,
                reference=_line_reference(allocation.xero_invoice_id, allocation.xero_line_key),
                sale_context={
                    "product_name": allocation.product_name,
                    "action": "reversal",
                    "quantity_sold": str(sold),
                    **({"quantity_already_returned": str(came_back)} if came_back else {}),
                    "invoice_number": (invoice.invoice_number or invoice.xero_invoice_id) if invoice else "",
                    "customer_name": contact.name if contact else "Unknown customer",
                    "sync_job_id": str(sync_job_id) if sync_job_id else None,
                },
                correlation_id=sync_job_id,
                commit=False,
            )
            if not (keep_returned and came_back > 0):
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
        # A biz-e line names its product (spec sales_without_xero): that mapping, while it is
        # active, and never a text rule. A line whose product was turned off waits unmatched, and a
        # free-text biz-e line (no product) is revenue only: never matched by its words.
        picked = getattr(line, "product_mapping_id", None)
        if picked is not None:
            return next((mapping for mapping in mappings if str(mapping.id) == str(picked)), None)
        if _is_bize_line(line):
            return None
        return agreed(text_matches(line, mappings, strict))


def _is_active_sale(invoice: XeroInvoice) -> bool:
    """An approved or paid sale that takes stock. A Xero invoice held because biz-e has the same sale
    (sale_overlaps.py) isn't one: the biz-e invoice took the stock."""
    return (
        (invoice.invoice_type or "").upper() == _SALE_INVOICE_TYPE
        and (invoice.status or "").upper() in _SALE_STATUSES
        and invoice.overlap is None
    )


def _is_bize_line(line) -> bool:
    """A line of an invoice issued in biz-e: its source says so (report rows carry it), or its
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


def _same_outputs(existing, mapping: ProductMapping, outputs: set) -> bool:
    """``outputs`` (of the lots these sale lines took) are this mapping's product. A lot with no
    output id counts only under the mapping it was matched by."""
    if any(a.product_mapping_id != mapping.id for a in existing):
        return outputs == {mapping.biz_e_source_output_id}
    return outputs <= {mapping.biz_e_source_output_id, None}


def _same_sale(existing, mapping: ProductMapping, outputs: set) -> bool:
    """These sale lines were matched by this mapping, or by another one for the same product: replacing
    a mapping is no more a new sale than editing it, so the size they were sold at still holds."""
    return all(a.product_mapping_id == mapping.id for a in existing) or _same_outputs(existing, mapping, outputs)


def _not_sent(credited: dict[tuple[str, str], CreditedSale] | None, key: tuple[str, str]) -> Decimal:
    sale = (credited or {}).get(key)
    return sale.not_sent if sale is not None else Decimal("0")


def _line_units(
    invoice: XeroInvoice,
    line: XeroInvoiceLineItem,
    quantity: Decimal,
    match: ProductMapping,
    existing,
    same: bool,
    not_sent: Decimal = Decimal("0"),
) -> tuple[Decimal, int]:
    """Stock units ``line`` takes, and the pack size that makes them. ``not_sent`` are credited units somebody
    said never left (credited_sales.py), so the line takes that many fewer.

    A biz-e invoice line records its pack size when the invoice is approved (and again only when an
    edit matches its sale afresh), so it is always matched at that size (!852 review), even where its
    quantity changed. Any other line follows its sale lines (``_sold_units``)."""
    if invoice.source == "bize" and line.units_per_line is not None:
        size = int(line.units_per_line)
        units = quantity * size
    else:
        units, size = _sold_units(quantity, match, existing, same, not_sent)
    return max(units - not_sent, Decimal("0")), size


def _kept(existing, returned: dict) -> Decimal:
    """Units already returned on these sale lines (each capped at what the line sold)."""
    return sum(
        (min(r, parse_stored_quantity_to_decimal(a.quantity)) for a in existing if (r := returned.get(a.id))),
        Decimal("0"),
    )


def _sold_units(
    quantity: Decimal, match: ProductMapping, existing, same: bool, not_sent: Decimal = Decimal("0")
) -> tuple[Decimal, int]:
    """Stock units a line of ``quantity`` takes, and the pack size that makes them.

    A line already matched under this mapping, or under one it replaced (``same``: ``_same_sale``),
    keeps the size its sale lines recorded while Xero's quantity for it is unchanged (their units are
    still quantity x that size): a re-sync after the pack size changes leaves a past sale on the
    batches it took (wb XERO-PACK-SIZE-RESYNC). Any other line, including one whose quantity changed
    in Xero, is matched afresh at the mapping's size now. ``existing`` rows need ``quantity`` and
    ``units_per_line``.
    """
    size = int(getattr(match, "units_per_line", None) or 1)
    recorded = {getattr(a, "units_per_line", None) for a in existing}
    if existing and len(recorded) == 1 and same:
        (was,) = recorded
        if was is not None and was != size:
            sold = sum((parse_stored_quantity_to_decimal(a.quantity) for a in existing), Decimal("0"))
            if sold + not_sent == quantity * was:
                return quantity * was, int(was)
    return quantity * size, size


def _still_ships_from(ships: ShipFrom, before: tuple[UUID, UUID] | None, match: ProductMapping):
    """The site an edited line's stock came from, while it sells the same product and the site is in use."""
    if before is None or before[0] != match.biz_e_source_output_id:
        return None
    return ships.site(before[1])


def _take(stock: dict, site, needed: Decimal) -> None:
    """Set ``needed`` units aside at ``site``, when it has them."""
    place = site.id if site is not None else None
    if stock.get(place, Decimal("0")) >= needed:
        stock[place] -= needed


def _needs_size(existing, size: int) -> bool:
    """Some warehouse sale line of this line isn't recorded at ``size``."""
    return any(
        getattr(a, "tasting_allocation_id", None) is None and getattr(a, "units_per_line", None) != size
        for a in existing
    )


def _size_unknown(existing, needed: Decimal, same: bool) -> bool:
    """A line of the ``same`` sale matched before sizes were recorded (none of its sale lines has one)
    whose bottles don't agree with ``needed`` at the size now. The pack size may have been edited
    since it was matched, so re-matching it could put back bottles the customer holds: it is held
    for the owner instead (Codex on !874)."""
    rows = [a for a in existing if getattr(a, "tasting_allocation_id", None) is None]
    if not rows or not same or any(a.units_per_line is not None for a in rows):
        return False
    return sum((parse_stored_quantity_to_decimal(a.quantity) for a in rows), Decimal("0")) != needed


def _record_size(allocations, size: int) -> None:
    """These sale lines are (now) part of a sale matched at ``size``."""
    for allocation in allocations:
        if allocation.tasting_allocation_id is None:
            allocation.units_per_line = size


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
    *,
    contact_details: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return terminal sale nodes and exact inventory-batch allocation edges.

    ``contact_details`` adds each customer's email, phone and street address, for the signed-in Sourcemap
    page's recall mode or assistants whose organisation opted in. Off by default.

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
        if contact_details:
            sale_nodes[-1].update(
                customer_email=contact.email_address if contact else None,
                customer_phone=contact.phone_number if contact else None,
                customer_address=_contact_address(contact),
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
