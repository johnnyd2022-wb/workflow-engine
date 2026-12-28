"""What a lodged excise entry already declared of each sale, against what that sale is now (wb EXCISE-LATE-GAPS).

A sale can change after its period is lodged: the invoice's quantity goes up or down, or it is voided. Its stock is
then put back and taken again in new records, so the whole sale looks newly recorded. Only the difference is:

- **More now than declared:** the extra units are owed, and carried into the next entry.
- **Fewer now than declared:** a possible duty credit, listed beside the returns. Never taken off what is owed. Its
  bottles are back in stock with their duty paid (``duty_paid``), so if the sale goes back up they owe nothing again,
  unless they were claimed back or sold as something else meanwhile.
- **The same:** nothing, whichever batch the bottles now come from.

A sale is one invoice's units of one product. The invoice and the product are matched by id; an entry lodged before
entries kept the invoice's id is matched by ``OldRows``. Whatever can't be matched is
left to ``excise._still_owed``. Lodged entries are only read here, never changed.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.utils.unit_conversion import normalize_unit
from app.features.compliant.product_profiles import as_uuid

REDUCED = "sale_reduced"
CUT = "cut:"
WAITING = "waiting"
_ZERO = Decimal("0")


def _text(value: Decimal) -> str:
    return f"{value.normalize():f}"


def cut_record(row: dict, listed_before: Decimal) -> str:
    """The id of one listing of a cut sale. Cut again later, the further units are a listing of their own."""
    return f"{CUT}{row['belongs_to']}:{row['invoice_id']}:{row['item_id']}:{_text(listed_before)}"


def listing_key(row: dict) -> tuple:
    return row["belongs_to"], row.get("invoice_id"), row.get("item_id")


class DeclaredSales:
    """The sales in one licence's lodged entries, and what the same sales are now. Read once for a whole draft."""

    def __init__(
        self,
        session: Session,
        org_id: UUID,
        lodgements: list,
        carried: list[dict],
        credited: list[dict],
        listings: dict[tuple, list[dict]],
        old_rows,
        elsewhere=None,
        before: dict[tuple, dict] | None = None,
    ):
        """``carried``: units declared on another entry, or dealt with without one. ``credited``: declared units whose
        duty no longer counts for the sale. ``listings``: the credits lodged entries have listed, by ``listing_key``.
        ``elsewhere``: whether another entry settles a sale these declared too, when there can be one. ``before``: the
        units still sold that another ledger's entries declared first (``DutyPaid.standing_before``)."""
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

        self.session, self.org_id = session, org_id
        self._old, stock, self._row_of = old_rows.invoice_of, old_rows.stock_of, {}
        self.listings, self.before = listings, before or {}
        # {sale: {lot: units}}: what is still sold of what these entries declared. ``WAITING`` is its lot when no batch
        # is chosen yet.
        self.standing: dict[tuple, dict] = {}
        # The credits of each lot of a sale now smaller: every listing of it, and how many units are still unused.
        self.cuts: list[dict] = []
        # {period start: [(sign, fact)]}: declared in the period's own entry or carried into a later one, less
        # those whose duty no longer counts for the sale.
        self.facts: dict[str, list[tuple[int, dict]]] = defaultdict(list)
        for lodgement in lodgements:
            start = lodgement.period_start.isoformat()
            for line in (lodgement.snapshot or {}).get("lines", []):
                for removal in line.get("removals", []):
                    if removal.get("kind") == "sale" and not (elsewhere and elsewhere(removal)):
                        fact = {**removal, "product": line.get("product"), "output_id": line.get("output_id")}
                        fact |= stock.get(id(removal), {})
                        self._row_of[id(fact)] = id(removal)
                        self.facts[start].append((1, fact))
        for adjustment in carried:
            if adjustment.get("kind", "sale") == "sale" and not adjustment.get("frozen_basis"):
                self.facts[adjustment["belongs_to"]].append((1, adjustment))
        for credit in credited:
            self.facts[credit["belongs_to"]].append((-1, credit))

        facts = [fact for period in self.facts.values() for _, fact in period]
        self._resolve_invoices(facts, SalesFifoAllocation)
        self.sold = defaultdict(list)
        if self.invoices:
            allocations = (
                session.query(SalesFifoAllocation)
                .filter(
                    SalesFifoAllocation.org_id == org_id,
                    SalesFifoAllocation.xero_invoice_id.in_(self.invoices),
                    # Sold at a tasting or event: declared when it left, never as this sale.
                    SalesFifoAllocation.tasting_allocation_id.is_(None),
                )
                .all()
            )
            for allocation in allocations:
                self.sold[allocation.xero_invoice_id].append(allocation)
        self._load_returns()
        lots = {as_uuid(fact.get("item_id")) for fact in facts} - {None}
        lots |= {a.inventory_item_id for rows in self.sold.values() for a in rows}
        self.lots = (
            {
                lot: (output, unit)
                for lot, output, unit in session.query(
                    InventoryItem.id, InventoryItem.source_output_id, InventoryItem.unit
                ).filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(lots))
            }
            if lots
            else {}
        )

        self._group_sales(lodgements)

    def _resolve_invoices(self, facts: list[dict], allocations) -> None:
        """Which invoice each declared sale is, by its id; else by its own sale record; else as ``OldRows`` matched it."""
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
                for row_id, invoice_id in self.session.query(allocations.id, allocations.xero_invoice_id).filter(
                    allocations.org_id == self.org_id, allocations.id.in_(records)
                )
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

    def _product(self, fact: dict) -> UUID | None:
        """The product by the lot sold, else as the entry recorded it."""
        lot = self.lots.get(as_uuid(fact.get("item_id")))
        return lot[0] if lot else as_uuid(fact.get("output_id"))

    def _group_sales(self, lodgements):
        """Compare a sale once across this licence's entries, even after repeated date changes."""
        self.groups = defaultdict(lambda: defaultdict(list))
        self.origins = {}
        self.open_dates = set()
        self.open_units = {}
        entries = {e.period_start.isoformat(): e for e in lodgements}
        unclear = set()
        for start, facts in sorted(self.facts.items()):
            if start not in entries:
                continue
            for sign, fact in facts:
                invoice = self._by_fact.get(id(fact))
                if invoice is None or (day := self.invoices[invoice].date) is None:
                    continue
                product = self._product(fact)
                if product is None:
                    unclear.add(invoice)
                    continue
                key = invoice, product
                origin = self.origins.setdefault(key, entries[start])
                destination = next((e for e in lodgements if e.period_start <= day <= e.period_end), None)
                if destination is None:
                    self.open_dates.add(day)
                self.groups[(destination or origin).period_start][key].append((sign, fact))
        for groups in self.groups.values():
            for key in list(groups):
                if key[0] in unclear:
                    del groups[key]

    def settle(
        self, lodgement, removals: list, late: list, open_sales: list
    ) -> tuple[list, dict, list[dict], set[int]]:
        """``(late, already, credits, matched)`` for one lodged period, given every removal in it now.

        ``late`` with each sale the entry declared cut to the units it didn't; ``already`` the units it did, by the
        record of each one cut; ``credits`` the sales now smaller than declared; ``matched`` the ``id()`` of the
        carried adjustments counted here."""
        groups = self.groups[lodgement.period_start]
        moved = [r for r in open_sales if (r.invoice_id, r.item.source_output_id) in groups]
        late_records = {r.record for r in late + moved}
        now = defaultdict(list)
        for removal in removals + moved:
            if removal.kind == "sale" and removal.invoice_id:
                now[(removal.invoice_id, removal.item.source_output_id)].append(removal)
        settled, matched, credits = {}, set(), []
        already = {}
        short = []
        for key, facts in groups.items():
            lots = {as_uuid(fact.get("item_id")) for _, fact in facts}
            declared, entered = defaultdict(lambda: _ZERO), defaultdict(lambda: _ZERO)
            for sign, fact in facts:
                declared[as_uuid(fact.get("item_id"))] += sign * Decimal(str(fact["quantity"]))
                if sign > 0:
                    entered[as_uuid(fact.get("item_id"))] += Decimal(str(fact["quantity"]))
            # What the sale is now. A lot this entry declared counts wherever it has been moved since; another lot
            # counts only if the sale took it since, from this licence's area.
            standing = defaultdict(lambda: _ZERO)
            for a in self.sold.get(key[0], []):
                if self.lots.get(a.inventory_item_id, (None,))[0] != key[1]:
                    continue
                if None in lots or a.inventory_item_id in lots or f"sale:{a.id}" in late_records:
                    standing[a.inventory_item_id] += Decimal(a.quantity)
            for lot, units in self.sent_back.get(key[0], []):
                if None in lots or lot in lots:
                    standing[lot] += units
            if len({normalize_unit(self.lots[lot][1]) for lot in (*declared, *standing) if lot in self.lots}) > 1:
                continue  # bottles against litres: the quantities can't be compared
            matched |= {id(fact) for _, fact in facts}
            settled[key] = []
            total = sum(declared.values(), _ZERO)
            now_sold = sum(standing.values(), _ZERO)
            change = now_sold - total
            # Another ledger's entries declared some of this first, so they don't stand for what this one did.
            ours = self._not_theirs(key, standing)
            self.standing[key] = self._take(ours, entered)
            if sum(ours.values(), _ZERO) < sum(entered.values(), _ZERO):
                short.append((key, facts, declared, entered, ours))
            if change < 0:
                continue
            seen = {fact.get("record") for _, fact in facts}
            room = {lot: units - declared.get(lot, _ZERO) for lot, units in standing.items()}
            for r in sorted(now[key], key=lambda r: (r.record in seen, r.record not in late_records)):
                units = min(r.quantity, room.get(r.item.id, _ZERO), change)
                if units > 0:
                    settled[key].append(replace(r, quantity=units))
                    room[r.item.id] -= units
                    change -= units
                    if total > 0:
                        already[r.record] = _text(total)
        waiting = self._waiting([key[0] for key, *_ in short])
        for key, facts, declared, entered, standing in short:
            still = max(waiting.get(key, _ZERO) - self.before.get(key, {}).get(WAITING, _ZERO), _ZERO)
            missing = sum(entered.values(), _ZERO) - sum(standing.values(), _ZERO)
            self.standing[key][WAITING] = min(still, missing)

            def fewer(of, key=key, facts=facts, standing=standing, still=still):
                units = sum(of.values(), _ZERO) - sum(standing.values(), _ZERO) - still
                return self._credits(self.origins[key], facts, of, standing, units)

            unused = {row["item_id"]: Decimal(row["quantity"]) for row in fewer(declared)}
            for row in fewer(entered):
                listed = list(self.listings.get(listing_key(row), []))
                before = sum((Decimal(str(r["quantity"])) for r in listed), _ZERO)
                more = Decimal(row["quantity"]) - before
                if more > 0:
                    lal = Decimal(row["lal"]) * more / Decimal(row["quantity"])
                    row = {
                        **row,
                        "quantity": _text(more),
                        "lal": _text(lal.quantize(Decimal("0.0001"), ROUND_HALF_UP)),
                        "record": cut_record(row, before),
                    }
                    credits.append(row)
                    listed.append(row)
                self.cuts.append({"listings": listed, "available": unused.get(row["item_id"], _ZERO)})

        # Open destinations bill their own increase at their own rate, outside late adjustments.
        for r in moved:
            key = r.invoice_id, r.item.source_output_id
            if key in settled:
                self.open_units[r.record] = _ZERO
        kept = [r for r in late if r.kind != "sale" or (r.invoice_id, r.item.source_output_id) not in settled]
        for rows in settled.values():
            for r in rows:
                if r.record in self.open_units:
                    self.open_units[r.record] = r.quantity
                else:
                    kept.append(r)
        return kept, already, credits, matched

    def _not_theirs(self, key: tuple, standing: dict) -> dict:
        """``standing`` less the units another ledger's entries account for: of the same lot, then of any."""
        left, spare = dict(standing), _ZERO
        for lot, units in self.before.get(key, {}).items():
            taken = _ZERO if lot == WAITING else min(units, left.get(lot, _ZERO))
            if taken:
                left[lot] -= taken
            spare += _ZERO if lot == WAITING else units - taken
        for lot in left:
            taken = min(spare, left[lot])
            left[lot] -= taken
            spare -= taken
        return defaultdict(lambda: _ZERO, left)

    @staticmethod
    def _take(standing: dict, entered: dict) -> dict:
        """The units of ``standing`` that what was entered accounts for: of the same lot, then of any."""
        out = {lot: min(units, entered.get(lot, _ZERO)) for lot, units in standing.items()}
        room = sum(entered.values(), _ZERO) - sum(out.values(), _ZERO)
        for lot, units in standing.items():
            more = min(room, units - out[lot])
            out[lot] += more
            room -= more
        return out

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

    def _credits(self, lodgement, facts, declared, standing, fewer: Decimal) -> list[dict]:
        from app.features.compliant.modules.nz_alcohol.excise import period_label

        out = []
        if fewer <= 0:
            return out
        for lot, units in declared.items():
            units = min(units - standing.get(lot, _ZERO), fewer)
            if units <= 0:
                continue
            fewer -= units
            entered = [f for sign, f in facts if sign > 0 and as_uuid(f.get("item_id")) == lot]
            quantity = sum((Decimal(str(f["quantity"])) for f in entered), _ZERO)
            # The alcohol as it was declared, not as the lot reads today.
            lal = sum((Decimal(str(f["lal"])) for f in entered), _ZERO) * units / quantity if quantity else _ZERO
            out.append(
                {
                    "kind": REDUCED,
                    "belongs_to": lodgement.period_start.isoformat(),
                    "belongs_to_label": period_label(lodgement.period_start, lodgement.period_end + timedelta(days=1)),
                    "product": entered[0]["product"],
                    "output_id": entered[0].get("output_id"),
                    "item_id": str(lot) if lot else None,
                    "invoice_id": self._by_fact[id(entered[0])],
                    "quantity": _text(units),
                    "declared": _text(sum(declared.values(), _ZERO)),
                    "unit": self.lots[lot][1] if lot in self.lots else "",
                    "date": entered[0]["date"],
                    "reference": entered[0]["reference"],
                    "lal": _text(lal.quantize(Decimal("0.0001"), ROUND_HALF_UP)),
                }
            )
        return out
