"""Which invoice each sale on an old excise entry is (WB EXCISE-REDATED-SALE-LOST).

Entries lodged before 24 December 2026 name a sale by its invoice number, and a number can be changed in Xero: nothing
in biz-e keeps the old one. So a number alone never proves that a sale is, or isn't, on such an entry. A row is matched
to an invoice only when nothing else could be meant:

- the invoice still has that number and the same batch, day and quantity;
- or it has another number now, and is the only one with the batch, day and quantity (two alike can stand for each
  other: the units are the same);
- or it still has that number and sold the same product, and nothing else fits: the sale was edited since.

A bottle is declared once, so units of a sale that another entry has already, by the invoice's id or by such a match,
can't be this row's as well: an invoice with too few others isn't matched to it.

Otherwise the row is in ``doubt``. A sale it could be is never charged for on a guess: ``could_be`` says so, and
``excise.settle_late`` lists it, with its duty, for a person to check."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.product_profiles import as_uuid


@dataclass(frozen=True)
class _Sale:
    """Units one invoice took from one batch, in a record that still stands."""

    record: str
    invoice: str
    lot: UUID
    quantity: Decimal
    at: datetime


@dataclass(frozen=True)
class _Lot:
    batch: str | None
    product: UUID | None
    products: frozenset  # its product's id, and its name for rows that only have that


@dataclass
class _Entry:
    lodged: ExciseLodgement
    at: datetime
    on_it: set[str] = field(default_factory=set)  # the invoices its rows are
    doubt: list[dict] = field(default_factory=list)  # rows that could be more than one sale, or none now known
    edited: list[dict] = field(default_factory=list)  # rows matched by number alone
    unnamed: set[str] = field(default_factory=set)  # invoices on it, for a product nothing says
    refused: set[str] = field(default_factory=set)  # invoices with a row's number, but too few units left to be it


def _text(value: Decimal) -> str:
    return f"{value.normalize():f}"


class OldRows:
    """Every sale row without its invoice's id, across all of an organisation's lodged entries."""

    def __init__(self, session: Session, org_id: UUID, entries: list):
        self.session, self.org_id = session, org_id
        # {id() of the row in its snapshot: the invoice it is, or None}
        self.invoice_of: dict[int, str | None] = {}
        # {the same id(): the batch and product it was, where the row doesn't name them by id}
        self.stock_of: dict[int, dict] = {}
        self.entries: dict[UUID, _Entry] = {}
        # Invoices an entry has listed to check.
        self._asked = {row.get("invoice_id") for e in entries for row in (e.snapshot or {}).get("to_check", [])}
        rows = {}
        for entry in entries:
            if entry.created_at is not None and (found := self._rows(entry.snapshot or {})):
                rows[entry.id] = found
        if not rows:
            return
        self._load(rows)
        self._numbers_since(entries)
        self._used = self._named_units(entries)
        self._more_of = self._said_to_have(entries)
        waiting = []
        for entry in entries:
            if entry.id in rows:
                known = self.entries[entry.id] = _Entry(entry, entry.created_at)
                by_number = defaultdict(list)
                for row in rows[entry.id]:
                    by_number[row.get("reference")].append(row)
                waiting.append((known, by_number, self._unchanged(known, by_number)))
        # Every sale that is plainly on an entry first, so none is guessed to be on another.
        self._plainly = {invoice for _known, _by_number, found in waiting for invoice in found.values()}
        for known, by_number, found in waiting:
            self._match(known, by_number, found)

    @staticmethod
    def _rows(snapshot: dict) -> list[dict]:
        from app.features.compliant.modules.nz_alcohol.late_removals import in_total

        named = [
            (row, line)
            for line in snapshot.get("lines", [])
            for row in line.get("removals", [])
            if row.get("kind") == "sale"
        ]
        named += [(a, a) for a in snapshot.get("adjustments", []) if a.get("kind", "sale") == "sale" and in_total(a)]
        return [
            {"id": id(row), **row, "names": {line.get("output_id"), line.get("product")} - {None}}
            for row, line in named
            if not row.get("invoice_id")
        ]

    # --- what there is to match -----------------------------------------------------------------------

    def _load(self, rows: dict) -> None:
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
        from app.features.crm.models.xero_invoice import XeroInvoice

        sales = self.session.query(
            SalesFifoAllocation.id,
            SalesFifoAllocation.xero_invoice_id,
            SalesFifoAllocation.inventory_item_id,
            SalesFifoAllocation.quantity,
            SalesFifoAllocation.created_at,
        ).filter(SalesFifoAllocation.org_id == self.org_id, SalesFifoAllocation.tasting_allocation_id.is_(None))
        self.sales = defaultdict(list)
        for row_id, invoice, lot, quantity, at in sales:
            self.sales[invoice].append(_Sale(f"sale:{row_id}", invoice, lot, Decimal(str(quantity)), at))
        self.invoices = {
            row.xero_invoice_id: row
            for row in self.session.query(
                XeroInvoice.xero_invoice_id,
                XeroInvoice.invoice_number,
                XeroInvoice.date,
                XeroInvoice.created_at,
                XeroInvoice.updated_at,
            ).filter(XeroInvoice.org_id == self.org_id)
        }
        self.numbered = defaultdict(list)
        for invoice in self.invoices.values():
            for number in {invoice.invoice_number, invoice.xero_invoice_id} - {None}:
                self.numbered[number].append(invoice.xero_invoice_id)
        lots = {sale.lot for found in self.sales.values() for sale in found}
        named = [row for found in rows.values() for row in found]
        lots |= {as_uuid(row.get("item_id")) for row in named} - {None}
        names = {name for row in named if not row.get("item_id") for name in row["names"]}
        self.lots = {
            lot.id: _Lot(
                lot.supplier_batch_number or (lot.extra_data or {}).get("batch_number"),
                lot.source_output_id,
                frozenset({str(lot.source_output_id), lot.name}),
            )
            for lot in self.session.query(
                InventoryItem.id,
                InventoryItem.supplier_batch_number,
                InventoryItem.extra_data,
                InventoryItem.source_output_id,
                InventoryItem.name,
            ).filter(
                InventoryItem.org_id == self.org_id, or_(InventoryItem.id.in_(lots), InventoryItem.name.in_(names))
            )
        }

    def _numbers_since(self, entries: list) -> None:
        """What later entries say, which name both the invoice and its number then: closer to the truth than today's."""
        since: dict[str, str] = {}  # {invoice: its number when an entry first named it}
        for entry in sorted(entries, key=lambda e: e.created_at or datetime.max.replace(tzinfo=UTC)):
            snapshot = entry.snapshot or {}
            named = [row for line in snapshot.get("lines", []) for row in line.get("removals", [])]
            for row in [*named, *snapshot.get("adjustments", []), *snapshot.get("returns", [])]:
                if row.get("invoice_id") and row.get("reference"):
                    since.setdefault(row["invoice_id"], row["reference"])
        then = defaultdict(list)
        for invoice, number in since.items():
            if invoice in self.invoices:
                then[number].append(invoice)
        for number, holders in self.numbered.items():
            self.numbered[number] = [i for i in holders if since.get(i, number) == number]
        for number, holders in then.items():
            self.numbered[number] = holders

    @staticmethod
    def _named_units(entries: list) -> dict[str, Decimal]:
        """``{invoice: units}`` that entries declared of it by its id."""
        from app.features.compliant.modules.nz_alcohol.late_removals import in_total

        used: dict[str, Decimal] = defaultdict(Decimal)
        for entry in entries:
            snapshot = entry.snapshot or {}
            named = [row for line in snapshot.get("lines", []) for row in line.get("removals", [])]
            named += [a for a in snapshot.get("adjustments", []) if in_total(a)] + snapshot.get("duty_paid", [])
            for row in named:
                if row.get("kind", "sale") == "sale" and row.get("invoice_id"):
                    used[row["invoice_id"]] += Decimal(str(row["quantity"]))
        return used

    @staticmethod
    def _said_to_have(entries: list) -> set[tuple]:
        """``{(invoice, start of a period)}`` where a later entry carried more units of a sale that period had."""
        return {
            (row["invoice_id"], row.get("belongs_to"))
            for entry in entries
            for row in (entry.snapshot or {}).get("adjustments", [])
            if row.get("invoice_id") and row.get("already_declared")
        }

    def _has_left(self, invoice: str, rows: list[dict], entry: _Entry) -> bool:
        """Whether the invoice has units for these rows beyond those another entry has, or a later entry says it had."""
        used = self._used.get(invoice)
        if not used or (invoice, entry.lodged.period_start.isoformat()) in self._more_of:
            return True
        sold = sum((sale.quantity for sale in self.sales.get(invoice, [])), Decimal("0"))
        return sold - used >= sum(Decimal(row.get("quantity") or 1) for row in rows)

    # --- comparing ------------------------------------------------------------------------------------

    def _same_product(self, row: dict, lot: UUID) -> bool:
        """True too when the row doesn't say: it could be."""
        its = self.lots.get(as_uuid(row.get("item_id")))
        names = row["names"] | (its.products if its else frozenset())
        return not names or lot not in self.lots or bool(names & self.lots[lot].products)

    def _same_batch(self, row: dict, lot: UUID) -> bool:
        if row.get("item_id"):
            return as_uuid(row["item_id"]) == lot
        batch = self.lots[lot].batch if lot in self.lots else None
        return self._same_product(row, lot) and (not row.get("batch") or row["batch"] == batch)

    @staticmethod
    def _exact(row: dict) -> bool:
        """Whether the row says enough to tell one sale from another."""
        return bool((row.get("item_id") or row.get("batch")) and row.get("quantity") and row.get("date"))

    def _fits(self, rows: list[dict], invoice: str, at: datetime) -> bool:
        """Whether every row is a sale of this invoice that stood when the entry was lodged, unchanged since."""
        day = self.invoices[invoice].date
        left = [sale for sale in self.sales.get(invoice, []) if sale.at <= at]
        for row in rows:
            if not self._exact(row) or day is None or row["date"] != day.isoformat():
                return False
            same = next(
                (s for s in left if s.quantity == Decimal(row["quantity"]) and self._same_batch(row, s.lot)), None
            )
            if same is None:
                return False
            left.remove(same)
        return True

    # --- matching one entry ---------------------------------------------------------------------------

    def _unchanged(self, entry: _Entry, by_number: dict) -> dict[str, str]:
        """``{number: invoice}`` for rows an invoice with that number still fits, or whose own sale record stands."""
        standing = {sale.record: sale.invoice for found in self.sales.values() for sale in found}
        found: dict[str, str] = {}
        for number, group in by_number.items():
            recorded = {standing[row["record"]] for row in group if row.get("record") in standing}
            fits = [i for i in self.numbered.get(number, []) if self._fits(group, i, entry.at)]
            if len(recorded) == 1:
                found[number] = recorded.pop()
            elif len(fits) == 1 and self._has_left(fits[0], group, entry):
                found[number] = fits[0]
            elif len(fits) == 1:
                entry.refused.add(fits[0])
        return found

    def _match(self, entry: _Entry, by_number: dict, found: dict[str, str]) -> None:
        renamed, doubted = self._renamed(entry, by_number, found)
        found |= renamed
        for number, invoice in renamed.items():
            self._used[invoice] += sum(Decimal(row["quantity"]) for row in by_number[number])
        for number, group in by_number.items():
            edited = False
            if number not in found and number not in doubted:
                now = [i for i in self.numbered.get(number, []) if i not in found.values()]
                if len(now) == 1 and self._could_be_edited(group, now[0], entry.at):
                    if self._has_left(now[0], group, entry):
                        found[number], edited = now[0], True
                    else:
                        entry.refused.add(now[0])
            for row in group:
                self.invoice_of[row["id"]] = found.get(number)
                self.stock_of[row["id"]] = stock = self._stock(row, found.get(number), entry.at)
                if number in found and not (row.get("item_id") or row.get("output_id") or stock):
                    entry.unnamed.add(found[number])
            if number not in found:
                entry.doubt += group
            elif edited:
                entry.edited += group
        entry.on_it = set(found.values())

    def _stock(self, row: dict, invoice: str | None, at: datetime) -> dict:
        """The one batch it can have been, by the invoice's own sale or else by its batch number; else the product."""
        if row.get("item_id"):
            return {}
        sold = {
            s.lot
            for s in self.sales.get(invoice, [])
            if s.at <= at and s.quantity == Decimal(row["quantity"]) and self._same_batch(row, s.lot)
        }
        lots = sold if len(sold) == 1 else {lot for lot in self.lots if row["names"] and self._same_batch(row, lot)}
        products = {self.lots[lot].product for lot in lots if lot in self.lots}
        if len(products) != 1 or None in products:
            return {}
        return {"output_id": str(products.pop()), **({"item_id": str(lots.pop())} if len(lots) == 1 else {})}

    def _could_be_edited(self, rows: list[dict], invoice: str, at: datetime) -> bool:
        """Whether an invoice with the rows' number now can be theirs: voided, or its stock taken again since (then the
        product is all there is to go by), or the very same stock with another date."""
        if self.invoices[invoice].created_at > at:
            return False
        sales = self.sales.get(invoice, [])
        return not sales or any(
            self._same_product(row, sale.lot)
            if sale.at > at
            else self._same_batch(row, sale.lot) and row.get("quantity") in (None, _text(sale.quantity))
            for row in rows
            for sale in sales
        )

    def _renamed(self, entry: _Entry, by_number: dict, found: dict) -> tuple[dict[str, str], set[str]]:
        """``({number on the entry: the invoice it is now}, numbers in doubt)``, for invoices given another number."""
        taken = set(found.values())
        waiting = {number: rows for number, rows in by_number.items() if number not in found}
        fitting = {
            number: [
                i
                for i in self.sales
                if i in self.invoices
                and i not in taken | self._plainly
                and self._fits(rows, i, entry.at)
                and self._has_left(i, rows, entry)
            ]
            for number, rows in waiting.items()
        }
        alike = defaultdict(list)  # numbers whose rows the very same invoices fit stand for each other
        for number, invoices in sorted(fitting.items(), key=lambda item: str(item[0])):
            if invoices:
                alike[tuple(sorted(invoices))].append(number)
        uses = defaultdict(int)
        for invoices in alike:
            for invoice in invoices:
                uses[invoice] += 1
        pairs, doubted = {}, set()
        for invoices, numbers in alike.items():
            if len(invoices) <= len(numbers) and all(uses[i] == 1 for i in invoices):
                pairs |= dict(zip(numbers, invoices, strict=False))
            else:
                doubted |= set(numbers)
        # An invoice with this number now must itself be another row, and the paired one's own number accounted for.
        while True:
            matched = set(pairs.values()) | taken
            wrong = {
                number
                for number, invoice in pairs.items()
                if any(
                    other not in matched and self._could_be_edited(waiting[number], other, entry.at)
                    for other in self.numbered.get(number, [])
                )
                or any(own in waiting and own not in pairs for own in self._numbers(invoice))
            }
            if not wrong:
                return pairs, doubted
            for number in wrong:
                doubted |= {number, *(self._numbers(pairs.pop(number)) & waiting.keys())}

    def _numbers(self, invoice: str) -> set[str]:
        return {self.invoices[invoice].invoice_number, invoice} - {None}

    # --- what a sale could be -------------------------------------------------------------------------

    def on_entry(self, entry_id: UUID, invoice: str) -> bool:
        return entry_id in self.entries and invoice in self.entries[entry_id].on_it

    def still_asked(self, invoice: str) -> bool:
        """Whether part of a sale another entry has can be one of these rows too: a row has its number, though too few of
        its units are left to be sure, or an entry has listed it to check already."""
        return invoice in self._asked or any(invoice in entry.refused for entry in self.entries.values())

    def could_be(self, removal, moved: bool = False) -> ExciseLodgement | None:
        """The entry ``_could_be`` finds, or None."""
        found = self._could_be(removal, moved)
        return found[0] if found else None

    def _could_be(self, removal, moved: bool) -> tuple[ExciseLodgement, list[dict]] | None:
        """An entry that may have this sale under another number, with the rows that may be it (none when it has the
        sale's own number, for a product it doesn't name), or None. ``moved``: the sale is dated in a month of its own, whose entry would charge for it anyway: then a row that was matched to an
        edited sale doesn't count, or every sale edited in its own month would be questioned."""
        invoice = self.invoices.get(removal.invoice_id) if self.entries else None
        if removal.kind != "sale" or invoice is None:
            return None
        for entry in self.entries.values():
            stood = removal.recorded_at is not None and removal.recorded_at <= entry.at
            if invoice.created_at > entry.at or (stood and invoice.updated_at <= entry.at):
                continue
            if removal.invoice_id in entry.on_it:
                here = entry.lodged.period_start <= removal.occurred_on <= entry.lodged.period_end
                if removal.invoice_id in entry.unnamed and not (stood and here):
                    return entry.lodged, []
                continue

            def same(row, stood=stood):
                if not stood:  # its stock was taken again since, maybe from another batch and in another amount
                    return self._same_product(row, removal.item.id)
                quantity = row.get("quantity")
                return self._same_batch(row, removal.item.id) and (
                    not quantity or Decimal(quantity) == removal.quantity
                )

            rows = [row for row in entry.doubt if same(row)]
            rows += [row for row in entry.edited if not (moved and self._exact(row)) and same(row)]
            if rows:
                return entry.lodged, rows
        return None

    def holds(self, removal) -> Decimal | None:
        """The most units one of the rows ``could_be`` found has: None when none says how many it is for."""
        _entry, rows = self._could_be(removal, moved=False) or (None, [])
        units = [Decimal(row["quantity"]) for row in rows if row.get("quantity")]
        return max(units) if units and len(units) == len(rows) else None
