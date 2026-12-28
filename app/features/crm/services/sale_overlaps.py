"""The same sale in Xero and in biz-e counts once (SALES-NX-OVERLAP; spec sales_without_xero AC19).

A business that sold through biz-e connects Xero, and Xero has some of the same sales. Counting both would
double the revenue and take the stock twice. So:

- **The biz-e invoice is the sale that counts.** It has the number, the stock and the history. The Xero
  invoice is kept as it is, and held: out of revenue, balances and stock.
- **A suspected match is held until somebody decides** (``pending``), and the pages that show a total say so.
  "The same sale" keeps it held; "two sales" counts it, and it is never suspected with that invoice again.
- **"The same sale" is about the totals it was said of.** When either total changes later, the pair waits for a
  decision again, and the biz-e invoice goes on being the one that counts until then.
- **Strict about what is suspected** (``compare_invoices``). An amount or a name alone never is.
- **A person can undo either decision**, or link two invoices nothing suspected.

``stage`` decides what is held and moves no stock. It runs at the start of every stock reconciliation, which
is every way a Xero invoice arrives (first, full, incremental, webhook, retry, reconnect), and after a biz-e
invoice is approved, edited or voided. The caller holds the org's sync lock.

A business that moved to another Xero organisation has a second reason to hold (``earlier``): sales in the new
one dated before it starts counting (``xero_switch``). ``stage`` keeps those right as well.

A Xero invoice that already has a customer return, or was sold at an outing, is suspected but never held:
its stock can't be put back whole. The review says so.
"""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.sale_overlap import CLOSED, DISTINCT, DUPLICATE, EARLIER, PENDING, SaleOverlap
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.models.xero_tenant import XeroTenant
from app.observability import get_logger

logger = get_logger(__name__)

LOCK_WAIT_MS = 5000
ISSUED = ("AUTHORISED", "PAID")
# How far apart the two dates of one sale may be: entered in the other system a day or two later. Wider when
# both carry the same reference (a purchase order), which two separate sales rarely do.
NEAR_DAYS = 3
NEAR_DAYS_SAME_REFERENCE = 31
# Two systems can round one sale's GST differently. Counted as near only beside the same number and quantities.
ROUNDING = Decimal("0.05")
PAGE = 100

SAME_NUMBER = "Xero names the biz-e invoice number"


class OverlapError(Exception):
    status = 400

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.message, self.code = message, code

    def body(self) -> dict:
        return {"error": self.message, **({"code": self.code} if self.code else {})}


class OverlapNotFoundError(OverlapError):
    status = 404


class OverlapConflictError(OverlapError):
    status = 409


# --- is it the same sale? -------------------------------------------------------------------------


def _money(value) -> Decimal | None:
    return None if value is None else Decimal(str(value)).quantize(Decimal("0.01"))


def _currency(document) -> str:
    return (document.currency_code or "NZD").upper()


def _names_number(xero, number: str | None) -> bool:
    """Xero's number or reference has the biz-e invoice number in it, whole: BZ-0001, never BZ-00012."""
    if not number:
        return False
    whole = re.compile(rf"(?<![A-Za-z0-9]){re.escape(number)}(?![A-Za-z0-9])", re.IGNORECASE)
    return any(whole.search(value or "") for value in (xero.invoice_number, xero.reference))


def _quantities(lines) -> Counter:
    return Counter(Decimal(str(line.quantity)).normalize() for line in lines if line.quantity is not None)


def compare_invoices(xero, bize, *, same_customer: bool, xero_lines=(), bize_lines=()) -> dict | None:
    """Why these may be one sale, ``{"same": [...], "against": [...]}``, or None when they aren't suspected.

    Suspected when Xero names the biz-e invoice number and the customer or the total is the same (two systems
    can both have an INV-0001), or neither is but the total is within ``ROUNDING``, the quantities are the same
    and the dates are within ``NEAR_DAYS`` (a customer renamed in Xero, a cent of GST); or when the customer, the total and the currency are
    the same, the dates are within ``NEAR_DAYS``, and the date or the quantities are the same too (or both
    carry the same reference, within a month)."""
    if _currency(xero) != _currency(bize) or xero.date is None or bize.date is None:
        return None
    total = _money(xero.total) == _money(bize.total)
    rounding = (
        not total and None not in (xero.total, bize.total) and abs(_money(xero.total) - _money(bize.total)) <= ROUNDING
    )
    days = abs((xero.date - bize.date).days)
    quantities = _quantities(xero_lines) == _quantities(bize_lines) and bool(_quantities(bize_lines))
    reference = (xero.reference or "").strip().casefold()
    same_reference = bool(reference) and reference == (bize.reference or "").strip().casefold()
    named = _names_number(xero, bize.invoice_number)
    alike = same_customer and total and days <= NEAR_DAYS and (days == 0 or quantities)
    ordered = same_customer and total and same_reference and days <= NEAR_DAYS_SAME_REFERENCE
    rounded = rounding and quantities and days <= NEAR_DAYS
    if not ((named and (same_customer or total or rounded)) or alike or ordered):
        return None
    checks = (
        (named, SAME_NUMBER, None),
        (same_customer, "Same customer", "Different customers"),
        (total, "Same total", "Totals a few cents apart" if rounding else "Different totals"),
        (days == 0, "Same date", f"{days} day{'' if days == 1 else 's'} apart"),
        (quantities, "Same quantities", "Different quantities"),
        (same_reference, "Same reference", None),
    )
    return {
        "same": [yes for ok, yes, _no in checks if ok],
        "against": [no for ok, _yes, no in checks if not ok and no],
    }


class SaleOverlapService:
    def __init__(self, db: Session):
        self.db = db

    # ------------------------------------------------------------------
    # Holding and releasing
    # ------------------------------------------------------------------

    def stage(self, org_id: UUID, *, locks_after: bool = False) -> list[XeroInvoice]:
        """Bring every held Xero invoice and credit note up to date. Returns the invoices whose holding
        changed; the caller reconciles their stock. An org with no biz-e invoice, or no Xero one, stops at
        the first query.

        ``locks_after``: the caller locks every sale line it will undo afterwards, all in id order, and then
        calls ``release_tied``. A sync does: locking some here first would break that order."""
        self._newly_held = []
        self.db.flush()
        changed = {x.id: x for x in self._stage_earlier(org_id, locks_after)}
        bize = {row.id: row for row in self._issued(org_id, "bize")}
        pairs = self.db.query(SaleOverlap).filter(SaleOverlap.org_id == org_id).all()
        if not bize and not pairs:
            return list(changed.values())
        xero = self._candidates(org_id, bize.values(), pairs)
        lines = self._lines(org_id, [*xero, *bize])
        customers = _Customers(self.db, org_id, [*xero.values(), *bize.values()])
        tied = self._tied(org_id, xero.values())

        def verdict(x, b):
            return compare_invoices(
                x,
                b,
                same_customer=customers.same(x, b),
                xero_lines=lines.get(x.id, ()),
                bize_lines=lines.get(b.id, ()),
            )

        dates = self._counting_from(org_id)

        def can_hold(x) -> bool:
            return x.id not in tied and (locks_after or self._lock_stock(org_id, x))

        def hold(x, value):
            if value is None and x.overlap is not None:  # one that counts now was looked at above
                value = self._resting(x, dates)
            if x.overlap != value:
                if x.overlap is None:
                    self._newly_held.append(x)
                x.overlap = value
                changed[x.id] = x

        open_pairs = [p for p in pairs if p.xero_invoice_id and p.status in (PENDING, DUPLICATE)]
        for pair in open_pairs:
            x, b = xero.get(pair.xero_invoice_id), bize.get(pair.bize_invoice_id)
            if x is None:  # voided or deleted in Xero: the biz-e sale is free to match the one that replaces it
                pair.status = CLOSED
                self._clear(org_id, XeroInvoice, pair.xero_invoice_id)
                continue
            found = verdict(x, b) if b is not None else None
            if b is not None and self._follow_totals(org_id, pair, x, b, found):
                hold(x, pair.status)
            elif b is None or (pair.status == PENDING and found is None):
                pair.status = CLOSED
                hold(x, None)
            elif pair.status == PENDING:
                if pair.evidence != found:
                    pair.evidence = found
                if x.overlap is None and can_hold(x):
                    hold(x, PENDING)
        self.db.flush()

        taken = {p.xero_invoice_id for p in pairs if p.status in (PENDING, DUPLICATE)}
        taken |= {p.bize_invoice_id for p in pairs if p.status in (PENDING, DUPLICATE)}
        apart = {(p.xero_invoice_id, p.bize_invoice_id) for p in pairs if p.status == DISTINCT}
        by_total: dict = {}
        for b in bize.values():
            by_total.setdefault((_money(b.total), _currency(b)), []).append(b)
        numbered = [b for b in bize.values() if b.invoice_number]
        found = []
        for x in xero.values():
            if x.id in taken or x.overlap == EARLIER:
                continue
            near = {b.id: b for b in by_total.get((_money(x.total), _currency(x)), ())}
            if x.reference or x.invoice_number:
                near.update({b.id: b for b in numbered if _names_number(x, b.invoice_number)})
            for b in near.values():
                if b.id not in taken and (x.id, b.id) not in apart and (evidence := verdict(x, b)):
                    found.append((SAME_NUMBER not in evidence["same"], -len(evidence["same"]), x, b, evidence))
        # Best match first, then by date and id, so the same documents always pair the same way.
        found.sort(key=lambda f: (f[0], f[1], abs((f[2].date - f[3].date).days), f[2].date, str(f[2].id), str(f[3].id)))
        for _named, _score, x, b, evidence in found:
            if x.id in taken or b.id in taken:
                continue
            taken |= {x.id, b.id}
            self.db.add(SaleOverlap(org_id=org_id, xero_invoice_id=x.id, bize_invoice_id=b.id, evidence=evidence))
            if can_hold(x):
                hold(x, PENDING)
        self.db.flush()
        self.stage_credits(org_id)
        if changed:
            logger.info(
                "crm_sale_overlaps_staged",
                org_id=str(org_id),
                held=sum(1 for x in changed.values() if x.overlap),
                released=sum(1 for x in changed.values() if not x.overlap),
            )
        return list(changed.values())

    _newly_held: list[XeroInvoice] = []

    def release_tied(self, org_id: UUID) -> None:
        """After ``stage(locks_after=True)``, once the sale lines are locked: a return saved while that waited
        means the sale can't be put back whole, so it counts and the pair says so."""
        tied = self._tied(org_id, self._newly_held)
        for x in self._newly_held:
            if x.id in tied:
                x.overlap = None
        self.db.flush()
        if tied:
            self.stage_credits(org_id)  # a credit held only because its sale was counts again too

    def stock_stays(self, org_id: UUID, invoice: XeroInvoice) -> bool:
        """Whether a held sale's stock can't be put back after all, because goods were returned against it after it was
        held. Call with its sale lines locked. It counts again, and the pair says so, as in ``release_tied``; one a
        person decided is a duplicate stays held, and its stock stays as it is."""
        if invoice.overlap is None or not self._tied(org_id, [invoice]):
            return False
        decided = (
            self.db.query(SaleOverlap.id)
            .filter(
                SaleOverlap.org_id == org_id,
                SaleOverlap.xero_invoice_id == invoice.id,
                SaleOverlap.status == DUPLICATE,
            )
            .first()
        )
        if decided is None:
            invoice.overlap = None
            self.db.flush()
            self.stage_credits(org_id)
        return True

    def _counting_from(self, org_id: UUID) -> dict:
        """The Xero organisations this business moved to, and the date each one's sales count from."""
        return dict(
            self.db.query(XeroTenant.xero_tenant_id, XeroTenant.counts_from).filter(
                XeroTenant.org_id == org_id, XeroTenant.counts_from.isnot(None)
            )
        )

    @staticmethod
    def _resting(document, dates: dict) -> str | None:
        """What a document is when no pair holds it: counted, or held for its date."""
        start = dates.get(document.xero_tenant_id)
        return EARLIER if start and document.date and document.date < start else None

    def _before(self, model, org_id: UUID, dates: dict):
        """(documents to hold for their date, documents held for it that no longer should be)."""
        early = sa.or_(
            sa.false(), *((model.xero_tenant_id == tenant) & (model.date < start) for tenant, start in dates.items())
        )
        rows = self.db.query(model).filter(model.org_id == org_id, model.source == "xero")
        hold = rows.filter(early, model.overlap.is_(None), model.status.in_(ISSUED)).all() if dates else []
        return hold, rows.filter(model.overlap == EARLIER, sa.not_(sa.func.coalesce(early, sa.false()))).all()

    def _stage_earlier(self, org_id: UUID, locks_after: bool) -> list[XeroInvoice]:
        """Hold or release sales by the date their Xero organisation counts from."""
        dates = self._counting_from(org_id)
        if not dates:  # the date is only ever set or moved, so nothing is held without one
            return []
        hold, release = self._before(XeroInvoice, org_id, dates)
        hold = [x for x in hold if x.invoice_type == "ACCREC"]
        tied = self._tied(org_id, hold)
        sold = {
            key
            for (key,) in self.db.query(SalesFifoAllocation.xero_invoice_id).filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_([x.xero_invoice_id for x in hold]),
            )
        }
        changed = []
        for x in hold:
            if x.id not in tied and (locks_after or x.xero_invoice_id not in sold or self._lock_stock(org_id, x)):
                self._newly_held.append(x)
                x.overlap = EARLIER
                changed.append(x)
        for x in release:
            x.overlap = None
            changed.append(x)
        self.db.flush()
        self._stage_earlier_credits(org_id, dates)
        return changed

    def _stage_earlier_credits(self, org_id: UUID, dates: dict) -> None:
        hold, release = self._before(XeroCreditNote, org_id, dates)
        for note in hold:
            note.overlap = EARLIER
        for note in release:
            note.overlap = None
        self.db.flush()

    def settle(self, org_id: UUID, *, sale: XeroInvoice | None = None, chosen=None, wait: bool = True) -> dict:
        """``stage``, then move the stock of whatever was held or released, in the caller's transaction. ``sale`` is
        a biz-e invoice to match after them, with ``chosen`` sites; returns how that went.

        A caller that has already moved stock passes ``wait=False``: waiting for a batch then could deadlock, so if
        somebody else has one, the stock is left for the next sync, and ``left_for_sync`` says for how many sales."""
        return self._reconcile(org_id, self.stage(org_id), sale=sale, chosen=chosen, wait=wait)

    def settle_credits(self, org_id: UUID) -> None:
        """After a biz-e credit note is approved or voided. A sync that is running does it instead."""
        from app.features.xero_sync.services.org_lock import take_org_transaction_lock

        self.db.flush()
        if take_org_transaction_lock(self.db, org_id, 1):
            self.stage_credits(org_id)
            self.write_events(org_id)

    def _reconcile(
        self, org_id: UUID, invoices: list[XeroInvoice], *, sale: XeroInvoice | None = None, chosen=None, wait=True
    ) -> dict:
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        summary: Counter = Counter()
        left = 0  # sales whose stock is still to move: somebody else has one of their sale lines or batches
        traceability = SalesTraceabilityService(self.db)
        # Sale lines before batches, as every writer of them does. The caller may hold batches already, so
        # this never waits: a line somebody else has, or that changes meanwhile, is left for the next sync.
        traceability._held = set().union(*(self._lock_lines(org_id, invoice) or () for invoice in invoices))
        every = [*invoices, *([sale] if sale is not None else [])]
        if every and traceability.lock_batches(org_id, every, wait=wait):
            for invoice in sorted(invoices, key=lambda i: (i.overlap is None, i.date, str(i.id))):  # put back first
                moved = traceability._reconcile_invoice(org_id, invoice)
                summary.update(moved)
                left += 1 if moved.get("deferred") else 0
            if sale is not None:
                summary = traceability._reconcile_invoice(org_id, sale, chosen=chosen)
        elif every:
            left = len(invoices)
        self.write_events(org_id)
        return {**summary, **({"left_for_sync": left} if left else {})}

    def _issued(self, org_id: UUID, source: str):
        return self.db.query(XeroInvoice).filter(
            XeroInvoice.org_id == org_id,
            XeroInvoice.source == source,
            XeroInvoice.invoice_type == "ACCREC",
            XeroInvoice.status.in_(ISSUED),
        )

    def _candidates(self, org_id: UUID, bize, pairs) -> dict[UUID, XeroInvoice]:
        """Xero sales already paired, or with a biz-e invoice's total or number."""
        number = sa.func.coalesce(XeroInvoice.invoice_number, "") + " " + sa.func.coalesce(XeroInvoice.reference, "")
        prefixes = {re.sub(r"\d+$", "", b.invoice_number) for b in bize if b.invoice_number}
        wanted = [
            XeroInvoice.id.in_([p.xero_invoice_id for p in pairs if p.xero_invoice_id]),
            sa.func.round(XeroInvoice.total, 2).in_({_money(b.total) for b in bize if b.total is not None}),
            *(number.icontains(prefix, autoescape=True) for prefix in prefixes if prefix),
        ]
        return {row.id: row for row in self._issued(org_id, "xero").filter(sa.or_(*wanted))}

    def _lines(self, org_id: UUID, invoice_ids) -> dict[UUID, list]:
        lines: dict[UUID, list] = {}
        rows = self.db.query(XeroInvoiceLineItem).filter(
            XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.invoice_id.in_(list(invoice_ids))
        )
        for row in rows.order_by(XeroInvoiceLineItem.created_at, XeroInvoiceLineItem.id):
            lines.setdefault(row.invoice_id, []).append(row)
        return lines

    def _tied(self, org_id: UUID, invoices) -> set[UUID]:
        """Xero invoices whose stock can't be put back whole: a return is recorded, or an outing sold it."""
        by_key = {i.xero_invoice_id: i.id for i in invoices}
        if not by_key:
            return set()
        returned = self.db.query(SalesReturn.xero_invoice_id).filter(
            SalesReturn.org_id == org_id, SalesReturn.xero_invoice_id.in_(list(by_key))
        )
        outing = self.db.query(SalesFifoAllocation.xero_invoice_id).filter(
            SalesFifoAllocation.org_id == org_id,
            SalesFifoAllocation.xero_invoice_id.in_(list(by_key)),
            SalesFifoAllocation.tasting_allocation_id.isnot(None),
        )
        return {by_key[key] for (key,) in returned.union(outing)}

    def _lock_lines(self, org_id: UUID, invoice: XeroInvoice) -> set[UUID] | None:
        """Lock the invoice's sale lines without waiting. None when somebody else has one, or replaced one
        while this locked them."""
        lines = (
            self.db.query(SalesFifoAllocation.id)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id == invoice.xero_invoice_id,
            )
            .order_by(SalesFifoAllocation.id)
        )
        try:
            with self.db.begin_nested():
                locked = {line_id for (line_id,) in lines.with_for_update(nowait=True)}
        except OperationalError as exc:
            if getattr(exc.orig, "pgcode", None) == "55P03":  # lock_not_available
                return None
            raise
        return locked if locked == {line_id for (line_id,) in lines} else None

    def _lock_stock(self, org_id: UUID, invoice: XeroInvoice) -> bool:
        """Lock the invoice's sale lines without waiting, before its stock is put back.

        The caller may already hold batches, and a return takes its sale line first and then the batch, so
        waiting here could deadlock. False means a return is being recorded on it right now: it isn't held,
        and once that return is saved it can't be."""
        if self._lock_lines(org_id, invoice) is None:
            return False
        return not self._tied(org_id, [invoice])  # a return saved between the first look and the lock

    def _follow_totals(self, org_id: UUID, pair: SaleOverlap, x, b, found: dict | None) -> bool:
        """A pair somebody said was one: back to "to decide" while either total differs from the one they saw,
        and settled again if both return to it. False for a pair nobody has settled."""
        if pair.same_xero_total is None or pair.same_bize_total is None:
            return False
        totals = (("xero", pair.same_xero_total, x.total), ("bize", pair.same_bize_total, b.total))
        changed = [
            {"source": source, "before": float(_money(before)), "after": float(_money(after or 0))}
            for source, before, after in totals
            if _money(before) != _money(after or 0)
        ]
        was, pair.status = pair.status, PENDING if changed else DUPLICATE
        evidence = {**(found or {"same": [], "against": []}), **({"changed": changed} if changed else {})}
        if (changed or was != pair.status) and pair.evidence != evidence:
            pair.evidence = evidence
        if was != pair.status:
            event_type = "crm_sale_overlap.reopened" if changed else "crm_sale_overlap.settled_again"
            self._to_write = [*self._to_write, (event_type, pair)]
        return True

    # Events found while staging. Writing one holds a lock that anyone changing stock needs, so they wait until the
    # caller has locked the batches it will change (SalesTraceabilityService.lock_batches).
    _to_write: list[tuple[str, SaleOverlap]] = []

    def write_events(self, org_id: UUID) -> None:
        for event_type, pair in self._to_write:
            self._emit(org_id, event_type, pair, {}, None)
        self._to_write = []

    def _clear(self, org_id: UUID, model, document_id: UUID) -> None:
        self.db.query(model).filter(model.org_id == org_id, model.id == document_id).update(
            {"overlap": None}, synchronize_session="fetch"
        )

    def stage_credits(self, org_id: UUID) -> None:
        """A Xero credit note on a held invoice still counts, against the biz-e sale, unless biz-e credited
        that sale by the same amount: then it is suspected too."""
        if dates := self._counting_from(org_id):
            self._stage_earlier_credits(org_id, dates)
        issued = self.db.query(XeroCreditNote).filter(
            XeroCreditNote.org_id == org_id,
            XeroCreditNote.status.in_(ISSUED),
            XeroCreditNote.overlap.is_distinct_from(EARLIER),
        )
        pairs = self.db.query(SaleOverlap).filter(SaleOverlap.org_id == org_id).all()
        sales = {
            p.xero_invoice_id: p.bize_invoice_id
            for p in pairs
            if p.xero_invoice_id and p.status in (PENDING, DUPLICATE)
        }
        held = dict(
            self.db.query(XeroInvoice.xero_invoice_id, XeroInvoice.id).filter(
                XeroInvoice.org_id == org_id, XeroInvoice.id.in_(list(sales)), XeroInvoice.overlap.isnot(None)
            )
        )
        credit_pairs = [p for p in pairs if p.xero_credit_note_id]
        if not held and not credit_pairs:
            return
        bize = {n.id: n for n in issued.filter(XeroCreditNote.source == "bize")}
        xero = {n.id: n for n in issued.filter(XeroCreditNote.source == "xero")}

        def alike(x, b) -> bool:
            credited = {sales[held[str(key)]] for key in x.allocated_invoice_ids or [] if str(key) in held}
            return (
                b.invoice_id in credited
                and _money(x.total) == _money(b.total)
                and (x.currency or "NZD").upper() == (b.currency or "NZD").upper()
            )

        two_sales = {
            (p.xero_invoice_id, p.bize_invoice_id) for p in pairs if p.xero_invoice_id and p.status == DISTINCT
        }
        invoice_ids = {}
        if two_sales and any(p.status == DUPLICATE for p in credit_pairs):
            invoice_ids = dict(
                self.db.query(XeroInvoice.xero_invoice_id, XeroInvoice.id).filter(
                    XeroInvoice.org_id == org_id, XeroInvoice.id.in_([x_id for x_id, _b in two_sales])
                )
            )

        def on_two_sales(x, b) -> bool:
            """Somebody has said the sales these credit are two, so these can't be one credit."""
            keys = [str(key) for key in x.allocated_invoice_ids or []]
            return any((invoice_ids.get(key), b.invoice_id) in two_sales for key in keys)

        for pair in credit_pairs:
            x, b = xero.get(pair.xero_credit_note_id), bize.get(pair.bize_credit_note_id)
            if pair.status in (PENDING, DUPLICATE):
                if x is None or b is None:
                    pair.status = CLOSED
                    if x is None:
                        self._clear(org_id, XeroCreditNote, pair.xero_credit_note_id)
                elif on_two_sales(x, b):
                    pair.status = CLOSED
                elif not self._follow_totals(org_id, pair, x, b, None) and pair.status == PENDING and not alike(x, b):
                    pair.status = CLOSED
            if x is not None:
                wanted = {PENDING: PENDING, DUPLICATE: DUPLICATE}.get(pair.status)
                still_open = any(
                    p is not pair and p.xero_credit_note_id == x.id and p.status in (PENDING, DUPLICATE)
                    for p in credit_pairs
                )
                if not still_open and x.overlap != wanted:
                    x.overlap = wanted
        self.db.flush()
        taken = {
            i
            for p in credit_pairs
            if p.status in (PENDING, DUPLICATE)
            for i in (p.xero_credit_note_id, p.bize_credit_note_id)
        }
        apart = {(p.xero_credit_note_id, p.bize_credit_note_id) for p in credit_pairs if p.status == DISTINCT}
        order = lambda n: (n.date is None, n.date, str(n.id))  # noqa: E731
        for x in sorted(xero.values(), key=order):
            for b in sorted(bize.values(), key=order):
                if x.id in taken or b.id in taken or (x.id, b.id) in apart or not alike(x, b):
                    continue
                taken |= {x.id, b.id}
                evidence = {"same": ["Credits the same sale", "Same total"], "against": []}
                if x.date != b.date:
                    evidence["against"].append("Different dates")
                self.db.add(
                    SaleOverlap(org_id=org_id, xero_credit_note_id=x.id, bize_credit_note_id=b.id, evidence=evidence)
                )
                x.overlap = PENDING
        self.db.flush()

    # ------------------------------------------------------------------
    # Deciding
    # ------------------------------------------------------------------

    def _lock(self, org_id: UUID) -> None:
        from app.features.xero_sync.services.org_lock import take_org_transaction_lock

        if not take_org_transaction_lock(self.db, org_id, LOCK_WAIT_MS):
            raise OverlapConflictError("A Xero sync is running. Try again in a moment.", "sync_running")

    def _pair(self, org_id: UUID, overlap_id: UUID) -> SaleOverlap:
        pair = (
            self.db.query(SaleOverlap)
            .filter(SaleOverlap.org_id == org_id, SaleOverlap.id == overlap_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if pair is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="overlap_id", ref_id=str(overlap_id))
            raise OverlapNotFoundError("Match not found")
        return pair

    def decide(self, org_id: UUID, overlap_id: UUID, same_sale: bool, *, actor_id: UUID | None = None) -> SaleOverlap:
        """One sale (the Xero document stays held) or two (it counts, and takes its stock). Deciding the same
        thing again changes nothing; the other answer replaces it."""
        self._lock(org_id)
        pair = self._pair(org_id, overlap_id)
        wanted = DUPLICATE if same_sale else DISTINCT
        if pair.status == wanted:
            self.db.rollback()
            return self.db.get(SaleOverlap, overlap_id)
        if pair.status == CLOSED:
            raise OverlapConflictError("One of these has changed since, so there is nothing to decide.", "closed")
        self._apply(org_id, pair, wanted, actor_id)
        self.db.commit()
        return pair

    def undo(self, org_id: UUID, overlap_id: UUID, *, actor_id: UUID | None = None) -> SaleOverlap:
        """Take a decision back. The two are looked at afresh: suspected again, or left apart."""
        self._lock(org_id)
        pair = self._pair(org_id, overlap_id)
        if pair.status not in (DUPLICATE, DISTINCT):
            raise OverlapConflictError("There is no decision to undo.", "not_decided")
        before, pair.status = pair.status, CLOSED
        changed = []
        document = self._xero_document(org_id, pair)
        if document is not None and document.overlap is not None:
            document.overlap = None
            changed.append(document)
        self.db.flush()
        staged = self.stage(org_id)
        if pair.xero_invoice_id:
            self._reconcile(org_id, list({x.id: x for x in [*changed, *staged]}.values()))
        self._emit(org_id, "crm_sale_overlap.undone", pair, {"before": before}, actor_id)
        self.db.commit()
        return self._latest(org_id, pair)

    def link(
        self, org_id: UUID, xero_invoice_id: UUID, bize_invoice_id: UUID, *, actor_id: UUID | None = None
    ) -> SaleOverlap:
        """Two invoices nothing suspected are one sale, because somebody says so."""
        self._lock(org_id)
        found = {
            row.id: row
            for row in self.db.query(XeroInvoice).filter(
                XeroInvoice.org_id == org_id, XeroInvoice.id.in_([xero_invoice_id, bize_invoice_id])
            )
        }
        x, b = found.get(xero_invoice_id), found.get(bize_invoice_id)
        if x is None or b is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="invoice_id")
            raise OverlapNotFoundError("Invoice not found")
        if (x.source, b.source) != ("xero", "bize"):
            raise OverlapError("Choose one Xero invoice and one biz-e invoice.")
        if any(i.invoice_type != "ACCREC" or i.status not in ISSUED for i in (x, b)):
            raise OverlapConflictError("Both must be approved or paid sales.", "not_a_sale")
        if _currency(x) != _currency(b):
            raise OverlapConflictError("They are in different currencies.", "different_currency")
        pairs = self.db.query(SaleOverlap).filter(
            SaleOverlap.org_id == org_id,
            sa.or_(SaleOverlap.xero_invoice_id == x.id, SaleOverlap.bize_invoice_id == b.id),
        )
        pair = None
        for row in pairs.with_for_update().all():
            if (row.xero_invoice_id, row.bize_invoice_id) == (x.id, b.id) and row.status != CLOSED:
                pair = row
            elif row.status == DUPLICATE:
                raise OverlapConflictError(
                    "One of these is already the same sale as another invoice.", "already_linked"
                )
            elif row.status == PENDING:
                raise OverlapConflictError(
                    "One of these is waiting for a decision with another invoice. Decide that one first.", "pending"
                )
        if pair is not None and pair.status == DUPLICATE:
            self.db.rollback()
            return self.db.get(SaleOverlap, pair.id)
        if pair is None:
            pair = SaleOverlap(org_id=org_id, xero_invoice_id=x.id, bize_invoice_id=b.id, status=PENDING)
            self.db.add(pair)
        lines = self._lines(org_id, [x.id, b.id])
        same = _Customers(self.db, org_id, [x, b]).same(x, b)
        options = {"same_customer": same, "xero_lines": lines.get(x.id, ()), "bize_lines": lines.get(b.id, ())}
        pair.evidence = compare_invoices(x, b, **options) or {"same": [], "against": ["Linked by hand"]}
        self._apply(org_id, pair, DUPLICATE, actor_id)
        self.db.commit()
        return pair

    def _apply(self, org_id: UUID, pair: SaleOverlap, status: str, actor_id: UUID | None) -> None:
        document = self._xero_document(org_id, pair)
        overlap = DUPLICATE if status == DUPLICATE else None
        if overlap is None and document is not None:
            overlap = self._resting(document, self._counting_from(org_id))
        before = pair.status
        if document is not None and pair.xero_invoice_id and overlap and document.overlap is None:
            if self._tied(org_id, [document]):
                raise OverlapConflictError(
                    "The Xero sale has a customer return, or was sold at an outing, so its stock can't be put back. "
                    "Void the biz-e invoice instead.",
                    "stock_tied",
                )
            if not self._lock_stock(org_id, document):
                raise OverlapConflictError("A return is being recorded on this sale. Try again.", "sale_busy")
        pair.status, pair.decided_at, pair.decided_by = status, utc_now(), actor_id
        other = self._bize_document(org_id, pair) if status == DUPLICATE else None
        settled = document is not None and other is not None
        pair.same_xero_total = (document.total or 0) if settled else None
        pair.same_bize_total = (other.total or 0) if settled else None
        if "changed" in (pair.evidence or {}):
            pair.evidence = {k: v for k, v in pair.evidence.items() if k != "changed"}
        matching = {}
        if document is not None:
            moved = document.overlap is None or overlap is None
            document.overlap = overlap
            self.db.flush()
            if pair.xero_invoice_id:
                # Either answer can leave another invoice to look at.
                look_at = [*([document] if moved else []), *self.stage(org_id)]
                matching = self._reconcile(org_id, list({x.id: x for x in look_at}.values()))
            else:
                self.stage_credits(org_id)
                self.write_events(org_id)
        self._emit(org_id, "crm_sale_overlap.decided", pair, {"before": before, "matching": matching}, actor_id)

    def _xero_document(self, org_id: UUID, pair: SaleOverlap):
        model = XeroInvoice if pair.xero_invoice_id else XeroCreditNote
        wanted = pair.xero_invoice_id or pair.xero_credit_note_id
        return self.db.query(model).filter(model.org_id == org_id, model.id == wanted).one_or_none()

    def _bize_document(self, org_id: UUID, pair: SaleOverlap):
        model = XeroInvoice if pair.xero_invoice_id else XeroCreditNote
        wanted = pair.bize_invoice_id or pair.bize_credit_note_id
        return self.db.query(model).filter(model.org_id == org_id, model.id == wanted).one_or_none()

    def _latest(self, org_id: UUID, pair: SaleOverlap) -> SaleOverlap:
        """The pair the same two documents are in now, else ``pair``."""
        again = (
            self.db.query(SaleOverlap)
            .filter(
                SaleOverlap.org_id == org_id,
                SaleOverlap.status == PENDING,
                SaleOverlap.xero_invoice_id == pair.xero_invoice_id
                if pair.xero_invoice_id
                else SaleOverlap.xero_credit_note_id == pair.xero_credit_note_id,
            )
            .one_or_none()
        )
        return again or pair

    def _emit(self, org_id, event_type, pair, payload, actor_id) -> None:
        self.db.flush()
        names = ("xero_invoice_id", "bize_invoice_id", "xero_credit_note_id", "bize_credit_note_id")
        documents = {name: str(getattr(pair, name)) for name in names if getattr(pair, name)}
        EventWriter(self.db, org_id).emit(
            event_type=event_type,
            entity_type="crm_sale_overlap",
            entity_id=pair.id,
            payload={"status": pair.status, **documents, **payload},
            actor_id=actor_id,
        )

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def held(self, org_id: UUID, contact_id: UUID | None = None) -> dict:
        """What is waiting for a decision: ``count`` pairs, and the Xero amount left out of the figures, by
        currency. ``counted_twice``: suspected, but its stock is tied up, so both still count."""
        rows = (
            self.db.query(
                XeroInvoice.currency_code, XeroInvoice.overlap, sa.func.count(), sa.func.sum(XeroInvoice.total)
            )
            .join(SaleOverlap, SaleOverlap.xero_invoice_id == XeroInvoice.id)
            .filter(SaleOverlap.org_id == org_id, SaleOverlap.status == PENDING, XeroInvoice.org_id == org_id)
        )
        if contact_id is not None:
            sale = sa.orm.aliased(XeroInvoice)
            rows = rows.join(sale, (sale.org_id == org_id) & (sale.id == SaleOverlap.bize_invoice_id)).filter(
                sa.or_(XeroInvoice.contact_id == contact_id, sale.contact_id == contact_id)
            )
        rows = rows.group_by(XeroInvoice.currency_code, XeroInvoice.overlap).all()
        credits = 0
        if contact_id is None:
            credits = (
                self.db.query(sa.func.count(SaleOverlap.id))
                .filter(
                    SaleOverlap.org_id == org_id,
                    SaleOverlap.status == PENDING,
                    SaleOverlap.xero_credit_note_id.isnot(None),
                )
                .scalar()
            )
        amounts: dict[str, Decimal] = {}
        for currency, overlap, _count, total in rows:
            if overlap is not None:
                code = (currency or "NZD").upper()
                amounts[code] = amounts.get(code, Decimal("0")) + Decimal(total or 0)
        return {
            "count": sum(count for _c, overlap, count, _t in rows if overlap is not None),
            "amounts": [{"currency": code, "total": float(_money(total))} for code, total in sorted(amounts.items())],
            "counted_twice": sum(count for _c, overlap, count, _t in rows if overlap is None),
            "credit_notes": int(credits or 0),
            "stock_to_put_back": self._stock_to_put_back(org_id, contact_id),
            "changed": self._changed(org_id, contact_id),
            "earlier": self._held_earlier(org_id, contact_id),
        }

    def _stock_to_put_back(self, org_id: UUID, contact_id: UUID | None) -> int:
        """Held sales that still have the stock they took: a batch was busy when they were held (``settle``)."""
        held = self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.overlap.isnot(None))
        if contact_id is not None:
            held = held.filter(XeroInvoice.contact_id == contact_id)
        took = sa.exists().where(
            SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == XeroInvoice.xero_invoice_id
        )
        return held.filter(took).count()

    def _changed(self, org_id: UUID, contact_id: UUID | None) -> list[dict]:
        """Up to three documents whose total changed after somebody said the two were one."""
        pairs = (
            self.db.query(SaleOverlap)
            .filter(
                SaleOverlap.org_id == org_id,
                SaleOverlap.status == PENDING,
                SaleOverlap.same_xero_total.isnot(None),
            )
            .order_by(SaleOverlap.found_at, SaleOverlap.id)
        )
        if contact_id is not None:
            theirs = sa.select(XeroInvoice.id).where(XeroInvoice.org_id == org_id, XeroInvoice.contact_id == contact_id)
            pairs = pairs.filter(
                sa.or_(SaleOverlap.xero_invoice_id.in_(theirs), SaleOverlap.bize_invoice_id.in_(theirs))
            )
        out = []
        for pair in self.describe(org_id, pairs.limit(3).all()):
            for change in pair["changed"]:
                document = pair[change["source"]]
                out.append({**change, "number": document["number"], "currency": document["currency"]})
        return out[:3]

    def _held_earlier(self, org_id: UUID, contact_id: UUID | None) -> list[dict]:
        """Sales held because they are dated before their Xero organisation counts, by organisation and currency."""
        currency = sa.func.upper(sa.func.coalesce(XeroInvoice.currency_code, "NZD"))
        rows = (
            self.db.query(
                XeroTenant.xero_tenant_name,
                XeroTenant.counts_from,
                currency,
                sa.func.count(),
                sa.func.sum(XeroInvoice.total),
            )
            .join(XeroInvoice, XeroInvoice.xero_tenant_id == XeroTenant.xero_tenant_id)
            .filter(
                XeroTenant.org_id == org_id,
                XeroInvoice.org_id == org_id,
                XeroInvoice.overlap == EARLIER,
                XeroInvoice.status.in_(ISSUED),
            )
        )
        if contact_id is not None:
            rows = rows.filter(XeroInvoice.contact_id == contact_id)
        rows = rows.group_by(XeroTenant.id, XeroTenant.xero_tenant_name, XeroTenant.counts_from, currency)
        return [
            {
                "organisation": name,
                "from": start.isoformat() if start else None,
                "count": count,
                "currency": code,
                "total": float(_money(total)),
            }
            for name, start, code, count, total in rows.order_by(XeroTenant.xero_tenant_name, currency)
        ]

    def linkable(self, org_id: UUID, source: str, search: str | None) -> list[dict]:
        paired = sa.select(SaleOverlap.xero_invoice_id if source == "xero" else SaleOverlap.bize_invoice_id).where(
            SaleOverlap.org_id == org_id,
            SaleOverlap.xero_invoice_id.isnot(None),
            SaleOverlap.status.in_((PENDING, DUPLICATE)),
        )
        rows = (
            self._issued(org_id, source)
            .add_columns(XeroContact.name)
            .outerjoin(XeroContact, (XeroContact.org_id == org_id) & (XeroContact.id == XeroInvoice.contact_id))
            .filter(XeroInvoice.id.notin_(paired), XeroInvoice.overlap.is_(None))
        )
        if search:
            fields = (XeroInvoice.invoice_number, XeroInvoice.reference, XeroContact.name)
            rows = rows.filter(sa.or_(*(field.icontains(search, autoescape=True) for field in fields)))
        return [
            {
                "id": str(row.id),
                "number": row.invoice_number,
                "customer": name,
                "date": row.date.isoformat() if row.date else None,
                "currency": _currency(row),
                "total": float(row.total or 0),
            }
            for row, name in rows.order_by(XeroInvoice.date.desc(), XeroInvoice.id).limit(20)
        ]

    def review(self, org_id: UUID, *, decided: bool = False) -> dict:
        """Pairs waiting for a decision, oldest sale first; or the latest decisions."""
        query = self.db.query(SaleOverlap).filter(
            SaleOverlap.org_id == org_id, SaleOverlap.status.in_((DUPLICATE, DISTINCT) if decided else (PENDING,))
        )
        total = query.count()
        order = SaleOverlap.decided_at.desc() if decided else SaleOverlap.found_at
        return {
            "items": self.describe(org_id, query.order_by(order, SaleOverlap.id).limit(PAGE).all()),
            "total": total,
            "held": self.held(org_id),
        }

    def describe(self, org_id: UUID, pairs: list[SaleOverlap]) -> list[dict]:
        invoice_ids = {i for p in pairs for i in (p.xero_invoice_id, p.bize_invoice_id) if i}
        note_ids = {i for p in pairs for i in (p.xero_credit_note_id, p.bize_credit_note_id) if i}
        invoices = {
            i.id: i
            for i in self.db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.id.in_(invoice_ids))
        }
        notes = {
            n.id: n
            for n in self.db.query(XeroCreditNote).filter(
                XeroCreditNote.org_id == org_id, XeroCreditNote.id.in_(note_ids)
            )
        }
        lines = self._lines(org_id, invoice_ids) if invoice_ids else {}
        contacts = {
            c.id: c.name
            for c in self.db.query(XeroContact).filter(
                XeroContact.org_id == org_id, XeroContact.id.in_({i.contact_id for i in invoices.values()} - {None})
            )
        }
        tied = self._tied(org_id, [i for i in invoices.values() if i.source == "xero"])

        def invoice(row):
            return {
                "id": str(row.id),
                "number": row.invoice_number,
                "reference": row.reference,
                "date": row.date.isoformat() if row.date else None,
                "customer": contacts.get(row.contact_id),
                "currency": _currency(row),
                "total": float(row.total or 0),
                "amount_due": float(row.amount_due or 0),
                "status": row.status,
                "lines": [
                    {
                        "description": line.description or line.item_code,
                        "quantity": float(line.quantity) if line.quantity is not None else None,
                        "amount": float(line.line_amount) if line.line_amount is not None else None,
                    }
                    for line in lines.get(row.id, ())
                ],
            }

        def note(row):
            return {
                "id": str(row.id),
                "number": row.number,
                "reference": row.reference,
                "date": row.date.isoformat() if row.date else None,
                "customer": row.contact,
                "currency": (row.currency or "NZD").upper(),
                "total": float(row.total or 0),
                "amount_due": None,
                "status": row.status,
                "lines": [],
            }

        out = []
        for pair in pairs:
            kind = "invoice" if pair.xero_invoice_id else "credit_note"
            if kind == "invoice":
                x, b = invoices[pair.xero_invoice_id], invoices[pair.bize_invoice_id]
            else:
                x, b = notes[pair.xero_credit_note_id], notes[pair.bize_credit_note_id]
            show = invoice if kind == "invoice" else note
            out.append(
                {
                    "id": str(pair.id),
                    "kind": kind,
                    "status": pair.status,
                    "held": x.overlap is not None,
                    "stock_tied": x.id in tied,
                    "same": (pair.evidence or {}).get("same", []),
                    "against": (pair.evidence or {}).get("against", []),
                    "changed": (pair.evidence or {}).get("changed", []),
                    "xero": show(x),
                    "bize": show(b),
                    "paid_in_xero_only": kind == "invoice" and x.status == "PAID" and b.status == "AUTHORISED",
                    "decided_at": pair.decided_at.isoformat() if pair.decided_at else None,
                }
            )
        return out


class _Customers:
    """Whether two invoices are to the same customer: the same row, or (before they are linked) two that
    share a detail and that nobody said are different."""

    def __init__(self, db: Session, org_id: UUID, invoices):
        from app.features.crm.repositories.customer_link_repo import CustomerLinkRepository

        ids = {i.contact_id for i in invoices} - {None}
        rows = db.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.id.in_(ids)) if ids else ()
        self.rows = {c.id: c for c in rows}
        self.apart = CustomerLinkRepository(db).separated(org_id) if ids else set()

    def same(self, xero, bize) -> bool:
        from app.features.crm.services.customer_identity import compare

        if xero.contact_id is None or bize.contact_id is None:
            return False
        if xero.contact_id == bize.contact_id:
            return True
        left, right = self.rows.get(bize.contact_id), self.rows.get(xero.contact_id)
        if left is None or right is None or (left.id, right.xero_tenant_id, right.xero_contact_id) in self.apart:
            return False
        if left.xero_contact_id and left.xero_tenant_id == right.xero_tenant_id:
            return False  # both are contacts of this Xero organisation, so they are two customers
        return compare(left, right) is not None


def credit_copies(db: Session, org_id: UUID) -> dict[UUID, UUID]:
    """Credit notes that are, or may be, one credit in both systems: each one's copy, both ways round."""
    pairs = db.query(SaleOverlap.xero_credit_note_id, SaleOverlap.bize_credit_note_id).filter(
        SaleOverlap.org_id == org_id,
        SaleOverlap.xero_credit_note_id.isnot(None),
        SaleOverlap.status.in_((PENDING, DUPLICATE)),
    )
    return {a: b for xero, bize in pairs for a, b in ((xero, bize), (bize, xero))}


def sale_keys(db: Session, org_id: UUID, keys) -> list[str]:
    """These invoices' sale keys, and for a held Xero invoice the biz-e sale's instead: the stock a credit or
    a return is about went out on that one."""
    keys = [str(key) for key in keys or []]
    if not keys:
        return keys
    xero, bize = sa.orm.aliased(XeroInvoice), sa.orm.aliased(XeroInvoice)
    counted = dict(
        db.query(xero.xero_invoice_id, bize.xero_invoice_id)
        .join(SaleOverlap, (SaleOverlap.org_id == org_id) & (SaleOverlap.xero_invoice_id == xero.id))
        .join(bize, (bize.org_id == org_id) & (bize.id == SaleOverlap.bize_invoice_id))
        .filter(
            xero.org_id == org_id,
            xero.xero_invoice_id.in_(keys),
            xero.overlap.isnot(None),
            SaleOverlap.status.in_((PENDING, DUPLICATE)),
        )
        .all()
    )
    return [counted.get(key, key) for key in keys]
