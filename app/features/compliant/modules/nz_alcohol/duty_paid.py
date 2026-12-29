"""Bottles back in the licensed area whose duty is already paid (WB EXCISE-RETURNED-DUTY-PAID).

Customs doesn't refund the duty when bottles come back, so they owe none when they next leave. What comes back:

- goods a customer returned, bottles back from a tasting or event, and stock moved back into the licensed area;
- units of a sale that an entry declared and that has since been cut or voided.

Each is a ``Credit`` on the lot the bottles went into, listed on an entry as a possible credit and never deducted from
it. The person can say Customs did refund it ("claimed"): its bottles then owe duty like any other.

Paid and unpaid bottles of a batch look the same, so the ledger decides which is which, going through the lot's history
in the order it was recorded:

- **Bottles leaving are the paid ones first**, the oldest credit first, and a move within the licensed area takes them
  along.
- **A declared sale edited onto another batch** of its product swaps bottles: those it put back are paid, and any paid
  ones it took instead are now its own. So their credit moves to the batch it left.
- **Bottles lost or used up are the unpaid ones first.** Never more are paid than the lot holds.
- A bottle can't have left before the day it came back, unless the lot then holds too few for it to be any other.

Nothing here is stored but the answers and, in each lodged entry, the units it was lodged without (``duty_paid``). Those
units use their credit up for good. If a credit they relied on turns out to be claimed, or its sale was never declared,
they are owed on the next entry; the lodged entry stays as it is.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import cached_property
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement, InventoryMovementType
from app.core.db.models.stock_location import StockTransfer
from app.core.utils.unit_conversion import convert_to_inventory_unit_decimal
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.excise_credit_answer import ExciseCreditAnswer
from app.features.compliant.modules.nz_alcohol.declared_sales import CUT, REDUCED, cut_record, listing_key
from app.features.compliant.product_profiles import as_uuid

_ZERO = Decimal("0")
_NZ = ZoneInfo("Pacific/Auckland")
# What a credit's bottles owe when they next leave.
PAID, CLAIMED, UNKNOWN, UNPAID = "paid", "claimed", "unknown", "unpaid"
# Stock leaving for somewhere, which the ledger sees as a removal or a move. Any other decrease is a loss.
_LEAVING = {
    "sales_fifo_consumption",
    "sales_manual_allocation",
    "stock_transfer",
    "site_transfer_dispatch",
    "tasting_dispatch",
    "contract_dispatch",
}


class CreditNotFoundError(ValueError):
    pass


def _s(value: Decimal) -> str:
    return f"{Decimal(value).normalize():f}"


def _d(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return _ZERO
    return number if number.is_finite() else _ZERO


@dataclass
class Credit:
    record: str
    lot_id: UUID
    units: Decimal  # still able to be used by an entry not yet lodged, once ``DutyPaid`` has taken off what was
    on: date  # the day the bottles came back: none can have left before it
    at: datetime  # when biz-e recorded it
    facts: dict = field(default_factory=dict)  # what an entry says about it
    sale: tuple | None = None  # the gone sale record it came back from: (its keys in an entry, lot). See ``_valid``
    apart: bool = False  # in a lot holding nothing else, so every bottle from it is one, whatever its sale's date


class DutyPaid:
    """One organisation's credits and the removals they cover, across all its licences. Read once per draft."""

    def __init__(self, session: Session, org_id: UUID):
        self.session, self.org_id = session, org_id
        self._late: dict = {}
        self._no_entry: tuple[date, list[dict]] | None = None
        self._lodged: dict = {}
        self._accounted: dict = {}
        self._listings: dict = {}
        self.entries = (
            session.query(ExciseLodgement)
            .filter(ExciseLodgement.org_id == org_id)
            .order_by(ExciseLodgement.created_at, ExciseLodgement.id)
            .all()
        )
        self.answers = {
            record: claimed
            for record, claimed in session.query(ExciseCreditAnswer.record, ExciseCreditAnswer.claimed)
            .filter(ExciseCreditAnswer.org_id == org_id)
            .order_by(ExciseCreditAnswer.answered_at, ExciseCreditAnswer.id)
        }
        # The units lodged entries were lodged without: (the entry, its row, the entry's place in ``entries``).
        self.frozen = [
            (entry, row, place)
            for place, entry in enumerate(self.entries)
            for row in (entry.snapshot or {}).get("duty_paid", [])
        ]
        self._good: dict[int, Decimal | None] = {}
        # Cut sales each entry listed: {record: (licence, row)}, and the entry's place.
        self.listed: dict[str, tuple[UUID | None, dict]] = {}
        self._listed_at: dict[str, int] = {}
        before = defaultdict(lambda: _ZERO)
        for place, entry in enumerate(self.entries):
            for row in (entry.snapshot or {}).get("returns", []):
                if row.get("kind") == REDUCED:
                    ledger = self.ledger_of(row, entry.licence_id)
                    key = (ledger, listing_key(row))
                    record = cut_record(row, before[key])
                    self.listed[record] = (ledger, {**row, "record": record})
                    self._listed_at[record] = place
                    before[key] += _d(row["quantity"])

    @cached_property
    def old_rows(self):
        """The sales on entries from before entries kept each invoice's id."""
        from app.features.compliant.modules.nz_alcohol.old_rows import OldRows

        return OldRows(self.session, self.org_id, self.entries)

    @cached_property
    def licences(self) -> list[UUID | None]:
        from app.features.compliant.modules.nz_alcohol import excise

        if not excise.per_cca(self.session, self.org_id):
            return [None]
        return [lic.id for lic in self.register]

    @cached_property
    def register(self) -> list:
        """Every CCA licence, ended ones too, by number."""
        from app.features.compliant.modules.nz_alcohol import excise

        return excise.cca_licences(self.session, self.org_id, date.min, date.max)

    # --- entries from before a switch between one site and several ----------------------------------

    @cached_property
    def switched(self) -> bool:
        """Whether some entries were lodged (or sales left out of one) the other way: as one site, with several now, or
        by licence, with one."""
        several = self.licences != [None]
        used = [*(entry.licence_id for entry in self.entries), *self._left_out_under]
        return any((licence is None) == several for licence in used)

    @cached_property
    def _left_out_under(self) -> set[UUID | None]:
        """The licences whose entries late sales were left out of."""
        from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval

        rows = self.session.query(ExciseLeftOutRemoval.licence_id).filter(ExciseLeftOutRemoval.org_id == self.org_id)
        return {licence for (licence,) in rows.distinct()}

    def left_out_before(self) -> list[UUID | None]:
        """Those that lodge no more, so another entry shows what they left out."""
        return [licence for licence in self._left_out_under if licence not in self.licences]

    @cached_property
    def ledgers(self) -> list[UUID | None]:
        """Whose entries still settle late sales: each one lodging now, and those lodged the other way before."""
        before = [entry.licence_id for entry in self.entries] if self.switched else []
        return list(dict.fromkeys([*self.licences, *before]))

    @cached_property
    def lodging(self) -> list[UUID | None]:
        """Who may still have an entry to lodge: after a switch to one site, also a licence whose days another lodged."""
        if not self.switched or self.licences != [None]:
            return self.licences

        return [None, *(lic.id for lic in self.register)]

    def covering(self, licence_id: UUID | None) -> list:
        """The entries whose days this licence has no more to lodge for: its own, and those lodged as one site for the
        whole business. One lodged both ways, before biz-e knew they were the same days, shows as its own."""
        own = [e for e in self.entries if e.licence_id == licence_id]
        if licence_id is None or not self.switched:
            return own
        shared = [e for e in self.entries if e.licence_id is None]
        return own + [
            e for e in shared if not any(o.period_start <= e.period_start and o.period_end >= e.period_end for o in own)
        ]

    def by_licence(self, day: date) -> bool:
        """Whether this day was lodged by licence and not as one site: any licence that hasn't yet still has to."""
        covering = [e.licence_id for e in self.entries if e.period_start <= day <= e.period_end]
        return bool(covering) and None not in covering

    def is_open(self, licence_id: UUID | None, day: date) -> bool:
        """Whether a removal on ``day`` is still to go on an entry of ``licence_id``."""
        if any(e.period_start <= day <= e.period_end for e in self.covering(licence_id)):
            return False
        if not self.switched or self.licences != [None]:
            return True
        return self.by_licence(day) == (licence_id is not None)

    def before_switch(self, licence_id: UUID | None) -> list[UUID | None]:
        """The other ledgers whose late sales go on this one's entries, since nothing is lodged that way any more."""
        if not self.switched or licence_id not in self.licences:
            return []
        return [ledger for ledger in self.ledgers if ledger not in self.licences]

    @cached_property
    def place(self):
        """``excise.Places``: which licence covered a removal's place."""
        from app.features.compliant.modules.nz_alcohol import excise

        return excise.Places(self.session, self.org_id)

    def carrier(self, item, removal=None, on: date | None = None) -> UUID | None:
        """The licence whose next entry takes something late from an entry lodged as one site: the one that covered
        the place that day. When none did, the first by number of those that run longest, so it is never dropped."""
        owner = self.place.of(removal) if removal is not None else self.place(item.site_id, item.location_id, on)
        return owner or self._first_licence

    @cached_property
    def _first_licence(self) -> UUID | None:
        return max(self.register, key=lambda lic: lic.valid_until or date.max).id if self.register else None

    @staticmethod
    def ledger_of(row: dict, entry_licence: UUID | None) -> UUID | None:
        """Whose ledger a row of an entry belongs to: the entry's, unless it was carried over from before a switch."""
        return as_uuid(row["ledger"]) if "ledger" in row else entry_licence

    def carried(self, ledger: UUID | None) -> list[dict]:
        """Every late removal of this ledger that an entry has listed, whichever entry that was."""
        return [
            row
            for entry in self.entries
            for row in (entry.snapshot or {}).get("adjustments", [])
            if self.ledger_of(row, entry.licence_id) == ledger
        ]

    def left_out(self, ledger: UUID | None) -> list[dict]:
        from app.features.compliant.modules.nz_alcohol import late_removals

        return [
            row
            for licence in ({ledger, *self._left_out_under} if self.switched else {ledger})
            for row in late_removals.left_out_facts(self.session, self.org_id, licence)
            if self.ledger_of(row, licence) == ledger
        ]

    # --- what was declared, handed out once -------------------------------------------------------

    @cached_property
    def sales(self):
        """``DeclaredSales``: every declared sale against what it is now, for all licences together."""
        from app.features.compliant.modules.nz_alcohol.declared_sales import DeclaredSales

        return DeclaredSales(self.session, self.org_id, self)

    @cached_property
    def _also_lodged(self):
        from app.features.compliant.modules.nz_alcohol import excise

        return excise.also_lodged(self.session, self.org_id, self)

    def also_lodged(self, entry, removal: dict) -> bool:
        """Whether a licence's own entry for that day settles a sale this one, lodged as one site, declared as well."""
        return entry.licence_id is None and self._also_lodged is not None and self._also_lodged(removal)

    def left_under(self, ledger: UUID | None, removal) -> UUID | None:
        """The licence a sale left, for the hand-out; None when it is the business's, or no licence covered its place."""
        return self.place.of(removal) if ledger is None and self.switched else ledger

    def lodged(self, licence_id: UUID | None) -> list:
        """Each period this licence has lodged, with what left in it (``excise.LodgedPeriod``)."""
        from app.features.compliant.modules.nz_alcohol import excise

        if licence_id not in self._lodged:
            self._lodged[licence_id] = excise.lodged_periods(self.session, self.org_id, licence_id, self)
        return self._lodged[licence_id]

    def open_sales(self, days: set[date]) -> list[tuple]:
        """``(sale, licence it left)`` for the sales of these days in periods that licence hasn't lodged."""
        from app.features.compliant.modules.nz_alcohol import excise

        found = []
        for licence_id in self.lodging if days else []:
            open_days = {day for day in days if self.is_open(licence_id, day)}
            if open_days:
                until = max(open_days) + timedelta(days=1)
                removals = excise.entry_removals(self.session, self.org_id, min(open_days), until, licence_id, self)
                found += [(r, licence_id) for r in removals if r.kind == "sale" and r.occurred_on in open_days]
        return found

    def uncovered_sales(self, days: set[date]) -> list:
        """The sales of these days from a place that only had a licence at other times (``excise.uncovered``)."""
        from app.features.compliant.modules.nz_alcohol import excise

        if not days:
            return []
        found = excise.uncovered(self.session, self.org_id, min(days), max(days) + timedelta(days=1), self)
        return [r for r in found if r.kind == "sale" and r.occurred_on in days]

    def accounted(self, licence_id: UUID | None) -> list[dict]:
        """What this licence's entries declared outside its own period: late removals in the totals of the entry that
        carried them, those left out because their duty was paid another way, and those lodged as owing none because
        it was paid before. One an older entry only listed, with no duty in its totals, is still owed."""
        from app.features.compliant.modules.nz_alcohol import excise

        if licence_id not in self._accounted:
            rows = excise.declared_facts(self, licence_id)
            self._accounted[licence_id] = rows + self.dealt_with(licence_id)
        return self._accounted[licence_id]

    def undeclared(self, licence_id: UUID | None, removals: list, start: date | None = None) -> list:
        """Removals in a period still to lodge, less what entries declared of them already, and less the sales an old
        entry may have. ``start``: the period's, when it is one."""
        from app.features.compliant.modules.nz_alcohol import late_removals

        left, facts = self.sales.left, self.accounted(licence_id)
        if start is not None:
            facts = late_removals.belonging_to(start, facts)
        facts = [fact for fact in facts if id(fact) not in self.sales.counted]
        known = [replace(r, quantity=left[r.record]) for r in removals if r.record in left]
        others = late_removals.less_already_declared([r for r in removals if r.record not in left], facts)
        doubt = self.doubtful
        rest = [replace(r, quantity=r.quantity - doubt[r.record]) if r.record in doubt else r for r in known + others]
        return [r for r in rest if r.quantity > 0]

    @cached_property
    def doubtful(self) -> dict[str, Decimal]:
        """``{sale record: units}`` an old entry may have: listed to check, and charged for by none."""
        if not self.old_rows.entries:
            return {}
        return {r.record: r.quantity for ledger in self.ledgers for _row, r in self.late(ledger).to_check}

    def question(self, row: dict, there: bool) -> dict:
        """What to keep with an answer about this row. ``still_to_check``: the other units of its sale that an old entry
        may have, on any licence's entry. ``sold``: all its sale has now, so units sold later are told apart. When the
        answer is that an old entry has it (``there``), ``row_holds``: the units of that entry's row, when it says."""
        same = {
            r.record: r.quantity
            for ledger in self.ledgers
            for other, r in self.late(ledger).to_check
            if (r.invoice_id, other.get("output_id")) == (row.get("invoice_id"), row.get("output_id"))
        }
        still = _s(sum((units for record, units in same.items() if record != row["record"]), _ZERO))
        lot, sale = as_uuid(row.get("item_id")), row.get("invoice_id")
        product = self._answer_products({lot} - {None}).get(lot, as_uuid(row.get("output_id")))
        allocations = self._sold({sale})[(sale, product)]
        kept = {
            "still_to_check": still,
            "sold": _s(sum((_d(r.quantity) for r in allocations), _ZERO)),
        }
        if _d(still):
            # A sync can replace allocation IDs. Keep the stable line and batch so a smaller
            # invoice only loses questions for the units that actually disappeared.
            kept["pending_allocations"] = [
                {
                    "line": r.xero_line_key,
                    "lot": str(r.inventory_item_id),
                    "quantity": _s(_d(r.quantity)),
                    "pending": _s(same[f"sale:{r.id}"]),
                }
                for r in allocations
                if f"sale:{r.id}" in same and f"sale:{r.id}" != row["record"]
            ]
        if not there:
            return kept
        asked = next(
            (r for ledger in self.ledgers for _, r in self.late(ledger).to_check if r.record == row["record"]), None
        )
        holds = self.old_rows.holds(asked) if asked is not None else None
        return {**kept, "row_holds": None if holds is None else _s(holds)}

    def _answer_products(self, lots: set[UUID]) -> dict[UUID, UUID | None]:
        """``{lot: the output it was made as}``."""
        found = self.session.query(InventoryItem.id, InventoryItem.source_output_id).filter(
            InventoryItem.org_id == self.org_id, InventoryItem.id.in_(lots)
        )
        return dict(found.tuples()) if lots else {}

    def _sold(self, invoices: set[str]) -> dict[tuple, list]:
        """``{(invoice, product): its sale rows}``, oldest first."""
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

        rows = (
            self.session.query(SalesFifoAllocation, InventoryItem.source_output_id)
            .join(InventoryItem, InventoryItem.id == SalesFifoAllocation.inventory_item_id)
            .filter(
                SalesFifoAllocation.org_id == self.org_id,
                InventoryItem.org_id == self.org_id,
                SalesFifoAllocation.xero_invoice_id.in_(invoices),
                SalesFifoAllocation.tasting_allocation_id.is_(None),
            )
            .order_by(SalesFifoAllocation.created_at, SalesFifoAllocation.id)
        )
        sold = defaultdict(list)
        for row, product in rows:
            sold[(row.xero_invoice_id, product)].append(row)
        return sold

    # --- what people answered about sales to check ------------------------------------------------

    @cached_property
    def answered(self) -> dict[tuple, dict]:
        """``{(invoice, product): the last answer about it}``. An answer is for the units it was asked about: those
        nobody had answered for then stay in question (``still``). Units sold since are owed, but after a "yes" only
        those the old entry's row has no room for (``holds`` less ``there``): the rest may be on it too, so they are
        asked about. That room is for units sold since, never for those somebody said are owed."""
        from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval

        rows = (
            self.session.query(ExciseLeftOutRemoval.removal, ExciseLeftOutRemoval.put_back_at)
            .filter(ExciseLeftOutRemoval.org_id == self.org_id)
            .order_by(ExciseLeftOutRemoval.left_out_at, ExciseLeftOutRemoval.id)
        )
        rows = [(row, put_back_at is None) for row, put_back_at in rows if row.get("invoice_id")]
        lots = {as_uuid(row.get("item_id")) for row, _there in rows} - {None}
        products = self._answer_products(lots)
        out: dict[tuple, dict] = {}
        for row, there in rows:
            lot = as_uuid(row.get("item_id"))
            sale = (row["invoice_id"], products.get(lot, as_uuid(row.get("output_id"))))
            about = out.setdefault(sale, {"lots": set(), "records": set(), "there": _ZERO, "holds": _ZERO})
            about["still"], about["sold"] = _d(row.get("still_to_check") or 0), _d(row.get("sold") or 0)
            about["pending"] = row.get("pending_allocations", [])
            if there and "row_holds" in row:
                about["there"] += _d(row["quantity"])
                about["holds"] = Decimal("Infinity") if row["row_holds"] is None else _d(row["row_holds"])
            about["lots"].add(lot)
            about["records"].add(row.get("record"))
        return out

    @staticmethod
    def _removed_pending(pending: list[dict], current: list) -> Decimal:
        """Count missing units on unanswered allocations, including after a Xero re-sync."""
        remaining = {(r.xero_line_key, str(r.inventory_item_id)): _d(r.quantity) for r in current}
        removed = _ZERO
        for row in pending:
            missing = _d(row["quantity"]) - remaining.get((row["line"], row["lot"]), _ZERO)
            removed += min(_d(row["pending"]), max(_ZERO, missing))
        return removed

    @cached_property
    def in_question(self) -> dict[str, Decimal]:
        """``{sale record: units}`` nobody has answered for, of each sale somebody answered something about. Those of a
        record or batch not asked about yet come first."""
        open_ones = {
            sale: about
            for sale, about in self.answered.items()
            if about["still"] > 0 or about["holds"] > about["there"]
        }
        out: dict[str, Decimal] = {}
        if not open_ones:
            return out
        sold = self._sold({invoice for invoice, _product in open_ones})
        for sale, about in open_ones.items():
            since = sum((_d(row.quantity) for row in sold[sale]), _ZERO) - about["sold"]
            still = about["still"] + max(min(since, about["holds"] - about["there"]), _ZERO)
            if since < 0 and about["pending"]:
                still -= min(-since, self._removed_pending(about["pending"], sold[sale]))
            for row in sorted(
                sold[sale],
                key=lambda row: (f"sale:{row.id}" in about["records"], row.inventory_item_id in about["lots"]),
            ):
                record = f"sale:{row.id}"
                units = min(still, self.sales.left.get(record, _d(row.quantity)))
                if units > 0:
                    out[record] = units
                    still -= units
        return out

    def late(self, licence_id: UUID | None):
        """What this licence's lodged periods leave for a later entry (``excise.settle_late``), worked out once."""
        from app.features.compliant.modules.nz_alcohol import excise

        if licence_id not in self._late:
            self._late[licence_id] = excise.settle_late(self.session, self.org_id, licence_id, self)
        return self._late[licence_id]

    @cached_property
    def tracked_from(self) -> date:
        from app.features.compliant.modules.nz_alcohol import excise

        return excise.tracked_from(self.session, self.org_id)

    def on_no_entry(self, since: date, end: date) -> list[dict]:
        """``excise.on_no_entry`` in [since, end). Every draft of one read asks, so it is worked out once."""
        from app.features.compliant.modules.nz_alcohol import excise

        if self._no_entry is None or since < self._no_entry[0]:
            self._no_entry = (since, excise.on_no_entry(self.session, self.org_id, since, self))
        return [r for r in self._no_entry[1] if since.isoformat() <= r["date"] < end.isoformat()]

    # --- what came back -------------------------------------------------------------------------

    @cached_property
    def _returned(self) -> dict[str, tuple[Credit, str]]:
        """Goods that came back, by record, with what is known of their duty before anybody is asked."""
        from app.features.compliant.modules.nz_alcohol import excise

        found = {
            r.record: r
            for licence in self.ledgers
            for r in excise.entry_removals(
                self.session, self.org_id, date.min, self._returns_until(licence), licence, self, returns_only=True
            )
        }
        known = self._duty_on_customer_returns([UUID(r[7:]) for r in found if r.startswith("return:")])
        return {
            record: (
                Credit(
                    record=record,
                    lot_id=r.lot_id or r.item.id,
                    units=r.quantity,
                    on=r.occurred_on,
                    at=r.recorded_at or datetime.combine(r.occurred_on, datetime.min.time(), tzinfo=UTC),
                    facts={"kind": "returned", "reference": known.get(record, (None, None, None))[1] or r.reference},
                    sale=known.get(record, (None, None, None))[2],
                    apart=record.startswith("tasting_return:"),
                ),
                known.get(record, (PAID, None, None))[0],
            )
            for record, r in found.items()
        }

    def _returns_until(self, ledger: UUID | None) -> date:
        """One no longer lodging has only what came back in the days its entries cover."""
        if ledger in self.licences:
            return date.max
        return max(e.period_end for e in self.entries if e.licence_id == ledger) + timedelta(days=1)

    def _duty_on_customer_returns(self, ids: list[UUID]) -> dict[str, tuple[str, str | None, tuple | None]]:
        """``{record: (state, the sale's reference, the sale if its record has gone)}``. A return is duty paid when the
        sale it came from is on an entry, or will be: its sale record still stands. One whose record has gone (a voided
        sale) is as paid as the entries that declared it say (``_valid``)."""
        from app.features.compliant.modules.nz_alcohol import cca_transfers
        from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
        from app.features.crm.models.sales_return import SalesReturn
        from app.features.crm.models.xero_invoice import XeroInvoice

        if not ids:
            return {}
        returns = (
            self.session.query(SalesReturn)
            .filter(SalesReturn.org_id == self.org_id, SalesReturn.id.in_(ids))
            .order_by(SalesReturn.created_at, SalesReturn.id)
            .all()
        )
        wanted = {r.allocation_id for r in returns} - {None}
        standing = {
            row_id
            for (row_id,) in self.session.query(SalesFifoAllocation.id).filter(
                SalesFifoAllocation.org_id == self.org_id, SalesFifoAllocation.id.in_(wanted)
            )
        }
        invoices = {
            i.xero_invoice_id: i
            for i in self.session.query(XeroInvoice).filter(
                XeroInvoice.org_id == self.org_id,
                XeroInvoice.xero_invoice_id.in_({r.xero_invoice_id for r in returns} - {None}),
            )
        }
        under_bond = cca_transfers.for_invoices(self.session, self.org_id, list(invoices.values()))
        out = {}
        for ret in returns:
            invoice = invoices.get(ret.xero_invoice_id)
            reference = (invoice.invoice_number or invoice.xero_invoice_id) if invoice is not None else None
            sale = None
            if ret.allocation_id is None:
                state = UNKNOWN  # biz-e never saw the sale, so it can't say
            elif ret.xero_invoice_id in under_bond:
                state = UNPAID
            elif ret.allocation_id in standing:
                state = PAID
            else:
                state = PAID
                sale = ((ret.xero_invoice_id, f"sale:{ret.allocation_id}"), str(ret.original_lot_id))
            out[f"return:{ret.id}"] = (state, reference, sale)
        return out

    @cached_property
    def _declared_units(self) -> dict[tuple, list[tuple[int, Decimal | int]]]:
        """What entries say of each sale, by its key and lot: ``(the entry's place, units charged for or left out)``,
        or for units lodged as duty paid ``(place, their index in ``frozen``)``."""
        from app.features.compliant.modules.nz_alcohol import late_removals

        out = defaultdict(list)

        def add(place, fact, value):
            if fact.get("kind", "sale") == "sale":
                out[(fact.get("invoice_id") or fact.get("record"), str(fact.get("item_id")))].append((place, value))

        for place, entry in enumerate(self.entries):
            snapshot = entry.snapshot or {}
            charged = [r for line in snapshot.get("lines", []) for r in line.get("removals", [])]
            charged += [a for a in snapshot.get("adjustments", []) if late_removals.in_total(a)]
            for fact in charged:
                add(place, fact, _d(fact["quantity"]))
        for index, (_entry, row, place) in enumerate(self.frozen):
            add(place, row, index)
        for licence in {entry.licence_id for entry in self.entries}:
            for fact in late_removals.left_out_facts(self.session, self.org_id, licence):
                add(-1, fact, _d(fact["quantity"]))
        return out

    def _really_paid(self, keys: tuple, lot: str, upto: int) -> Decimal:
        """Units of a sale whose duty was paid, by the entries up to ``upto``. Units lodged as duty paid count only
        while the credit they relied on stands: refund that, and nothing was paid for them here either."""
        facts = [fact for key in keys for fact in self._declared_units.get((key, lot), [])]
        return sum(
            (self._honour(value) if isinstance(value, int) else value for place, value in facts if place <= upto), _ZERO
        )

    @cached_property
    def _gone_returns(self) -> dict[tuple, list[Credit]]:
        """Returns whose sale record has gone, by invoice and lot, in the order they were recorded."""
        out = defaultdict(list)
        for credit, _known in self._returned.values():
            if credit.sale is not None:
                out[(credit.sale[0][0], credit.sale[1])].append(credit)
        for credits in out.values():
            credits.sort(key=lambda c: (c.at, c.record))
        return out

    def _valid(self, record: str, upto: int) -> Decimal:
        """Units of a credit whose duty was really paid, by the entries up to ``upto``. A sale's returns and cuts share
        what was paid on it: the returns first, then each cut in the order it was listed."""
        if record.startswith(CUT):
            if record not in self.listed:
                return _ZERO
            licence, row = self.listed[record]
            lot, units = str(row.get("item_id")), _d(row["quantity"])
            paid = self._really_paid((row.get("invoice_id"),), lot, self._listed_at[record] - 1)
            paid -= sum((c.units for c in self._gone_returns.get((row.get("invoice_id"), lot), [])), _ZERO)
            for other, (its_licence, its_row) in self.listed.items():
                if other == record:
                    break
                if its_licence == licence and listing_key(its_row) == listing_key(row):
                    paid -= _d(its_row["quantity"])
        else:
            credit, _known = self._returned[record]
            if credit.sale is None:
                return credit.units
            keys, lot = credit.sale
            units, paid = credit.units, self._really_paid(keys, lot, upto)
            for other in self._gone_returns[(keys[0], lot)]:
                if other is credit:
                    break
                paid -= other.units
        return max(min(units, paid), _ZERO)

    def _honour(self, index: int) -> Decimal:
        """How many of the units in one ``frozen`` row were duty paid after all."""
        if index not in self._good:
            self._good[index] = None  # being worked out: a row can't be what pays for itself
            _entry, row, place = self.frozen[index]
            record, good = row["credit"]["record"], _ZERO
            if (record in self.listed or record in self._returned) and self._answered(record) == PAID:
                good = self._valid(record, place)
                for earlier in range(index):
                    if self.frozen[earlier][1]["credit"]["record"] == record:
                        good -= self._honour(earlier)
            self._good[index] = max(min(_d(row["quantity"]), good), _ZERO)
        return self._good[index] or _ZERO

    def state(self, record: str) -> str:
        """What a credit's bottles owe when they next leave, given the person's answer if there is one."""
        if (record in self.listed or not record.startswith(CUT)) and self._valid(record, len(self.entries)) <= 0:
            return UNPAID
        return self._answered(record)

    def _answered(self, record: str) -> str:
        known = PAID if record.startswith(CUT) else self._returned[record][1]
        answer = self.answers.get(record)
        if known == UNPAID or answer is None:
            return known
        return CLAIMED if answer else PAID

    def describe(self, rows: list[dict]) -> list[dict]:
        """An entry's possible credits, each with what its bottles owe now, and ``duty_was_paid_on`` when that was only
        some of them (their sale went out partly on a credit since refunded). ``no_sale``: biz-e never saw their
        sale, so the question is whether duty was paid, not whether it was refunded. ``duty`` is absent on a row lodged before
        rows kept their record, when it can't be told which credit it is."""
        out, before = [], defaultdict(lambda: _ZERO)
        for row in rows:
            record = row.get("record") or self._old_record(row, before)
            known = record and (record.startswith(CUT) or record in self._returned)
            if not known:
                out.append(row)
                continue
            row = {**row, "record": record, "duty": self.state(record)}
            if record in self._returned and self._returned[record][1] == UNKNOWN:
                row["no_sale"] = True
            if record in self.listed or record in self._returned:
                paid = self._valid(record, len(self.entries))
                if _ZERO < paid < _d(row["quantity"]):
                    row["duty_was_paid_on"] = _s(paid)
            out.append(row)
        return out

    def _old_record(self, row: dict, before: dict) -> str | None:
        if row.get("kind") == REDUCED:
            alike = [
                r
                for r, (_licence, listed) in self.listed.items()
                if {**listed, "record": None} == {**row, "record": None}
            ]
        else:
            alike = [
                record
                for record, (credit, _known) in self._returned.items()
                if (credit.on.isoformat(), credit.units) == (row["date"], _d(row["quantity"]))
                and str(credit.lot_id) == row.get("item_id")
            ]
        return alike[0] if len(alike) == 1 else None

    # --- what lodged entries were lodged without --------------------------------------------------

    @cached_property
    def honoured(self) -> list[dict]:
        """Those units, each row with ``honoured``: how many of them were duty paid after all."""
        return [{**row, "honoured": self._honour(index)} for index, (_entry, row, _place) in enumerate(self.frozen)]

    @cached_property
    def used(self) -> dict[str, Decimal]:
        """Units of each credit that lodged entries have used up."""
        out = defaultdict(lambda: _ZERO)
        for row in self.honoured:
            out[row["credit"]["record"]] += row["honoured"]
        return out

    def dealt_with(self, licence_id: UUID | None) -> list[dict]:
        """This licence's removals no entry charges for, as units already declared."""
        out = []
        for (entry, _row, _place), row in zip(self.frozen, self.honoured, strict=True):
            if self.ledger_of(_row, entry.licence_id) == licence_id:
                share = row["honoured"] / _d(row["quantity"])
                out.append({**row, "quantity": _s(row["honoured"]), "lal": _s(_d(row["lal"]) * share)})
        return out

    def not_credits_now(self, licence_id: UUID | None) -> list[dict]:
        """Units of declared sales that no longer stand for duty paid on them: claimed back, or used by bottles since
        sold as something else. If the sale goes back up, they are owed."""
        out = []
        for record, (licence, row) in self.listed.items():
            if licence != licence_id:
                continue
            units = _d(row["quantity"]) if self.state(record) == CLAIMED else self.used.get(record, _ZERO)
            if units:
                out.append({**row, "quantity": _s(units)})
        return out

    def cut_listings(self, licence_id: UUID | None) -> dict[tuple, list[dict]]:
        """The credits of cut sales this licence's entries have listed, by ``(invoice, batch)``."""
        if licence_id not in self._listings:
            out = self._listings[licence_id] = defaultdict(list)
            for licence, row in self.listed.values():
                if licence == licence_id:
                    out[(row.get("invoice_id"), row.get("item_id"))].append(row)
        return self._listings[licence_id]

    def owed_after_all(self, removal) -> Decimal | None:
        """Units of a removal other than a sale that no entry has covered, when an entry was lodged without some of
        them as duty paid; None when none was. (A sale is settled by ``DeclaredSales``.)"""
        from app.features.compliant.modules.nz_alcohol import late_removals

        rows = [row for row in self.honoured if row["record"] == removal.record]
        if removal.kind == "sale" or not rows:
            return None
        covered = sum((row["honoured"] for row in rows), _ZERO)
        for entry in self.entries:
            snapshot = entry.snapshot or {}
            named = [r for line in snapshot.get("lines", []) for r in line.get("removals", [])]
            named += [a for a in snapshot.get("adjustments", []) if late_removals.in_total(a)]
            covered += sum((_d(r["quantity"]) for r in named if r.get("record") == removal.record), _ZERO)
        for licence in {entry.licence_id for entry in self.entries}:
            facts = late_removals.left_out_facts(self.session, self.org_id, licence)
            covered += sum((_d(f["quantity"]) for f in facts if f.get("record") == removal.record), _ZERO)
        return max(removal.quantity - covered, _ZERO)

    # --- the ledger -------------------------------------------------------------------------------

    @cached_property
    def covered(self) -> dict[str, list[tuple[Credit, Decimal]]]:
        """The units of each removal still to be lodged that are duty paid, by its record."""
        from app.features.compliant.modules.nz_alcohol import excise

        late = [removal for ledger in self.ledgers for _row, removal in self.late(ledger).owed]
        credits = [
            replace(credit, units=self._valid(record, len(self.entries)) - self.used.get(record, _ZERO))
            for record, (credit, _known) in self._returned.items()
            if self.state(record) == PAID
        ]
        credits = [c for c in [*credits, *self._cut_credits(self.sales.cuts)] if c.units > 0]
        if not credits:
            return {}
        since = date.min if any(c.apart for c in credits) else min(c.on for c in credits)
        leaving = late + [
            r
            for licence in self.lodging
            for r in excise.unlodged_removals(self.session, self.org_id, since, licence, self)
        ]
        return self._replay(credits, leaving)

    def _cut_credits(self, cuts: list[dict]) -> list[Credit]:
        """The credits of cut sales whose bottles really went back, and that are still unused. An entry names one lot
        for a cut; the bottles may have gone back to others of the product, since the sale was edited onto them."""
        lots = {as_uuid(cut["listings"][0].get("item_id")) for cut in cuts} - {None}
        _undone, put_back, _out, _again = self._sale_history(lots)
        product_of = self._products(lots) if lots else {}
        out = []
        for cut in cuts:
            row, left = cut["listings"][0], cut["available"]
            named = as_uuid(row.get("item_id"))
            alike = {lot for lot, product in product_of.items() if product == product_of.get(named)} - {named}
            # What is unused is what went back last: an entry used the units that went back first.
            for listing in reversed(cut["listings"]):
                if self.state(listing["record"]) != PAID:
                    continue
                units = min(_d(listing["quantity"]) - self.used.get(listing["record"], _ZERO), left)
                facts = {k: listing.get(k) for k in ("kind", "reference", "belongs_to", "belongs_to_label")}
                for lot in [named, *sorted(alike, key=str)]:
                    went_back = put_back.get((row["invoice_id"], lot), [])
                    while units > 0 and went_back:
                        at, part = went_back[-1][0], min(units, went_back[-1][1])
                        went_back[-1][1] -= part
                        if went_back[-1][1] <= 0:
                            went_back.pop()
                        units -= part
                        left -= part
                        out.append(Credit(listing["record"], lot, part, at.astimezone(_NZ).date(), at, facts))
        return sorted(out, key=lambda c: c.at)

    def _sale_history(
        self, lots: set[UUID]
    ) -> tuple[list[tuple], dict[tuple, list[list]], dict[tuple, list[list]], list[tuple]]:
        """What sales took from these lots, and others of the same products, and gave back, from the stock events:
        ``(undone, put back, out, taken again)``.

        A sale edited in Xero is put back whole and taken again, so one invoice can take and return the same bottles
        several times. ``undone``: ``(taken, back, lot, lot it went back to, units)`` for units back before any entry
        declared them, which are the very bottles taken. ``put back``: ``{(invoice, lot): [[when, units]]}`` for
        declared units back in stock now, less any the sale has taken again. ``out``: the same for units still out.
        ``taken again``: ``(put back, taken again, lot taken from, lot put back in, units, what an entry says about the
        sale)`` for declared units that were back in stock for a while. The two lots differ when an edit moved the sale
        to another batch."""
        from app.features.crm.models.xero_invoice import XeroInvoice

        if not lots:
            return [], {}, {}, []
        product_of = self._products(lots)
        lots = lots | set(product_of)
        reference = EntityEvent.payload["reference"].astext
        events = (
            self.session.query(
                EntityEvent.created_at, EntityEvent.entity_id, reference, EntityEvent.payload["delta"].astext
            )
            .filter(
                EntityEvent.org_id == self.org_id,
                EntityEvent.entity_type == "inventory_item",
                EntityEvent.entity_id.in_(lots),
                EntityEvent.event_type == "inventory_item.quantity_adjusted",
                EntityEvent.payload["reason"].astext.in_(
                    ("sales_fifo_consumption", "sales_manual_allocation", "sales_fifo_reversal")
                ),
                reference.startswith("xero:"),
            )
            .order_by(EntityEvent.seq)
        )
        # {(invoice, product): [(when, lot, change, lot it went back to, a customer return)]}
        history = defaultdict(list)
        for at, lot, ref, delta in events:
            history[(ref.split(":", 2)[1], product_of.get(lot, lot))].append((at, lot, _d(delta), lot, False))
        # Sent back by the customer, on a sale that has since gone: its reversal left those units out.
        for (invoice_id, lot), credits in self._gone_returns.items():
            key = (invoice_id, product_of.get(as_uuid(lot), as_uuid(lot)))
            if key in history:
                history[key] += [(c.at, as_uuid(lot), c.units, c.lot_id, True) for c in credits]
                history[key].sort(key=lambda step: step[0])
        invoices = (
            self.session.query(XeroInvoice.xero_invoice_id, XeroInvoice.date, XeroInvoice.invoice_number)
            .filter(XeroInvoice.org_id == self.org_id, XeroInvoice.xero_invoice_id.in_({key[0] for key in history}))
            .all()
        )
        sold_on = {invoice_id: day for invoice_id, day, _name in invoices}
        number = {invoice_id: name or invoice_id for invoice_id, _day, name in invoices}

        def declared(invoice_id, taken, back) -> bool:
            """Whether an entry lodged while the units were out declared them: their own period's, or a later one."""
            day = sold_on.get(invoice_id)
            lodged = [e for e in self.entries if day and e.period_end >= day and e.created_at < back]
            return any(e.period_start <= day for e in lodged) and any(e.created_at > taken for e in lodged)

        undone, put_back, still_out, again = [], defaultdict(list), defaultdict(list), []
        for (invoice_id, _product), steps in history.items():
            touched = {lot for _at, lot, *_ in steps}
            for at, lot, change, to, by_customer in steps:
                out, returned = still_out[(invoice_id, lot)], put_back[(invoice_id, lot)]
                units = abs(change)
                if change < 0:
                    # Taken again, from this batch or in place of its own in another: that much was never cut.
                    for own in [lot, *sorted(touched - {lot}, key=str)]:
                        back = put_back[(invoice_id, own)]
                        while units > 0 and back:
                            part = min(units, back[-1][1])
                            facts = self._cut_facts(number, sold_on, invoice_id)
                            again.append((back[-1][0], at, lot, own, part, facts))
                            back[-1][1] -= part
                            units -= part
                            if back[-1][1] <= 0:
                                back.pop()
                    if units > 0:
                        out.append([at, units])
                    continue
                while units > 0:
                    part = min(units, out[-1][1]) if out else units
                    if out and not declared(invoice_id, out[-1][0], at):
                        undone.append((out[-1][0], at, lot, to, part))
                    elif not by_customer:  # a customer's return is a credit of its own
                        returned.append([at, part])
                    units -= part
                    if out:
                        out[-1][1] -= part
                        if out[-1][1] <= 0:
                            out.pop()
        return undone, put_back, still_out, again

    def _products(self, lots: set[UUID]) -> dict[UUID, UUID]:
        """``{lot: its product's output id}`` for every lot of the products these lots hold."""
        # Each CCA settles independently. Keep lot-only replay (including cut lookups)
        # when entries are or have been lodged per licence.
        if self.licences != [None] or any(entry.licence_id is not None for entry in self.entries):
            return {}
        mine = self.session.query(InventoryItem.source_output_id).filter(
            InventoryItem.org_id == self.org_id, InventoryItem.id.in_(lots)
        )
        alike = self.session.query(InventoryItem.id, InventoryItem.source_output_id).filter(
            InventoryItem.org_id == self.org_id, InventoryItem.source_output_id.in_(mine)
        )
        return {lot: output for lot, output in alike}

    def _cut_facts(self, numbers: dict, sold_on: dict, invoice_id: str) -> dict:
        from app.features.compliant.modules.nz_alcohol.excise import period_label

        day = sold_on.get(invoice_id)
        entry = next((e for e in self.entries if day and e.period_start <= day <= e.period_end), None)
        facts = {"kind": REDUCED, "reference": numbers.get(invoice_id, invoice_id)}
        if entry is not None:
            label = period_label(entry.period_start, entry.period_end + timedelta(days=1))
            facts |= {"belongs_to": entry.period_start.isoformat(), "belongs_to_label": label}
        return facts

    def _replay(self, credits: list[Credit], leaving: list) -> dict[str, list[tuple[Credit, Decimal]]]:
        first = min(c.at for c in credits)
        moves = self._moves(first)
        lots = {c.lot_id for c in credits}
        lots, grew = lots | set(self._products({x for x in lots if isinstance(x, UUID)})), True
        while grew:
            reached = {to for _at, source, to, _units in moves if source in lots} - lots
            reached |= {
                c.lot_id for (_, lot), back in self._gone_returns.items() if as_uuid(lot) in lots for c in back
            } - lots
            grew, lots = bool(reached), lots | reached
        real = {x for x in lots if isinstance(x, UUID)}
        # At one moment: what the lot can still hold, what came back, what moved, then what left.
        limits, on_hand = self._limits(real, first)
        steps = [(at, 0, "cap", (lot, most)) for lot, at, most in limits]
        # A sale undone before it was declared took paid bottles like any other, and gave the same ones back.
        undone, _put_back, still_out, again = self._sale_history(real)
        for index, (taken, back, lot, to, units) in enumerate(undone):
            steps += [(taken, 3, "out", (index, lot, units)), (back, 0.5, "back", (index, to))]
        steps += [(c.at, 1, "credit", c) for c in credits]
        steps += [(at, 2, "move", (source, to, units)) for at, source, to, units in moves if source in lots]
        steps += [(at, 3, "again", (back, lot, own, units, facts)) for back, at, lot, own, units, facts in again]
        end = datetime.max.replace(tzinfo=UTC)
        for r in sorted(leaving, key=lambda r: (r.occurred_on, r.record or "")):
            lot, units = as_uuid(r.item.id), r.quantity
            if lot not in lots or r.kind == "cca_transfer":
                continue
            # A sale left when the stock events say, the units it took last being the ones still to be lodged. Its own
            # record is stamped before the bottles a sync first put back.
            out_at = still_out.get((r.invoice_id, lot), []) if r.kind == "sale" else []
            while units > 0 and out_at:
                part = min(units, out_at[-1][1])
                steps.append((out_at[-1][0], 3, "leave", (r, lot, part)))
                units -= part
                out_at[-1][1] -= part
                if out_at[-1][1] <= 0:
                    out_at.pop()
            if units > 0:
                steps.append((r.recorded_at or end, 3, "leave", (r, lot, units)))
        steps.sort(key=lambda step: step[:2])
        away: dict[int, list] = {}
        bare: dict = defaultdict(list)  # lot: [[when, removal, units]] that left owing duty
        held: dict = defaultdict(list)  # lot: [[credit, units]], the oldest first
        out: dict[str, list] = defaultdict(list)

        def take(lot, units: Decimal, by: date | None = None) -> list[tuple[Credit, Decimal]]:
            taken = []
            for pile in held[lot]:
                part = min(pile[1], units) if by is None or pile[0].apart or pile[0].on <= by else _ZERO
                if part > 0:
                    pile[1] -= part
                    units -= part
                    taken.append((pile[0], part))
            held[lot] = [pile for pile in held[lot] if pile[1] > 0]
            return taken

        def spare(lot, at: datetime) -> Decimal:
            """Paid bottles beyond what the lot held at a moment."""
            counts = [quantity for when, quantity in on_hand.get(lot, []) if when <= at]
            return sum((units for _credit, units in held[lot]), _ZERO) - counts[-1] if counts else _ZERO

        for at, _rank, what, thing in steps:
            if what == "credit":
                held[thing.lot_id].append([thing, thing.units])
            elif what == "cap":
                lot, most = thing
                over = sum((units for _credit, units in held[lot]), _ZERO) - most
                if over > 0:
                    held[lot].reverse()  # the newest go first, so the oldest credit is the one still usable
                    take(lot, over)
                    held[lot].reverse()
            elif what == "out":
                index, lot, units = thing
                away[index] = [list(pile) for pile in take(lot, units)]
            elif what == "back":
                index, lot = thing
                held[lot] = sorted(held[lot] + away.pop(index, []), key=lambda pile: pile[0].at)
            elif what == "move":
                source, to, units = thing
                held[to] += [list(pile) for pile in take(source, units)]
            elif what == "again":
                # A cut sale's paid bottles were sold as something else before it took some back. If those were paid
                # ones too, both lots of duty are paid: what left in between owes none. Paid ones it took from another
                # batch in place of its own leave those paid, as far as that batch still holds them.
                back, lot, own, units, facts = thing
                since = back.astimezone(_NZ).date()
                for row in bare[own]:
                    when, removal, owing = row
                    if when < back or removal.occurred_on < since:
                        continue
                    for credit, part in take(lot, min(owing, units)):
                        out[removal.record].append((replace(credit, on=since, facts=facts), part))
                        row[2] -= part
                        units -= part
                if own != lot:
                    held[own] += [list(pile) for pile in take(lot, min(units, max(-spare(own, at), _ZERO)))]
            else:
                removal, lot, units = thing
                gone = take(lot, units, removal.occurred_on)
                rest = min(units - sum((units for _credit, units in gone), _ZERO), spare(lot, at))
                gone += take(lot, rest) if rest > 0 else []
                out[removal.record] += gone
                bare[lot].append([at, removal, units - sum((part for _credit, part in gone), _ZERO)])
        return {record: rows for record, rows in out.items() if rows}

    def _moves(self, since: datetime) -> list[tuple]:
        """``(when, from, to, units)`` for stock moved and still in the licensed area. Between sites it is on the way for
        a while: ``to`` is then the transfer, and each receipt moves it on to its new lot."""
        from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer

        out = [
            (t.created_at, t.from_item_id, t.to_item_id, _d(t.quantity))
            for t in self.session.query(StockTransfer).filter(
                StockTransfer.org_id == self.org_id,
                StockTransfer.created_at >= since,
                StockTransfer.direction == "internal",
            )
        ]
        sent = self.session.query(SiteStockTransfer).filter(
            SiteStockTransfer.org_id == self.org_id, SiteStockTransfer.created_at >= since
        )
        for t in sent:
            authority = ((t.decision_snapshot or {}).get("authority") or {}).get("authority")
            if authority != "home_consumption":  # that one left for good: a removal
                out.append((t.created_at, t.source_item_id, f"transfer:{t.id}", _d(t.quantity)))
        received = (
            self.session.query(SiteStockReceipt, InventoryItem.id)
            .join(
                InventoryItem,
                (InventoryItem.org_id == SiteStockReceipt.org_id)
                & (InventoryItem.transfer_receipt_id == SiteStockReceipt.id),
            )
            .filter(SiteStockReceipt.org_id == self.org_id, SiteStockReceipt.created_at >= since)
        )
        out += [(r.created_at, f"transfer:{r.transfer_id}", lot, _d(r.quantity)) for r, lot in received]
        return out

    def _limits(self, lots: set[UUID], since: datetime) -> tuple[list[tuple], dict]:
        """``(limits, on hand)``, worked back from what is on hand now. Limits, ``(lot, when, units)``: the most a lot
        can still hold of what it held before. After a loss, what is left; before stock is added, what was there. On
        hand, ``{lot: [(when, units)]}``: its count after each change, the first being what it held before them."""
        items = {
            i.id: i
            for i in self.session.query(InventoryItem).filter(
                InventoryItem.org_id == self.org_id, InventoryItem.id.in_(lots)
            )
        }
        changes: dict[UUID, list[tuple[datetime, Decimal, bool]]] = defaultdict(list)  # (when, change, is a loss)
        events = (
            self.session.query(EntityEvent)
            .filter(
                EntityEvent.org_id == self.org_id,
                EntityEvent.entity_type == "inventory_item",
                EntityEvent.entity_id.in_(lots),
                EntityEvent.created_at >= since,
            )
            .order_by(EntityEvent.seq)
        )
        for event in events:
            item, payload = items.get(event.entity_id), event.payload or {}
            if item is None:
                continue
            loss = True
            if event.event_type == "inventory_item.quantity_adjusted":
                change, loss = _d(payload.get("delta")), payload.get("reason") not in _LEAVING
            elif event.event_type == "inventory_item.consumed":
                change = -_d(payload.get("quantity_consumed"))
                try:
                    change = convert_to_inventory_unit_decimal(change, payload.get("unit") or item.unit, item.unit)
                except (ValueError, InvalidOperation, TypeError):
                    pass
            elif event.event_type == "inventory_item.updated" and (event.diff or {}).get("quantity"):
                change = _d(event.diff["quantity"].get("after")) - _d(event.diff["quantity"].get("before"))
            else:
                continue
            changes[item.id].append((event.created_at, change, loss))
        wasted = self.session.query(InventoryMovement).filter(
            InventoryMovement.org_id == self.org_id,
            InventoryMovement.inventory_item_id.in_(lots),
            InventoryMovement.movement_type == InventoryMovementType.WASTAGE.value,
            InventoryMovement.created_at >= since,
        )
        for movement in wasted:
            changes[movement.inventory_item_id].append((movement.created_at, _d(movement.quantity), True))
        # Stock moved onto a lot that was already there has no event of its own, only its transfer.
        arrived = (
            self.session.query(StockTransfer)
            .filter(StockTransfer.org_id == self.org_id, StockTransfer.to_item_id.in_(lots))
            .order_by(StockTransfer.created_at)
        )
        made = {i.id: (i.extra_data or {}).get("moved_from_item_id") for i in items.values()}
        for transfer in arrived:
            if made.pop(transfer.to_item_id, None) == str(transfer.from_item_id):
                continue  # the move that made the lot
            if transfer.created_at >= since:
                changes[transfer.to_item_id].append((transfer.created_at, _d(transfer.quantity), False))
        out, on_hand = [], {}
        for lot, rows in changes.items():
            quantity, counts = _d(items[lot].quantity), []
            for at, change, loss in reversed(sorted(rows, key=lambda row: row[0])):
                before = quantity - change
                if change > 0 or loss:
                    out.append((lot, at, max(before if change > 0 else quantity, _ZERO)))
                counts.append((at, max(quantity, _ZERO)))
                quantity = before
            on_hand[lot] = [(since, max(quantity, _ZERO)), *reversed(counts)]
        return out, on_hand

    def split(self, removals: list, profiles, belongs: dict | None = None) -> tuple[list, list[dict]]:
        """``(what is dutiable, what isn't)``: removals less their duty-paid units, and a row naming each of those.

        One whose alcohol can't be worked out yet stays whole, so the entry still says what to set up."""
        from app.features.compliant.modules.nz_alcohol import excise

        dutiable, rows = [], []
        for removal in removals:
            parts = self.covered.get(removal.record, [])
            measured = excise.alcohol_in(self.session, removal, profiles) if parts else None
            if measured is None:
                dutiable.append(removal)
                continue
            left = removal.quantity
            for credit, units in parts:
                units = min(units, left)
                if units <= 0:
                    continue
                left -= units
                rows.append(
                    {
                        **measured,
                        "record": removal.record,
                        "kind": removal.kind,
                        **({"invoice_id": removal.invoice_id} if removal.invoice_id else {}),
                        "date": removal.occurred_on.isoformat(),
                        "reference": removal.reference,
                        "customer": removal.customer,
                        "quantity": _s(units),
                        "unit": removal.item.unit,
                        "lal": _s(
                            (_d(measured["lal"]) * units / removal.quantity).quantize(Decimal("0.0001"), ROUND_HALF_UP)
                        ),
                        **(belongs or {}),
                        "credit": {**credit.facts, "record": credit.record, "date": credit.on.isoformat()},
                    }
                )
            if left > 0:
                dutiable.append(excise.less(removal, left))
        return dutiable, rows


def answer(session: Session, org_id: UUID, record: str, claimed: bool, user_id) -> ExciseCreditAnswer:
    """Record whether a possible credit was claimed back from Customs. Doesn't commit."""
    from app.features.compliant.modules.nz_alcohol import late_removals

    late_removals.lock(session, org_id)
    paid = DutyPaid(session, org_id)
    if record.startswith(CUT):
        known = record in paid.listed or any(
            row["record"] == record for licence in paid.ledgers for row in paid.late(licence).credits
        )
    else:
        known = record in paid._returned and paid.state(record) != UNPAID
    if not known:
        raise CreditNotFoundError("This has changed since you opened the page. Reload and check it again.")
    row = ExciseCreditAnswer(org_id=org_id, record=record, claimed=claimed, answered_by=user_id)
    session.add(row)
    session.flush()
    return row
