"""What every lodged excise entry declared of each sale, against what that sale is now (wb EXCISE-LATE-GAPS).

A sale can change after its period is lodged: the invoice's quantity goes up or down, its date moves, a line is split,
or it is voided. Its stock is then put back and taken again in new records, so the whole sale looks newly recorded.

This is the one place that hands declared bottles out. A sale is one invoice's units of one product. Everything any
entry declared of it is set against everything sold of it now, and each declared unit covers one unit sold, once:

- **Declared under a licence:** it covers only what leaves that licence, since each licence's entry says what left its own
  stock. If the sale's bottles move to another licence, the first has a credit and the second owes them.
- **Declared as one site**, before the business worked by licence: it covers a sale from any of them.

What was lodged first covers first, of the same batch and then of any. So for each sale and licence:

- **Units sold that none covers** (``left``) are owed: on the entry for the day of the sale, or on the next one.
- **Units declared and no longer sold** are a possible duty credit, listed beside the returns. Never taken off what is
  owed. Their bottles are back in stock with their duty paid (``duty_paid``), so if the sale goes back up they owe
  nothing again, unless they were claimed back or sold as something else meanwhile.

Open periods, late sales, credits and warnings all read this and do no matching of their own. The invoice and the
product are matched by id; an entry lodged before entries kept the invoice's id is matched by ``OldRows``. Whatever
can't be matched is left to ``excise._still_owed``. Lodged entries are only read here, never changed, and a declared
unit keeps the period, rate and alcohol of the entry that declared it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.utils.unit_conversion import normalize_unit
from app.features.compliant.product_profiles import as_uuid

REDUCED = "sale_reduced"
CUT = "cut:"
_ZERO = Decimal("0")
_UNLICENSED = "no licence that day"


def _text(value: Decimal) -> str:
    return f"{value.normalize():f}"


def cut_record(row: dict, listed_before: Decimal) -> str:
    """The id of one listing of a cut sale. Cut again later, the further units are a listing of their own."""
    return f"{CUT}{row['belongs_to']}:{row['invoice_id']}:{row['item_id']}:{_text(listed_before)}"


def listing_key(row: dict) -> tuple:
    return row["belongs_to"], row.get("invoice_id"), row.get("item_id")


def _spread(over: Decimal, most: dict, sold: dict, stays: dict) -> dict:
    """``over`` units shared out between batches, no more than ``most`` of each: first what ``stays`` from before, then
    the batches declared for more than is ``sold`` from them, then any."""
    fewer = {lot: max(units - sold.get(lot, _ZERO), _ZERO) for lot, units in most.items()}
    out = dict.fromkeys(most, _ZERO)
    for limit in (stays, fewer, most):
        for lot in most:
            part = max(min(over, most[lot] - out[lot], limit.get(lot, _ZERO)), _ZERO)
            out[lot] += part
            if limit is not fewer:
                fewer[lot] -= part
            over -= part
    return out


@dataclass
class _Fact:
    """Units an entry declared; fewer than none when their duty no longer counts for the sale."""

    ledger: UUID | None  # the licence that lodged it; None as one site
    start: str  # the period they belong to
    row: dict
    units: Decimal
    lot: UUID | None = None


@dataclass
class _Sold:
    """Units of a sale as it is now. ``record`` is None for those sent back on a record since replaced."""

    record: str | None
    lot: UUID
    units: Decimal
    licence: UUID | str | None  # the one they left; None when any entry's units can cover them
    last: tuple  # what is covered last, so that what is left is what was recorded since
    left: Decimal = _ZERO

    def covered_by(self, ledger: UUID | None) -> bool:
        """Whether what this licence declared can be these units. Declared as one site, it can be any."""
        return ledger is None or self.licence in (None, ledger)


class DeclaredSales:
    """Every sale in an organisation's lodged entries, and what it is now. Read once for a whole draft (``DutyPaid``)."""

    def __init__(self, session: Session, org_id: UUID, paid):
        self.session, self.org_id, self.paid = session, org_id, paid
        self._old, self._stock, self._row_of = paid.old_rows.invoice_of, paid.old_rows.stock_of, {}
        # {sale record: units no entry has declared}, for every record of a sale some entry has.
        self.left: dict[str, Decimal] = {}
        self.already: dict[str, str] = {}  # {sale record: units of the whole sale declared}, when some are left
        self.on_an_entry: set[tuple] = set()  # every (invoice, product) some entry has for sure
        # {(licence, invoice, product): the first day of the lodged period its units belong to}
        self.declared_under: dict[tuple, str] = {}
        self.counted: set[int] = set()  # the id() of each row of ``DutyPaid.accounted`` handed out here
        self.credits: dict[UUID | None, list[dict]] = defaultdict(list)  # by licence, those no entry has listed
        # The credits of each batch of a sale now smaller: every listing of it, and how many units are still unused.
        self.cuts: list[dict] = []

        # Rows are told apart by id(), so all are kept: none may be freed and its id used again.
        self._facts = self._declared()
        self._resolve_invoices([fact.row for fact in self._facts])
        self._load_sold()
        self._load_returns()
        self._load_lots()
        # Who lodged first covers first, whatever changes later.
        self._order = list(dict.fromkeys(entry.licence_id for entry in paid.entries))
        self._order += [fact.ledger for fact in self._facts if fact.ledger not in self._order]
        self._order = list(dict.fromkeys(self._order))
        sales = self._group()
        self._find_licences(sales)
        short = {}
        for sale, its in sales.items():
            sold = self._sold_now(sale, its)
            if len({normalize_unit(self.lots[x.lot][1]) for x in (*its, *sold) if x.lot in self.lots}) > 1:
                continue  # bottles against litres: the quantities can't be compared
            self.counted |= {id(fact.row) for fact in its if fact.units > 0}
            self._cover(its, sold)
            if any(units > 0 for units in self._no_longer(its, sold, _ZERO, credited=True).values()):
                short[sale] = its, sold
        waiting = self._waiting([sale[0] for sale in short])
        for sale, (its, sold) in short.items():
            self._list_credits(sale, its, sold, waiting.get(sale, _ZERO))

    # --- what was declared ---------------------------------------------------------------------------

    def _declared(self) -> list[_Fact]:
        facts = []
        for entry in self.paid.entries:
            start = entry.period_start.isoformat()
            for line in (entry.snapshot or {}).get("lines", []):
                for removal in line.get("removals", []):
                    if removal.get("kind") == "sale" and not self.paid.also_lodged(entry, removal):
                        row = {**removal, "product": line.get("product"), "output_id": line.get("output_id")}
                        row |= self._stock.get(id(removal), {})
                        self._row_of[id(row)] = id(removal)
                        facts.append(_Fact(entry.licence_id, start, row, Decimal(str(row["quantity"]))))
        for ledger in self.paid.ledgers:
            for row in self.paid.accounted(ledger):
                if row.get("kind", "sale") == "sale" and not row.get("frozen_basis"):
                    facts.append(_Fact(ledger, row["belongs_to"], row, Decimal(str(row["quantity"]))))
            for row in self.paid.not_credits_now(ledger):
                facts.append(_Fact(ledger, row["belongs_to"], row, -Decimal(str(row["quantity"]))))
        return facts

    def _resolve_invoices(self, facts: list[dict]) -> None:
        """Which invoice each declared sale is, by its id; else by its own sale record; else as ``OldRows`` matched it."""
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
        from app.features.crm.models.xero_invoice import XeroInvoice

        self.invoices: dict[str, XeroInvoice] = {}
        self._by_fact: dict[int, str] = {}
        if not facts:
            return
        unnamed = [fact for fact in facts if not fact.get("invoice_id")]
        records = {as_uuid((fact.get("record") or "").removeprefix("sale:")) for fact in unnamed} - {None}
        by_record = (
            {
                f"sale:{row_id}": invoice_id
                for row_id, invoice_id in self.session.query(
                    SalesFifoAllocation.id, SalesFifoAllocation.xero_invoice_id
                ).filter(SalesFifoAllocation.org_id == self.org_id, SalesFifoAllocation.id.in_(records))
            }
            if records
            else {}
        )
        ids = {fact["invoice_id"] for fact in facts if fact.get("invoice_id")} | set(by_record.values())
        ids |= set(self._old.values()) - {None}
        numbers = {fact["reference"] for fact in unnamed if fact.get("reference")}
        rows = (
            self.session.query(XeroInvoice)
            .filter(
                XeroInvoice.org_id == self.org_id,
                or_(XeroInvoice.xero_invoice_id.in_(ids | numbers), XeroInvoice.invoice_number.in_(numbers)),
            )
            .all()
        )
        known = {row.xero_invoice_id: row for row in rows}
        for fact in facts:
            invoice_id = fact.get("invoice_id") or by_record.get(fact.get("record"))
            row = self._row_of.get(id(fact), id(fact))
            if invoice_id is None and row in self._old:
                invoice_id = self._old[row]
            elif invoice_id is None:
                alike = [r for r in rows if fact.get("reference") in (r.invoice_number, r.xero_invoice_id)]
                if len(alike) == 1:
                    invoice_id = alike[0].xero_invoice_id
            if invoice_id in known:
                self._by_fact[id(fact)] = invoice_id
                self.invoices[invoice_id] = known[invoice_id]

    def _load_sold(self) -> None:
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

        self.sold = defaultdict(list)
        if not self.invoices:
            return
        allocations = self.session.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.org_id == self.org_id,
            SalesFifoAllocation.xero_invoice_id.in_(self.invoices),
            # Sold at a tasting or event: declared when it left, never as this sale.
            SalesFifoAllocation.tasting_allocation_id.is_(None),
        )
        for allocation in allocations.order_by(SalesFifoAllocation.created_at, SalesFifoAllocation.id):
            self.sold[allocation.xero_invoice_id].append(allocation)

    def _load_returns(self) -> None:
        """Units a customer sent back on a sale record that has since gone (a voided sale): {invoice: [(lot, units)]}.

        The return has its own line on the entry for the day it came back, and a destroyed one is no credit at all,
        so neither is a credit again here."""
        from app.features.crm.models.sales_return import SalesReturn

        self.sent_back = defaultdict(list)
        if not self.invoices:
            return
        standing = {a.id for rows in self.sold.values() for a in rows}
        returns = (
            self.session.query(SalesReturn)
            .filter(
                SalesReturn.org_id == self.org_id,
                SalesReturn.xero_invoice_id.in_(self.invoices),
                SalesReturn.allocation_id.isnot(None),
            )
            .all()
        )
        for ret in returns:
            if ret.allocation_id not in standing:
                self.sent_back[ret.xero_invoice_id].append((ret.original_lot_id, Decimal(ret.quantity)))

    def _load_lots(self) -> None:
        lots = {as_uuid(fact.row.get("item_id")) for fact in self._facts} - {None}
        lots |= {a.inventory_item_id for rows in self.sold.values() for a in rows}
        found = self.session.query(InventoryItem.id, InventoryItem.source_output_id, InventoryItem.unit).filter(
            InventoryItem.org_id == self.org_id, InventoryItem.id.in_(lots)
        )
        self.lots = {lot: (output, unit) for lot, output, unit in found} if lots else {}

    def _group(self) -> dict[tuple, list[_Fact]]:
        """``{(invoice, product): what was declared of it}``. The product is the batch's, else as the entry says."""
        sales, unclear = defaultdict(list), set()
        for fact in sorted(self._facts, key=lambda fact: (fact.start, self._order.index(fact.ledger))):
            invoice = self._by_fact.get(id(fact.row))
            if invoice is None or self.invoices[invoice].date is None:
                continue
            fact.lot = as_uuid(fact.row.get("item_id"))
            product = self.lots[fact.lot][0] if fact.lot in self.lots else as_uuid(fact.row.get("output_id"))
            if product is None:
                unclear.add(invoice)
                continue
            sales[(invoice, product)].append(fact)
            if fact.units > 0:
                self.declared_under.setdefault((fact.ledger, invoice, product), fact.start)
        self.on_an_entry = set(sales)
        return {sale: its for sale, its in sales.items() if sale[0] not in unclear}

    # --- what is sold now ----------------------------------------------------------------------------

    def _of_product(self, sale: tuple) -> list:
        return [a for a in self.sold.get(sale[0], []) if self.lots.get(a.inventory_item_id, (None,))[0] == sale[1]]

    def _find_licences(self, sales: dict) -> None:
        """Which licence each sale record left, and which were recorded since their period was lodged or are in one still
        open. A record of a batch no entry named counts only if it left a licensed area: any other is stock already moved
        out when it was sold, and its duty was due when it moved."""
        self._licence: dict[str, UUID | None] = {}
        self._since: set[str] = set()
        for ledger in self.paid.ledgers:
            for period in self.paid.lodged(ledger):
                self._since |= {r.record for r in period.late}
                for r in period.removals:
                    if r.kind == "sale" and (ledger is not None or r.record not in self._licence):
                        self._licence[r.record] = self.paid.left_under(ledger, r)
        by_licence, days = any(ledger is not None for ledger in self.paid.ledgers), set()
        for sale, its in sales.items():
            lots = {fact.lot for fact in its}
            for a in self._of_product(sale):
                named = None in lots or a.inventory_item_id in lots
                if (by_licence or not named) and f"sale:{a.id}" not in self._licence.keys() | self._since:
                    days.add(self.invoices[sale[0]].date)
        for r, licence in self.paid.open_sales(days):
            self._licence[r.record] = self.paid.left_under(licence, r)
            self._since.add(r.record)
        # Sold on a day no licence covered the place: on no licence's entry, though one lodged as one site can have it.
        self._uncovered = {r.record for r in self.paid.uncovered_sales(days)}
        self._since |= self._uncovered

    def _sold_now(self, sale: tuple, its: list[_Fact]) -> list[_Sold]:
        lots, records = defaultdict(list), {fact.row.get("record") for fact in its}
        for fact in its:
            lots[fact.lot].append(fact.ledger)

        def licence(lot):
            """Of units no licence covers now: the one that declared the batch."""
            return (lots.get(lot) or lots.get(None) or [None])[0]

        sold = [
            _Sold(None, lot, units, licence(lot), (0,))
            for lot, units in self.sent_back.get(sale[0], [])
            if (None in lots or lot in lots) and self.lots.get(lot, (sale[1],))[0] == sale[1]
        ]
        for a in self._of_product(sale):
            record, lot = f"sale:{a.id}", a.inventory_item_id
            if None in lots or lot in lots or record in self._licence.keys() | self._since:
                last = (1, record not in records, record in self._since)
                its_own = _UNLICENSED if record in self._uncovered and lot not in lots else licence(lot)
                sold.append(_Sold(record, lot, Decimal(a.quantity), self._licence.get(record, its_own), last))
        return sorted(sold, key=lambda x: x.last)

    # --- one against the other -----------------------------------------------------------------------

    def _covers(self, its: list[_Fact], sold: list[_Sold], credited: bool) -> tuple[dict, dict]:
        """``({licence: units it declared}, {licence: how many of them are still sold})``. ``credited``: counting those
        whose duty no longer counts."""
        declared: dict = defaultdict(lambda: _ZERO)
        for fact in its:
            if fact.units > 0 or not credited:
                declared[fact.ledger] += fact.units
        out, free = {}, sum((x.units for x in sold), _ZERO)
        for ledger in self._order:
            if ledger in declared:
                most = sum((x.units for x in sold if x.covered_by(ledger)), _ZERO)
                out[ledger] = max(min(declared[ledger], most, free), _ZERO)
                free -= out[ledger]
        return declared, out

    def _cover(self, its: list[_Fact], sold: list[_Sold]) -> None:
        """Take what was declared off what is sold. What a licence declared goes first, having the fewest it can cover;
        how many was settled in the order they were lodged."""
        declared, covers = self._covers(its, sold, credited=False)
        for x in sold:
            x.left = x.units
        for ledger in sorted(covers, key=lambda ledger: (ledger is None, self._order.index(ledger))):
            batches: dict = defaultdict(lambda: _ZERO)
            for fact in its:
                if fact.ledger == ledger:
                    batches[fact.lot] += fact.units
            spare = covers[ledger]
            # Those only it can cover first, so the others are left for whoever else declared some.
            for its_own, same_batch in ((True, True), (True, False), (False, True), (False, False)):
                for x in sold:
                    if (x.licence == ledger) != its_own or not x.covered_by(ledger):
                        continue
                    units = max(min(x.left, spare, batches[x.lot] if same_batch else spare), _ZERO)
                    batches[x.lot] -= units
                    x.left -= units
                    spare -= units
        total = max(sum(declared.values(), _ZERO), _ZERO)
        for x in sold:
            if x.record is not None:
                self.left[x.record] = x.left
                if x.left > 0 and total > 0:
                    self.already[x.record] = _text(total)

    def _no_longer(self, its: list[_Fact], sold: list[_Sold], waiting: Decimal, credited: bool) -> dict:
        """``{licence: units it declared that are no longer sold}``. ``waiting``: units sold whose batch isn't chosen."""
        declared, covers = self._covers(its, sold, credited)
        out = {}
        for ledger, units in covers.items():
            over = max(declared[ledger] - units, _ZERO)
            out[ledger] = max(over - waiting, _ZERO)
            waiting -= over - out[ledger]
        return out

    def _list_credits(self, sale: tuple, its: list[_Fact], sold: list[_Sold], waiting: Decimal) -> None:
        """What each licence declared beyond what is sold is a credit of one of its batches. A unit an entry has listed
        already stays that credit; any more are of the batches the sale now has fewer from."""
        gross = self._no_longer(its, sold, waiting, credited=True)
        still = self._no_longer(its, sold, waiting, credited=False)
        total = sum((fact.units for fact in its if fact.units > 0), _ZERO)
        for ledger, over in gross.items():
            entered: dict = defaultdict(lambda: _ZERO)
            used: dict = defaultdict(lambda: _ZERO)  # claimed back, or used since by bottles sold as something else
            for fact in its:
                if fact.ledger == ledger:
                    (entered if fact.units > 0 else used)[fact.lot] += abs(fact.units)
            here: dict = defaultdict(lambda: _ZERO)
            for x in sold:
                here[x.lot] += x.units if x.covered_by(ledger) else _ZERO
            listings = {
                lot: self.paid.cut_listings(ledger).get((sale[0], str(lot) if lot else None), []) for lot in entered
            }
            listed = {lot: sum((Decimal(str(r["quantity"])) for r in rows), _ZERO) for lot, rows in listings.items()}
            for lot, units in _spread(over, entered, here, listed).items():
                if (more := units - listed[lot]) > 0:
                    facts = [f for f in its if f.ledger == ledger and f.lot == lot and f.units > 0]
                    row = self._credit(sale, facts, its, more, total)
                    same = [r for r in listings[lot] if r["belongs_to"] == row["belongs_to"]]
                    row["record"] = cut_record(row, sum((Decimal(str(r["quantity"])) for r in same), _ZERO))
                    listings[lot] = [*listings[lot], row]
                    listed[lot] = units
                    self.credits[ledger].append(row)
            unused = {lot: max(listed[lot] - used[lot], _ZERO) for lot in entered}
            for lot, units in _spread(still.get(ledger, _ZERO), unused, here, {}).items():
                if units > 0:
                    self.cuts.append({"listings": listings[lot], "available": units})

    def _credit(self, sale: tuple, facts: list[_Fact], its: list[_Fact], units: Decimal, declared: Decimal) -> dict:
        from app.features.compliant.modules.nz_alcohol.excise import period_label

        first, lot = facts[0], facts[0].lot
        quantity = sum((fact.units for fact in facts), _ZERO)
        # The alcohol as it was declared, not as the batch reads today.
        lal = sum((Decimal(str(fact.row["lal"])) for fact in facts), _ZERO) * units / quantity
        ends = {e.period_start.isoformat(): e.period_end for e in self.paid.entries if e.licence_id == first.ledger}
        # The first of this licence's entries with the sale.
        origin = next((f for f in its if f.ledger == first.ledger and f.start in ends), first)
        if origin.start in ends:
            label = period_label(date.fromisoformat(origin.start), ends[origin.start] + timedelta(days=1))
        else:
            label = origin.row["belongs_to_label"]
        return {
            "kind": REDUCED,
            "belongs_to": origin.start,
            "belongs_to_label": label,
            "product": first.row["product"],
            "output_id": first.row.get("output_id"),
            "item_id": str(lot) if lot else None,
            "invoice_id": sale[0],
            "quantity": _text(units),
            "declared": _text(declared),
            "unit": self.lots[lot][1] if lot in self.lots else "",
            "date": first.row["date"],
            "reference": first.row["reference"],
            "lal": _text(lal.quantize(Decimal("0.0001"), ROUND_HALF_UP)),
        }

    def _waiting(self, invoice_ids: list[str]) -> dict[tuple, Decimal]:
        """Units still sold but waiting for someone to choose their batch, by (invoice, product): not a smaller sale."""
        dates = [self.invoices[i].date for i in invoice_ids]
        if not dates:
            return {}
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        out = defaultdict(lambda: _ZERO)
        for line in SalesTraceabilityService(self.session).sales_without_stock(self.org_id, since=min(dates)):
            out[(line["xero_invoice_id"], line["source_output_id"])] += line["units"]
        return out
