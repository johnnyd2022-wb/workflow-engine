"""Excise per lodgement period, built from recorded removals (plan item 2.1).

NZ Customs taxes alcohol **removed from the Customs-controlled (licensed) area**, not
alcohol invoiced (checked 25 Sep 2026: customs.govt.nz "Entry lodgement timing"). So a
period's lines come from removals:

- a sale matched to a batch that was in the licensed area (no location, or a location
  marked inside it): removed on the invoice date;
- stock moved from the licensed area to an outside location (a sales rep, an event):
  removed on the move date. A later sale of that stock isn't counted again.

Stock moved back into the licensed area is listed separately as a possible credit to
raise with Customs; it's never claimed automatically.

A sale to another business's CCA (a duty free shop, an export warehouse, a contract
customer's licensed area) is a transfer, not a removal: it is left out of the duty lines
and listed under ``cca_transfers`` with its movement-register status (``cca_transfers``
module, GL-P08). Goods leaving the CCA are either transferred to another CCA or entered
for duty; nothing falls between the two.

Each removal's litres of alcohol (LAL) = litres x ABV. ABV comes from the batch (its
final-step "ABV (%)" field, or the ABV counted at go-live), falling back to the product
profile. Litres come from the pack volume for counted goods (700 mL bottles) or the unit
itself (mL, L). Duty uses the rate in force at the start of the period: the org's own rate
for the product's tariff item, else the built-in Customs guide for its product type
(``excise_tariff``). Most bands are LAL x rate; some (beer under 2.5%, wine, drinks of
6-14%) are litres of drink x rate.

A lodged period is locked as a snapshot. A removal recorded after that (a late invoice,
a correction) is carried into the next open period as an adjustment naming the period it
belongs to, so a lodged entry is never silently rewritten. It has its own line there, at the rates on
the day it left, and is in the totals (``late_removals``). Each is carried once, told apart by
the id of its own record (``_still_owed``): two removals can share everything else. A sale the entry
declared and that has changed since carries only its extra units; one now smaller is listed as a
possible credit beside the returns, never deducted (``declared_sales``).

**Several sites (GL-P07 A5).** Once a business works at more than one site, each CCA licence
lodges its own entry. A removal belongs to the licence that covered the stock's place on the
day it left (``premises.licence_for_area``: the site's main area, or a named area with its own
record); stock in no licensed area was already duty-paid and is left out. A dispatch from one
site to another that Customs treats as a removal for home consumption is a removal for its
source CCA; a CCA-to-CCA transfer under the same legal entity or prior approval is not.

**Not alcohol.** A product a person marked "Not alcohol" (``not_alcohol`` module) owes nothing and stops nothing.
Its removals are listed under ``not_alcohol``, so a wrong mark can be noticed. If the mark is undone after an entry
was lodged without them, the next entry carries them as it does any late removal.

**Too weak to be dutiable.** A drink set up at 1.15% ABV or less with no tariff item is left out the same way, by
itself, and listed with that reason. Its batch must say 1.15% or less too: a stronger one, one with no strength, or a
batch that disagrees with its product (42% typed as 0.42) still stops the entry.

This is a draft to check before lodging, not tax advice.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import cached_property
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.utils.unit_conversion import is_count_unit, normalize_unit
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.modules.nz_alcohol import excise_tariff
from app.features.compliant.modules.nz_alcohol.nz_calendar import is_statutory_working_day
from app.features.compliant.product_profiles import (
    ProductProfiles,
    as_uuid,
    index_profiles,
    not_alcohol_outputs,
    profiles_by_output,
)

FREQUENCIES = ("monthly", "six_monthly", "twelve_monthly")
ABV_PROMPT_LABEL = "ABV (%)"
_Q4 = Decimal("0.0001")
_Q2 = Decimal("0.01")
_Q3 = Decimal("0.001")  # Customs entry quantities are to three decimal places


# --- periods ------------------------------------------------------------------------------


def period_for(day: date, frequency: str) -> tuple[date, date]:
    """The lodgement period containing ``day``, as [start, end) dates."""
    if frequency == "six_monthly":
        start = date(day.year, 1 if day.month <= 6 else 7, 1)
        end = date(day.year, 7, 1) if day.month <= 6 else date(day.year + 1, 1, 1)
        return start, end
    if frequency == "twelve_monthly":
        # Twelve-monthly entries are due in July following the year of removal: Jul-Jun.
        start = date(day.year if day.month >= 7 else day.year - 1, 7, 1)
        return start, date(start.year + 1, 7, 1)
    start = day.replace(day=1)
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return start, end


def previous_period(start: date, frequency: str) -> tuple[date, date]:
    return period_for(start - timedelta(days=1), frequency)


def periods_within(day: date, frequency: str, lodged: list) -> list[tuple[date, date, ExciseLodgement | None]]:
    """The lodgement period containing ``day`` as the entries it really has, oldest first: ``(start, end, entry)``.

    ``lodged`` are one licence's lodged entries. One keeps the days it was lodged for, even after the organisation
    changes how often it lodges. The days no entry covers are what is left to lodge (``entry`` is None): each
    unbroken run is one entry of its own, so no month is hidden behind another and none is declared twice."""
    start, end = period_for(day, frequency)
    found, reached = [], start
    for entry in sorted(lodged, key=lambda e: e.period_start):
        entry_end = entry.period_end + timedelta(days=1)
        if entry.period_start >= end or entry_end <= start:
            continue
        if entry.period_start > reached:
            found.append((reached, entry.period_start, None))
        found.append((entry.period_start, entry_end, entry))
        reached = max(reached, entry_end)
    if reached < end:
        found.append((reached, end, None))
    return found


def entry_period(day: date, frequency: str, lodged: list) -> tuple[date, date, ExciseLodgement | None]:
    """The one entry ``day`` is in: a lodged one starting that day, else one covering it, else what is left there."""
    found = [p for p in periods_within(day, frequency, lodged) if p[0] <= day < p[1]]
    return max(found, key=lambda p: p[0])


def recent_periods(
    today: date, frequency: str, lodged: list, count: int, since: date | None = None
) -> list[tuple[date, date, ExciseLodgement | None]]:
    """Every entry in the latest ``count`` periods, newest first: a missed month is there however many others were
    lodged in the same period."""
    found: dict = {}
    start = period_for(today, frequency)[0]
    for _ in range(count):
        found |= {period[0]: period for period in periods_within(start, frequency, lodged)}
        start = previous_period(start, frequency)[0]
    # A shorter frequency shrinks the history on screen. Keep older tracked gaps until filed.
    while since and start.year > 1 and start >= period_for(since, frequency)[0]:
        found.update((a, (a, b, rec)) for a, b, rec in periods_within(start, frequency, lodged) if rec is None)
        start = previous_period(start, frequency)[0]
    return [found[key] for key in sorted(found, reverse=True)]


def working_day(month_start: date, n: int) -> date:
    """The nth working day of the month starting at ``month_start``, skipping NZ public holidays."""
    day = month_start
    count = 0
    while True:
        if is_statutory_working_day(day):
            count += 1
            if count == n:
                return day
        day += timedelta(days=1)


def entry_due(period_end: date) -> date:
    """Entries are due by the 15th working day of the month after the period."""
    return working_day(period_end, 15)


def period_label(start: date, end: date) -> str:
    last = end - timedelta(days=1)
    if (start.year, start.month) == (last.year, last.month):
        return start.strftime("%B %Y")
    return f"{start.strftime('%b %Y')} to {last.strftime('%b %Y')}"


# --- removals -----------------------------------------------------------------------------


@dataclass
class Removal:
    kind: str  # "sale" | "moved_out" | "returned" | "cca_transfer" | "contract_dispatch"
    occurred_on: date
    recorded_at: datetime | None
    item: InventoryItem
    quantity: Decimal
    reference: str
    customer: str | None = None
    transfer: dict | None = None  # for "cca_transfer": destination and register status
    frozen_basis: dict | None = None  # immutable tasting removal facts
    received_at: dict | None = None  # customer return: the site/location it was received into (GL-P01b)
    abv: Decimal | None = None  # tested for this removal and recorded with it; else the lot's own is used
    record: str | None = None  # the row that made it, as "kind:id": what tells two alike removals apart
    invoice_id: str | None = None  # the invoice of a sale: the same sale after its records are replaced
    lot_id: UUID | None = None  # stock moved back: the lot it went into, when that isn't ``item``


def _licensed(item: InventoryItem, locations: dict) -> bool:
    if item.location_id is None:
        return True
    loc = locations.get(item.location_id)
    return bool(loc and loc.inside_licensed_area)


def per_cca(session: Session, org_id: UUID) -> bool:
    """With multiple sites switched on, entries are worked out and lodged per CCA licence."""
    return bool(session.query(Organisation.multiple_sites_enabled).filter(Organisation.id == org_id).scalar())


def cca_licences(session: Session, org_id: UUID, start: date, end: date) -> list:
    """The LMA and OSS licences in force at any time in [start, end), by number."""
    from sqlalchemy import or_

    from app.features.compliant.models.customs_premises import CustomsLicence

    return (
        session.query(CustomsLicence)
        .filter(
            CustomsLicence.org_id == org_id,
            CustomsLicence.kind.in_(("lma", "oss")),
            CustomsLicence.valid_from < end,
            or_(CustomsLicence.valid_until.is_(None), CustomsLicence.valid_until >= start),
        )
        .order_by(CustomsLicence.number)
        .all()
    )


class Places:
    """``premises.licence_for_area`` for one draft: the register is read once, however many days are asked about."""

    def __init__(self, session: Session, org_id: UUID):
        self.session, self.org_id = session, org_id

    def __call__(self, site_id, location_id, on: date):
        for coverage, licence in self._coverage.get((site_id, location_id), []):
            if self._covers(coverage, licence, on):
                return licence.id
        return None

    @staticmethod
    def _covers(coverage, licence, on: date) -> bool:
        return all(row.valid_from <= on and (row.valid_until or on) >= on for row in (coverage, licence))

    @cached_property
    def _coverage(self) -> dict[tuple, list[tuple]]:
        """``{(site, area): [(coverage, licence)]}``, every place a licence has ever covered."""
        from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence

        rows = (
            self.session.query(CustomsCoverage, CustomsLicence)
            .join(
                CustomsLicence,
                (CustomsLicence.id == CustomsCoverage.licence_id) & (CustomsLicence.org_id == CustomsCoverage.org_id),
            )
            .filter(CustomsCoverage.org_id == self.org_id)
            .order_by(CustomsCoverage.valid_from, CustomsCoverage.id)
            .all()
        )
        found = defaultdict(list)
        for coverage, licence in rows:
            found[(coverage.site_id, coverage.location_id)].append((coverage, licence))
        return dict(found)

    @cached_property
    def moves(self) -> dict:
        """The last move of each lot into or out of the licensed area."""
        return self.moves_between(date.min, date.max)

    def moves_between(self, start: date, end: date) -> dict:
        return {
            t.from_item_id: t
            for t in self.session.query(StockTransfer).filter(
                StockTransfer.org_id == self.org_id,
                StockTransfer.occurred_on >= start,
                StockTransfer.occurred_on < end,
                StockTransfer.direction.in_(("out", "in")),
            )
        }

    def of(self, removal: Removal, moves: dict | None = None) -> UUID | None:
        """The licence a removal left (or came back) under, or None when its place had none that day."""
        if removal.kind == "tasting":
            # A tasting's frozen record names the CCA it left.
            return as_uuid(((removal.frozen_basis or {}).get("source_cca") or {}).get("id"))
        return self(*self.left(removal, moves), removal.occurred_on)

    def left(self, removal: Removal, moves: dict | None = None) -> tuple:
        """``(site, area)`` a removal left, or came back to."""
        moves = self.moves if moves is None else moves
        received_at = removal.received_at if removal.kind == "returned" else None
        if received_at is not None:
            # A customer return belongs to the licence covering where it was received (GL-P01b).
            return received_at["site_id"], received_at["location_id"]
        if removal.kind in ("moved_out", "returned") and removal.item.id in moves:
            move = moves[removal.item.id]
            # Out of the licensed area: the place it left. Back in: the place it arrived.
            return removal.item.site_id, move.from_location_id if removal.kind == "moved_out" else move.to_location_id
        return removal.item.site_id, removal.item.location_id

    def licensed_since(self, removal: Removal, lodged_at: datetime | None) -> bool:
        """Whether the licence covering the area it left that day only did so after an entry was lodged: the area was
        registered since, or its dates or the licence's were corrected since (``licence_dates``)."""
        if removal.kind == "tasting" or lodged_at is None:
            return False
        now = self.of(removal)
        return now is not None and now not in self.covering_at(removal, lodged_at)

    def covering_at(self, removal: Removal, moment: datetime) -> set[UUID]:
        """The licences the register showed, at ``moment``, for the place and day a removal left."""
        return {
            licence.id
            for coverage, licence in self._coverage.get(self.left(removal), [])
            if coverage.created_at <= moment and self._covered_at(coverage, licence, removal.occurred_on, moment)
        }

    def _covered_at(self, coverage, licence, on: date, moment: datetime) -> bool:
        """``_covers`` as the register stood at ``moment``: a correction made since says what the dates were."""
        for key, row in ((coverage.id, coverage), ((licence.id, "licence"), licence)):
            since = next((c for c in self._corrections.get(key, []) if c.changed_at > moment), None)
            start, end = (since.old_from, since.old_until) if since else (row.valid_from, row.valid_until)
            if not start <= on <= (end or on):
                return False
        return True

    @cached_property
    def _corrections(self) -> dict:
        """Corrections to each area's dates, and each licence's, oldest first."""
        from app.features.compliant.models.customs_date_change import CustomsDateChange

        found = defaultdict(list)
        query = self.session.query(CustomsDateChange).filter(CustomsDateChange.org_id == self.org_id)
        for change in query.order_by(CustomsDateChange.changed_at, CustomsDateChange.id):
            found[change.coverage_id or (change.licence_id, "licence")].append(change)
        return found

    def never_licensed(self, removal: Removal) -> bool:
        """Whether no licence has ever covered the place it left: stock there had its duty paid on the way in."""
        return self.left(removal) not in self._coverage

    @cached_property
    def _first_site(self) -> set:
        """Where stock from the time of one site is: switching several on puts all of it at the main site."""
        from app.core.db.models.site import Site

        main = self.session.query(Site.id).filter(Site.org_id == self.org_id, Site.is_default.is_(True))
        return {None, *(site_id for (site_id,) in main)}

    @cached_property
    def sent_out(self) -> set:
        """The lots stock became when it was moved out of the licensed area: its duty was due then."""
        moved = self.session.query(StockTransfer.to_item_id)
        moved = moved.filter(StockTransfer.org_id == self.org_id, StockTransfer.direction == "out")
        return {lot for (lot,) in moved}

    @cached_property
    def _sent_home(self) -> set:
        """The lots that arrived at another site as a removal for home consumption, and any split from them since."""
        from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer

        rows = (
            self.session.query(InventoryItem.id, SiteStockTransfer.decision_snapshot)
            .join(
                SiteStockReceipt,
                (SiteStockReceipt.org_id == InventoryItem.org_id)
                & (SiteStockReceipt.id == InventoryItem.transfer_receipt_id),
            )
            .join(
                SiteStockTransfer,
                (SiteStockTransfer.org_id == SiteStockReceipt.org_id)
                & (SiteStockTransfer.id == SiteStockReceipt.transfer_id),
            )
            .filter(InventoryItem.org_id == self.org_id)
        )
        found = new = {lot for lot, why in rows if _for_home_consumption(why)}
        while new:
            split = self.session.query(StockTransfer.to_item_id).filter(
                StockTransfer.org_id == self.org_id,
                StockTransfer.from_item_id.in_(new),
                StockTransfer.direction != "in",
            )
            new = {lot for (lot,) in split} - found
            found = found | new
        return found

    def already_left(self, removal: Removal) -> bool:
        """Whether the one-site rule counts stock that another site had sent here as a removal for home consumption:
        its dispatch is the removal. Only what is brought back into the licensed area is still a return."""
        if removal.kind == "tasting" or removal.item.id not in self._sent_home:
            return False
        return removal.kind != "returned" or (removal.received_at is not None and self.of(removal) is None)

    def registered(self, removal: Removal) -> bool:
        """Whether a licence covered the place it left that day, whatever the area's own flag says. Not stock that was
        moved there as a removal."""
        if removal.kind == "tasting" or removal.item.id in self.sent_out:
            return False
        return self.of(removal) is not None

    def was_licensed(self, removal: Removal) -> bool:
        """Whether a removal the one-site rule counts belongs in an entry lodged as one site. Stock at a site added
        since does unless no licence has ever covered its place: then its duty was paid when it was sent there."""
        if removal.kind == "tasting":
            return True  # its own record is what was removed
        if (removal.record or "").startswith("site_transfer:"):
            return True  # it needed a licence to be sent
        site, place = removal.item.site_id, removal.item.location_id
        if removal.received_at is not None:
            site, place = removal.received_at["site_id"], removal.received_at["location_id"]
        return site in self._first_site or (site, place) in self._coverage


def _for_home_consumption(decision) -> bool:
    authority = decision.get("authority") if isinstance(decision, dict) else None
    return isinstance(authority, dict) and authority.get("authority") == "home_consumption"


def _site_transfer_removals(
    session: Session, org_id: UUID, start: date, end: date, licence_id: UUID | None
) -> list[Removal]:
    """Dispatches between sites recorded as removals for home consumption from this CCA, or from any when None."""
    from app.core.db.models.site_transfer import SiteStockTransfer

    out = []
    rows = (
        session.query(SiteStockTransfer)
        .filter(
            SiteStockTransfer.org_id == org_id,
            SiteStockTransfer.occurred_on >= start,
            SiteStockTransfer.occurred_on < end,
        )
        .order_by(SiteStockTransfer.occurred_on, SiteStockTransfer.id)
        .all()
    )
    items = (
        {
            i.id: i
            for i in session.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_({r.source_item_id for r in rows}))
            .all()
        }
        if rows
        else {}
    )
    for transfer in rows:
        evidence = transfer.decision_snapshot or {}
        source = evidence.get("source_licence") if isinstance(evidence, dict) else None
        if not isinstance(source, dict) or (licence_id is not None and source.get("id") != str(licence_id)):
            continue
        if not _for_home_consumption(evidence):
            continue  # CCA to CCA: excise stays unpaid, so not a removal
        item = items.get(transfer.source_item_id)
        if item is None:
            continue
        destination = ((transfer.source_snapshot or {}).get("destination_site") or {}).get("name")
        out.append(
            Removal(
                kind="moved_out",
                occurred_on=transfer.occurred_on,
                recorded_at=transfer.created_at,
                item=item,
                quantity=Decimal(str(transfer.quantity)),
                reference=f"Dispatched to {destination or 'another site'} ({transfer.consignment_reference})",
                abv=_tested_abv(evidence),
                record=f"site_transfer:{transfer.id}",
            )
        )
    return out


def removals_between(
    session: Session, org_id: UUID, start: date, end: date, licence_id: UUID | None = None
) -> list[Removal]:
    """Removals in [start, end). With ``licence_id``, only those from that CCA licence's areas,
    decided from the Customs register on the day of each removal."""
    if licence_id is not None:
        return _cca_removals(session, org_id, start, end, licence_id)
    return _removals(session, org_id, start, end)


def returns_between(
    session: Session, org_id: UUID, start: date, end: date, licence_id: UUID | None = None
) -> list[Removal]:
    """Only what came back into the licensed area in [start, end): the "returned" of ``removals_between``."""
    if licence_id is not None:
        found = _cca_removals(session, org_id, start, end, licence_id, returns_only=True)
    else:
        found = _removals(session, org_id, start, end, returns_only=True)
    return [r for r in found if r.kind == "returned"]


def entry_removals(
    session: Session, org_id: UUID, start: date, end: date, licence_id: UUID | None, paid, returns_only: bool = False
) -> list[Removal]:
    """``removals_between`` for an entry. As one site, an area's flag says whether it is licensed; once a business has
    also worked by licence, so does the Customs register: an area registered then may never have been flagged. Stock
    sent between sites as a removal counts when it was sent, by licence or not, never again when it is sold there."""
    read = returns_between if returns_only else removals_between
    found = read(session, org_id, start, end, licence_id)
    if licence_id is not None:
        return found
    found = [r for r in found if not paid.place.already_left(r)]
    if not returns_only:
        found += _site_transfer_removals(session, org_id, start, end, None)
    if not paid.switched:
        return found
    flagged = {r.record for r in found}
    every = _removals(session, org_id, start, end, licensed_only=False, returns_only=returns_only)
    return found + [
        r for r in every if r.record not in flagged and paid.place.registered(r) and not paid.place.already_left(r)
    ]


def unlodged_removals(session: Session, org_id: UUID, since: date, licence_id: UUID | None, paid) -> list[Removal]:
    """Every removal from ``since`` in a period this licence hasn't lodged, less what other entries dealt with."""
    removals = [
        r
        for r in entry_removals(session, org_id, since, date.max, licence_id, paid)
        if r.kind != "returned" and paid.is_open(licence_id, r.occurred_on)
    ]
    return paid.undeclared(licence_id, removals)


def declared_facts(paid, ledger: UUID | None) -> list[dict]:
    """Every late removal an entry has carried in its totals for this ledger, or a person has left out."""
    from app.features.compliant.modules.nz_alcohol.late_removals import in_total

    return [row for row in paid.carried(ledger) if in_total(row)] + paid.left_out(ledger)


def _one_site_removals(session: Session, org_id: UUID, start: date, end: date, paid, every=False) -> list[Removal]:
    """Removals in days lodged as one site, now that there are several: by the rule that entry was made with, and any
    dispatch between sites dated back into it. Not those of a licence that also lodged the day itself, unless
    ``every``: they settle against its own entry."""
    found = [r for r in entry_removals(session, org_id, start, end, None, paid) if paid.place.was_licensed(r)]
    if every or not any(e.licence_id and e.period_start < end and e.period_end >= start for e in paid.entries):
        return found
    return [r for r in found if not _lodged_by(paid, paid.place.of(r), r.occurred_on)]


def _lodged_by(paid, licence_id: UUID | None, day: date) -> bool:
    return licence_id is not None and any(
        e.licence_id == licence_id and e.period_start <= day <= e.period_end for e in paid.entries
    )


def _ledger_removals(session: Session, org_id: UUID, start: date, end: date, ledger: UUID | None, paid) -> list:
    """Every removal in days this ledger has lodged."""
    if ledger is None and paid.switched:
        return _one_site_removals(session, org_id, start, end, paid)
    return entry_removals(session, org_id, start, end, ledger, paid)


def _cca_removals(
    session: Session, org_id: UUID, start: date, end: date, licence_id: UUID, returns_only: bool = False
) -> list[Removal]:
    # A tasting whose record names no CCA is a problem for every CCA's entry (unassigned_tastings), never dropped.
    area = Places(session, org_id)
    moves = area.moves_between(start, end)
    found = _removals(session, org_id, start, end, licensed_only=False, returns_only=returns_only)
    out = [r for r in found if area.of(r, moves) == licence_id]
    if not returns_only:
        out.extend(_site_transfer_removals(session, org_id, start, end, licence_id))
    return out


def _outing_returns(session: Session, org_id: UUID, start: date, end: date) -> list[Removal]:
    """Unopened bottles back from a tasting or event: duty was recorded when they left, so
    they are listed as a possible credit to raise with Customs, never deducted."""
    from app.features.tastings.models import Tasting, TastingAllocation

    rows = (
        session.query(TastingAllocation, InventoryItem, Tasting)
        .join(
            InventoryItem,
            (InventoryItem.org_id == TastingAllocation.org_id) & (InventoryItem.id == TastingAllocation.return_item_id),
        )
        .join(Tasting, (Tasting.org_id == TastingAllocation.org_id) & (Tasting.id == TastingAllocation.tasting_id))
        .filter(TastingAllocation.org_id == org_id, TastingAllocation.returned_units > 0)
        .all()
    )
    out = []
    for line, item, outing in rows:
        back = date.fromisoformat(((item.extra_data or {}).get("duty_paid_return") or {}).get("returned_on"))
        if start <= back < end:
            out.append(
                Removal(
                    kind="returned",
                    occurred_on=back,
                    recorded_at=item.created_at,
                    item=item,
                    quantity=Decimal(str(line.returned_units)),
                    reference=f"Back from {outing.title}",
                    record=f"tasting_return:{line.id}",
                )
            )
    return out


def unassigned_tastings(session: Session, org_id: UUID, start: date, end: date) -> list[dict]:
    """Tasting removals in the period whose record names no source CCA."""
    from app.features.tastings.services.excise_adapter import legacy_removals

    return [
        {
            "product": (r.frozen_basis or {}).get("product") or "Tasting",
            "reason": "This tasting removal has no recorded source CCA",
            "removals": 1,
            "reference": r.reference,
        }
        for r in legacy_removals(session, org_id, start, end)
        if not ((r.frozen_basis or {}).get("source_cca") or {}).get("id")
    ]


def _removals(
    session: Session, org_id: UUID, start: date, end: date, licensed_only: bool = True, returns_only: bool = False
) -> list[Removal]:
    locations = {loc.id: loc for loc in session.query(StockLocation).filter(StockLocation.org_id == org_id).all()}
    out = [] if returns_only else _sales(session, org_id, start, end, locations, licensed_only)
    out.extend(_moves(session, org_id, start, end, locations, ("in",) if returns_only else ("out", "in")))
    if not returns_only:
        from app.features.tastings.services.excise_adapter import legacy_removals

        out.extend(legacy_removals(session, org_id, start, end))
    out.extend(_outing_returns(session, org_id, start, end))
    out.extend(_customer_returns(session, org_id, start, end, locations, licensed_only))
    if not returns_only:
        out.extend(_contract_dispatches(session, org_id, start, end, locations, licensed_only))
    return out


def _sales(
    session: Session, org_id: UUID, start: date, end: date, locations: dict, licensed_only: bool
) -> list[Removal]:
    from app.features.compliant.modules.nz_alcohol import cca_transfers
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.models.xero_invoice import XeroInvoice

    out: list[Removal] = []
    rows = (
        session.query(SalesFifoAllocation, XeroInvoice)
        .join(
            XeroInvoice,
            (XeroInvoice.org_id == SalesFifoAllocation.org_id)
            & (XeroInvoice.xero_invoice_id == SalesFifoAllocation.xero_invoice_id),
        )
        .filter(SalesFifoAllocation.org_id == org_id, XeroInvoice.date >= start, XeroInvoice.date < end)
        .all()
    )
    item_ids = {a.inventory_item_id for a, _ in rows}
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
    contact_ids = {inv.contact_id for _, inv in rows if inv.contact_id}
    contacts = (
        {
            c.id: c.name
            for c in session.query(XeroContact)
            .filter(XeroContact.org_id == org_id, XeroContact.id.in_(contact_ids))
            .all()
        }
        if contact_ids
        else {}
    )
    transfers_by_invoice = cca_transfers.for_invoices(session, org_id, [inv for _, inv in rows])
    for allocation, invoice in rows:
        item = items.get(allocation.inventory_item_id)
        if item is None or (licensed_only and not _licensed(item, locations)):
            continue  # sold from stock already removed (e.g. a rep's car): counted when it left
        if allocation.tasting_allocation_id:
            continue  # sold at a tasting or event: removed when they left
        transfer = transfers_by_invoice.get(invoice.xero_invoice_id)
        out.append(
            Removal(
                kind="cca_transfer" if transfer else "sale",
                occurred_on=invoice.date,
                recorded_at=allocation.created_at,
                item=item,
                quantity=Decimal(str(allocation.quantity)),
                reference=invoice.invoice_number or invoice.xero_invoice_id,
                customer=contacts.get(invoice.contact_id),
                transfer=transfer,
                record=f"sale:{allocation.id}",
                invoice_id=invoice.xero_invoice_id,
            )
        )
    return out


def _moves(
    session: Session, org_id: UUID, start: date, end: date, locations: dict, directions: tuple[str, ...]
) -> list[Removal]:
    out: list[Removal] = []
    transfers = (
        session.query(StockTransfer)
        .filter(
            StockTransfer.org_id == org_id,
            StockTransfer.occurred_on >= start,
            StockTransfer.occurred_on < end,
            StockTransfer.direction.in_(directions),
        )
        .all()
    )
    t_items = {t.from_item_id for t in transfers}
    t_map = (
        {
            i.id: i
            for i in session.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(t_items))
            .all()
        }
        if t_items
        else {}
    )
    for t in transfers:
        item = t_map.get(t.from_item_id)
        if item is None:
            continue
        dest = locations.get(t.to_location_id)
        out.append(
            Removal(
                kind="moved_out" if t.direction == "out" else "returned",
                occurred_on=t.occurred_on,
                recorded_at=t.created_at,
                item=item,
                quantity=Decimal(str(t.quantity)),
                reference=f"Moved to {dest.name}" if dest else "Moved to the licensed area",
                record=f"move:{t.id}",
                lot_id=t.to_item_id if t.direction == "in" else None,
            )
        )
    return out


def _customer_returns(
    session: Session, org_id: UUID, start: date, end: date, locations: dict, licensed_only: bool = True
) -> list[Removal]:
    """Goods a customer sent back into stock (GL-P01b). Duty was recorded when they were sold,
    so a return received into the licensed area is listed as a possible credit to raise with
    Customs, never deducted. Classified by where it was *received* (stored on the return), not
    where the lot sits now. Destroyed returns put nothing back, so they are not listed."""
    from app.features.crm.models.sales_return import SalesReturn

    rows = (
        session.query(SalesReturn, InventoryItem)
        .join(
            InventoryItem,
            (InventoryItem.org_id == SalesReturn.org_id) & (InventoryItem.id == SalesReturn.resulting_lot_id),
        )
        .filter(
            SalesReturn.org_id == org_id,
            SalesReturn.received_on >= start,
            SalesReturn.received_on < end,
            SalesReturn.condition != "destroyed",
        )
        .all()
    )
    out = []
    for ret, item in rows:
        place = locations.get(ret.location_id) if ret.location_id else None
        in_bond = ret.location_id is None or bool(place and place.inside_licensed_area)
        if licensed_only and not in_bond:
            continue
        out.append(
            Removal(
                kind="returned",
                occurred_on=ret.received_on,
                recorded_at=ret.created_at,
                item=item,
                quantity=Decimal(str(ret.quantity)),
                reference=f"Customer return: {ret.product_name} ({ret.condition})",
                received_at={"site_id": ret.site_id, "location_id": ret.location_id},
                record=f"return:{ret.id}",
            )
        )
    return out


def _contract_dispatches(
    session: Session, org_id: UUID, start: date, end: date, locations: dict, licensed_only: bool = True
) -> list[Removal]:
    """GL-P08: a contract order's goods leaving the CCA, on the NZ day they left.

    Producer-liable goods are a removal for duty; customer-liable goods are a transfer to the
    customer's CCA, listed with the other transfers and left out of duty.
    """
    from zoneinfo import ZoneInfo

    from app.features.contract_manufacturing.models.dispatch import ContractDispatch, ContractDispatchLine
    from app.features.contract_manufacturing.models.orders import ContractOrder
    from app.features.contract_manufacturing.services.dispatches import dispatch_dict

    nz = ZoneInfo("Pacific/Auckland")
    rows = (
        session.query(ContractDispatch, ContractOrder.reference)
        .join(
            ContractOrder,
            (ContractOrder.org_id == ContractDispatch.org_id) & (ContractOrder.id == ContractDispatch.order_id),
        )
        .filter(
            ContractDispatch.org_id == org_id,
            ContractDispatch.moved_at >= datetime.combine(start, datetime.min.time(), tzinfo=nz),
            ContractDispatch.moved_at < datetime.combine(end, datetime.min.time(), tzinfo=nz),
        )
        .all()
    )
    if not rows:
        return []
    lines = (
        session.query(ContractDispatchLine)
        .filter(
            ContractDispatchLine.org_id == org_id,
            ContractDispatchLine.dispatch_id.in_([d.id for d, _ in rows]),
        )
        .all()
    )
    items = {
        i.id: i
        for i in session.query(InventoryItem).filter(
            InventoryItem.org_id == org_id, InventoryItem.id.in_({line.inventory_item_id for line in lines})
        )
    }
    by_dispatch: dict = {}
    for line in lines:
        by_dispatch.setdefault(line.dispatch_id, []).append(line)
    out: list[Removal] = []
    for dispatch, reference in rows:
        transfer = None
        if dispatch.treatment == "cca_transfer":
            d = dispatch_dict(dispatch)
            transfer = {
                "contract_dispatch_id": d["id"],
                "destination": {"name": dispatch.destination_name, "cca_code": dispatch.destination_cca},
                "status": d["status"],
                "departure": {
                    k: d[k] for k in ("moved_at", "carrier", "consignment_note", "received_on", "receipt_reference")
                },
            }
        for line in by_dispatch.get(dispatch.id, []):
            item = items.get(line.inventory_item_id)
            if item is None or (licensed_only and not _licensed(item, locations)):
                continue  # already outside the licensed area: counted when it left
            out.append(
                Removal(
                    kind="cca_transfer" if transfer else "contract_dispatch",
                    occurred_on=dispatch.moved_at.astimezone(nz).date(),
                    recorded_at=dispatch.created_at,
                    item=item,
                    quantity=Decimal(str(line.quantity)),
                    reference=f"{reference} dispatch",
                    customer=dispatch.destination_name,
                    transfer=transfer,
                    record=f"contract_dispatch:{line.id}",
                )
            )
    return out


# --- litres of alcohol ----------------------------------------------------------------------


def _lot_abv(
    session: Session,
    item: InventoryItem,
    profile: AlcoholProductProfile | None,
    step: ExecutionStep | None = None,
    *,
    step_first: bool = False,
) -> Decimal | None:
    """ABV from the lot, else the step that made it, else the product profile. ``step_first``: the
    caller names the producing step (an output reconciled into an older lot), so that step's ABV
    wins over whatever the older lot recorded."""
    raw = None
    if step_first and step is not None:
        raw = (step.execution_data or {}).get(ABV_PROMPT_LABEL)
    if raw in (None, ""):
        raw = (item.extra_data or {}).get("abv_percent")
    if raw in (None, "") and (item.source_execution_step_id or step is not None):
        step = step or session.get(ExecutionStep, item.source_execution_step_id)
        raw = (step.execution_data or {}).get(ABV_PROMPT_LABEL) if step is not None else None
    if raw in (None, "") and profile is not None and profile.abv_percent is not None:
        raw = profile.abv_percent
    try:
        return Decimal(str(raw)) if raw not in (None, "") else None
    except Exception:
        return None


def _tested_abv(evidence: dict) -> Decimal | None:
    """The strength tested for a dispatch, frozen in its decision. Customs takes the tested strength over the target."""
    basis = evidence.get("removal_basis")
    try:
        tested = Decimal(str(basis["measured_abv_percent"]))
    except (KeyError, TypeError, InvalidOperation):
        return None
    return tested if tested.is_finite() else None


def _removal_abv(session: Session, removal: Removal, profile: AlcoholProductProfile | None) -> Decimal | None:
    return removal.abv if removal.abv is not None else _lot_abv(session, removal.item, profile)


def _litres(quantity: Decimal, unit: str, profile: AlcoholProductProfile | None) -> Decimal | None:
    u = normalize_unit(unit)
    if u == "l":
        return quantity
    if u == "ml":
        return quantity / 1000
    if is_count_unit(u):
        if profile is None or not profile.pack_volume_ml:
            return None
        return quantity * Decimal(str(profile.pack_volume_ml)) / 1000
    return None


def alcohol_in(session: Session, removal: Removal, profiles: ProductProfiles) -> dict | None:
    """``{product, output_id, item_id, lal}`` of one removal, or None when its alcohol can't be worked out or it is
    marked "Not alcohol"."""
    fact = removal.frozen_basis
    if _left_out(session, removal, profiles) or (fact or {}).get("problems"):
        return None
    lot = str(removal.item.id) if removal.item.id else None
    if fact is not None:
        return {
            "product": fact["product"],
            "output_id": fact.get("source_output_id"),
            "item_id": lot,
            "lal": fact["lal"],
        }
    profile = profiles.for_item(removal.item)
    litres = _litres(removal.quantity, removal.item.unit, profile)
    abv = _removal_abv(session, removal, profile)
    if _setup_problem(removal.item, profiles, profile, litres, abv) is not None:
        return None
    return {
        "product": profiles.label(profile, removal.item.source_output_id, _base_name(removal.item.name)),
        "output_id": str(profile.output_id),
        "item_id": lot,
        "lal": _s((litres * abv / 100).quantize(_Q4)),
    }


def less(removal: Removal, quantity: Decimal) -> Removal:
    """The same removal of only ``quantity``. A tasting's recorded litres and duty are cut by the same share."""
    fact = removal.frozen_basis
    if fact is None:
        return replace(removal, quantity=quantity)
    share = quantity / removal.quantity
    cut = {key: _s(Decimal(str(fact[key])) * share) for key in ("litres", "lal") if fact.get(key) is not None}
    for key in ("duty", "levy", "gst"):
        if fact.get(key) is not None:
            cut[key] = f"{(Decimal(str(fact[key])) * share).quantize(_Q2, ROUND_HALF_UP):f}"
    return replace(removal, quantity=quantity, frozen_basis={**fact, **cut, "quantity": _s(quantity)})


def _rate_for(rates: list[ExciseRate], tariff_item: str | None, on: date) -> ExciseRate | None:
    code = excise_tariff.item_code(tariff_item)
    candidates = [r for r in rates if excise_tariff.item_code(r.tariff_item) == code and r.effective_from <= on]
    # Older rows can hold two spellings for one date: the upper-case one, which is how rates are now saved, wins.
    return max(candidates, key=lambda r: (r.effective_from, r.tariff_item == code)) if candidates else None


def tariff_item_for(profile: AlcoholProductProfile | None, abv: Decimal | None) -> str | None:
    """The tariff item a product is entered under: the one typed on the profile, else its product type's band."""
    if profile is None:
        return None
    if profile.customs_product_code:
        return profile.customs_product_code
    band = excise_tariff.classify(getattr(profile, "excise_category", None), abv)
    return band.item if band else None


def resolve_rate(rates: list[ExciseRate], tariff_item: str | None, on: date) -> tuple[Decimal, str] | None:
    """(rate, basis) for a tariff item on a date: the org's own rate first, then the built-in guide."""
    own = _rate_for(rates, tariff_item, on)
    if own is not None:
        return Decimal(str(own.rate_per_lal)), excise_tariff.basis_for_item(tariff_item)
    return excise_tariff.rate_for_item(tariff_item, on)


def duty_for(rate: tuple[Decimal, str] | None, litres: Decimal, lal: Decimal) -> Decimal | None:
    if rate is None:
        return None
    base = lal if rate[1] == excise_tariff.PER_LAL else litres
    return (base * rate[0]).quantize(_Q2, ROUND_HALF_UP)


def _base_name(name: str) -> str:
    """Library stock of a product is excised as that product."""
    marker = " - "
    if marker in name and name.lower().endswith("library stock"):
        return name.rsplit(marker, 1)[0]
    return name


# Public names for other modules (costing's litres split reads volumes the same way duty does).
def litres_of(quantity: Decimal, unit: str, profile: AlcoholProductProfile | None) -> Decimal | None:
    """Litres in ``quantity`` of ``unit``: L and ml directly, a count unit by the profile's pack size."""
    return _litres(quantity, unit, profile)


def product_base_name(name: str) -> str:
    """The product a lot is excised as: Library stock of a product counts as that product."""
    return _base_name(name)


def compute_lines(session: Session, org_id: UUID, removals: list[Removal], rate_date: date) -> dict:
    # A lot's profile is its output's (wb NAMEID-EXCISE), never a same-named one.
    profiles = ProductProfiles(session, org_id)
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    return _period_lines(session, removals, rate_date, profiles, rates)


def _setup_problem(item: InventoryItem, profiles: ProductProfiles, profile, litres, abv) -> dict | None:
    """Why this stock's alcohol can't be worked out, or None when it can."""
    doubt = _strength_doubt(profile, abv)
    if profile is not None and litres is not None and abv is not None and doubt is None:
        return None
    output_id = profiles.setup_output_id(item.source_output_id)
    marked = profiles.is_not_alcohol(item.source_output_id)
    return {
        "product": profiles.label(profile, item.source_output_id, _base_name(item.name)),
        "reason": (
            f"Marked as not alcohol, but a batch records {_s(abv)}% ABV"
            if marked and abv is not None
            else doubt
            if doubt
            else "Not set up as an excise product"
            if profile is None
            else ("Pack volume missing" if litres is None else "No ABV recorded for this batch or product")
        ),
        # Ids for the Settings link, never shown: which product row to open.
        "profile_id": str(profile.id) if profile is not None else None,
        "output_id": str(output_id) if output_id is not None else None,
        # Offer "Not alcohol" here only when nothing we can see says otherwise; the server checks again.
        "can_mark_not_alcohol": bool(profile is None and output_id and not marked and not (abv and abv > 0)),
    }


def set_up_below_duty(profile: AlcoholProductProfile | None) -> bool:
    """Whether a product is set up at 1.15% ABV or less with no tariff item typed for it."""
    if profile is None or profile.customs_product_code or profile.abv_percent is None:
        return False
    return 0 <= profile.abv_percent <= excise_tariff.NOT_DUTIABLE_MAX_ABV


def is_below_duty(profile: AlcoholProductProfile | None, abv: Decimal | None) -> bool:
    """Whether stock of ``abv`` owes no excise because it is too weak: its product's setup has to say so as well."""
    return set_up_below_duty(profile) and abv is not None and 0 <= abv <= excise_tariff.NOT_DUTIABLE_MAX_ABV


def _strength_doubt(profile: AlcoholProductProfile | None, abv: Decimal | None) -> str | None:
    """Why a batch recorded at 1.15% ABV or less can't be left out: its product's setup doesn't say the same."""
    if profile is None or profile.customs_product_code or abv is None or is_below_duty(profile, abv):
        return None
    if abv > excise_tariff.NOT_DUTIABLE_MAX_ABV:
        return None
    if profile.abv_percent is None:
        return f"A batch records {_s(abv)}% ABV, but the product has no strength. Add it, or correct the batch"
    return f"A batch records {_s(abv)}% ABV, but the product is set up at {_s(profile.abv_percent)}%. Correct one"


def _left_out(session: Session, removal: Removal, profiles: ProductProfiles) -> dict | None:
    """Why a removal owes no excise and is only listed, or None: its product is marked "Not alcohol" with no strength
    of its own on record, or it is too weak to be dutiable. A sale to another CCA is a movement whatever its strength."""
    if removal.frozen_basis is not None:
        return tasting_left_out(removal.frozen_basis, profiles)
    output_id = removal.item.source_output_id
    profile = profiles.for_output(output_id)
    below = removal.kind != "cca_transfer" and set_up_below_duty(profile)
    if not below and not profiles.is_not_alcohol(output_id):
        return None
    abv = _removal_abv(session, removal, profile)
    if profiles.is_not_alcohol(output_id, abv):
        return {"reason": "not_alcohol"}
    if below and is_below_duty(profile, abv):
        return {"reason": "low_strength", "abv_percent": _s(abv)}
    return None


def tasting_left_out(fact: dict, profiles: ProductProfiles) -> dict | None:
    """``_left_out`` for stock a tasting recorded: its record is never rewritten, only read as its product is set up
    now. The entry, the licensed-area record and the tasting itself all ask here."""
    output_id, abv = fact.get("source_output_id"), as_decimal(fact.get("abv_percent"))
    if profiles.is_not_alcohol(output_id, abv):
        return {"reason": "not_alcohol"}
    if is_below_duty(profiles.for_output(output_id), abv) and not fact.get("tariff_item"):
        return {"reason": "low_strength", "abv_percent": _s(abv)}
    return None


def _declared_as_alcohol(session: Session, profiles: ProductProfiles) -> set[UUID]:
    """The products a lodged entry has ever declared any litres of alcohol for."""
    declared = lodged_between(session, profiles.org_id, None, date.max)
    return {profiles.setup_output_id(row["output_id"]) for row in declared if Decimal(row["measure"]) > 0}


def _list_left_out(rows: list[tuple[Removal, dict, dict]], profiles: ProductProfiles) -> list[dict]:
    """What was left out, one row per product, unit and reason, naming each removal. ``rows`` are
    ``(removal, why, extra)``: ``why`` is from ``_left_out``, ``extra`` names the period a late one belongs to."""
    products: dict = {}
    for r, why, extra in rows:
        source = (r.frozen_basis or {}).get("source_output_id") if r.frozen_basis else r.item.source_output_id
        output_id = profiles.setup_output_id(as_uuid(source))
        unit = normalize_unit(r.item.unit)
        row = products.setdefault(
            (output_id, unit, *why.values()),
            {
                "product": profiles.label(profiles.for_output(output_id), output_id, _base_name(r.item.name)),
                "output_id": str(output_id),
                **why,
                "quantity": Decimal("0"),
                "unit": r.item.unit,
                "removals": [],
            },
        )
        row["quantity"] += Decimal(str(r.quantity))
        row["removals"].append(
            {
                "record": r.record,
                "kind": r.kind,
                "item_id": str(r.item.id) if r.item.id else None,
                "date": r.occurred_on.isoformat(),
                "reference": r.reference,
                "quantity": _s(r.quantity),
                **extra,
            }
        )
    out = [{**row, "quantity": _s(row["quantity"])} for row in products.values()]
    return sorted(out, key=lambda row: (row["product"].casefold(), *_left_out_key(row)))


def _left_out_key(row: dict) -> tuple:
    """What makes two left-out rows the same one. Entries lodged before rows kept a reason mean "Not alcohol"."""
    unit = normalize_unit(row["unit"])
    return row["output_id"], unit, row.get("reason", "not_alcohol"), row.get("abv_percent", "")


def _period_lines(
    session: Session, removals: list[Removal], rate_date: date, profiles: ProductProfiles, rates: list[ExciseRate]
) -> dict:
    """Value a single period. A position read can reuse its own organisation's reference data."""
    lines: dict = {}
    problems: dict = {}
    returns = []
    transfers = []
    left_out = [(r, why) for r in removals if (why := _left_out(session, r, profiles))]
    if any(r.kind == "returned" for r, _why in left_out):
        # Declared as alcohol before it was marked: duty may have been paid, so one sent back is listed as ever.
        paid = _declared_as_alcohol(session, profiles)
        left_out = [
            (r, why)
            for r, why in left_out
            if r.kind != "returned" or profiles.setup_output_id(r.item.source_output_id) not in paid
        ]
    skipped = {id(r) for r, _why in left_out}
    removals = [r for r in removals if id(r) not in skipped]
    for r in removals:
        if r.frozen_basis is not None:
            continue
        profile = profiles.for_item(r.item)
        product = profiles.label(profile, r.item.source_output_id, _base_name(r.item.name))
        if r.kind == "returned":
            returns.append(
                {
                    "record": r.record,
                    "product": product,
                    # The lot, by id: what its photo and lineage are resolved from (IMG-COMPLIANT).
                    "item_id": str(r.item.id),
                    "quantity": _s(r.quantity),
                    "unit": r.item.unit,
                    "date": r.occurred_on.isoformat(),
                    "reference": r.reference,
                }
            )
            continue
        litres = _litres(r.quantity, r.item.unit, profile)
        abv = _removal_abv(session, r, profile)
        if r.kind == "cca_transfer":
            # Not entered for duty; its LAL is shown when it can be worked out, for the register.
            lal = litres * abv / 100 if litres is not None and abv is not None else None
            transfers.append(
                {
                    "product": product,
                    "item_id": str(r.item.id),
                    "quantity": _s(r.quantity),
                    "unit": r.item.unit,
                    "date": r.occurred_on.isoformat(),
                    "reference": r.reference,
                    "customer": r.customer,
                    "lal": _s(lal.quantize(_Q4)) if lal is not None else None,
                    **(r.transfer or {}),
                }
            )
            continue
        problem = _setup_problem(r.item, profiles, profile, litres, abv)
        if problem is not None:
            key = (profiles.key(profile, as_uuid(problem["output_id"]), product), problem["reason"])
            problems.setdefault(key, {**problem, "removals": 0})["removals"] += 1
            continue
        lal = litres * abv / 100
        tariff = tariff_item_for(profile, abv) or "—"
        unit = "L" if normalize_unit(r.item.unit) in ("l", "ml") else r.item.unit
        # Each profile has one line per tariff, including where its labels have changed.
        line = lines.setdefault(
            (tariff, profile.id),
            {
                "tariff_item": tariff,
                "product": product,
                "units": Decimal("0"),
                "unit": unit,
                "output_id": str(profile.output_id),
                "litres": Decimal("0"),
                "lal": Decimal("0"),
                "levy_cents": Decimal("0"),
                "removals": [],
            },
        )
        line["litres"] += litres
        if normalize_unit(line["unit"]) != normalize_unit(unit):
            line["unit"] = "L"
        if line["unit"] == "L":
            line["units"] = line["litres"]
        else:
            line["units"] += r.quantity
        line["lal"] += lal
        levy = excise_tariff.levy_rate(abv, rate_date)
        line["levy_cents"] += litres * levy[1] if levy else 0
        line["removals"].append(
            {
                "kind": r.kind,
                "record": r.record,
                **({"invoice_id": r.invoice_id} if r.invoice_id else {}),
                "item_id": str(r.item.id),
                "date": r.occurred_on.isoformat(),
                "reference": r.reference,
                "customer": r.customer,
                "batch": r.item.supplier_batch_number or (r.item.extra_data or {}).get("batch_number"),
                "quantity": _s(r.quantity),
                "abv_percent": _s(abv),
                "lal": _s(lal.quantize(_Q4)),
            }
        )
    out_lines = []
    total_lal = Decimal("0")
    total_duty = Decimal("0")
    missing_rates = set()
    ordered_lines = sorted(lines.values(), key=lambda line: (line["tariff_item"], line["product"], line["output_id"]))
    for line in ordered_lines:
        tariff = line["tariff_item"]
        rate = resolve_rate(rates, None if tariff == "—" else tariff, rate_date)
        lal = line["lal"].quantize(_Q4, ROUND_HALF_UP)
        duty = duty_for(rate, line["litres"].quantize(_Q4, ROUND_HALF_UP), lal)
        if rate is None:
            missing_rates.add(tariff)
        total_lal += lal
        total_duty += duty or Decimal("0")
        out_lines.append(
            {
                **line,
                "units": _s(line["units"]),
                "litres": _s(line["litres"].quantize(_Q4, ROUND_HALF_UP)),
                "lal": _s(lal),
                "rate_per_lal": _s(rate[0]) if rate and rate[1] == excise_tariff.PER_LAL else None,
                "rate": _s(rate[0]) if rate else None,
                "basis": rate[1] if rate else None,
                "duty": _s(duty) if duty is not None else None,
            }
        )
    for line in out_lines:
        line.pop("levy_cents", None)
    result = {
        "lines": out_lines,
        "entry": entry_lines(ordered_lines, rates, rate_date),
        "total_lal": _s(total_lal),
        "total_duty": _s(total_duty.quantize(_Q2)),
        "problems": list(problems.values())
        + [
            {"product": t, "reason": "No duty rate for this tariff item at the period start", "removals": 0}
            for t in sorted(missing_rates)
        ]
        + _transfer_problems(transfers),
        "returns": returns,
        "cca_transfers": transfers,
        # One that came back is no credit to raise, unless it was once declared as alcohol (above).
        "not_alcohol": _list_left_out([(r, why, {}) for r, why in left_out if r.kind != "returned"], profiles),
    }
    from app.features.tastings.services.excise_adapter import add_frozen_lines

    return add_frozen_lines(result, removals)


def _transfer_problems(transfers: list[dict]) -> list[dict]:
    """A transfer without its register row is a sale whose movement Customs can't trace yet."""
    invoices = {t["reference"] for t in transfers if t.get("status") == "needs_details"}
    if not invoices:
        return []
    return [
        {
            "product": "Sales to other CCAs",
            "reason": "Record when the goods left and who carried them",
            "removals": len(invoices),
            "link": "transfers",
        }
    ]


def entry_lines(lines: list[dict], rates: list[ExciseRate], rate_date: date) -> dict:
    """The period as Customs' Trade Single Window entry asks for it.

    One line per product under its excise item, in TSW column order: litres (supplementary
    quantity), LAL (statistical quantity), the rate and its basis, duty, alcohol levy and GST
    on the levy. Each line is rounded on its own, as Customs does: Whistlebird's lodged
    September 2026 entry (Wildflower, Solstice, Green Gold) came to duty 2244.10 + levy
    18.21 + GST 2.73 = 2265.04, and merging the two gins into one line gives a levy of 18.20.
    GST is charged on the levy only.
    """
    out = []
    totals = {"duty": Decimal("0"), "levy": Decimal("0"), "gst": Decimal("0")}
    complete = True
    for number, item in enumerate(lines, start=1):
        tariff = item["tariff_item"]
        litres = item["litres"].quantize(_Q3, ROUND_HALF_UP)
        lal = item["lal"].quantize(_Q3, ROUND_HALF_UP)
        rate = resolve_rate(rates, None if tariff == "—" else tariff, rate_date)
        duty = duty_for(rate, litres, lal)
        levy = (item["levy_cents"] / 100).quantize(_Q2, ROUND_HALF_UP)
        gst = (levy * excise_tariff.GST_RATE).quantize(_Q2, ROUND_HALF_UP)
        complete = complete and duty is not None and tariff != "—"
        totals["duty"] += duty or 0
        totals["levy"] += levy
        totals["gst"] += gst
        out.append(
            {
                "line": number,
                "excise_item": tariff,
                "description": item["product"],
                "output_id": item.get("output_id"),
                "units": _s(item["units"]),
                "unit": item["unit"],
                "supplementary_litres": f"{litres:f}",
                "statistical_lal": f"{lal:f}",
                "rate": _s(rate[0]) if rate else None,
                "basis": rate[1] if rate else None,
                "duty": f"{duty:f}" if duty is not None else None,
                "levy": f"{levy:f}",
                "gst_on_levy": f"{gst:f}",
                "total": f"{(duty or 0) + levy + gst:f}" if duty is not None else None,
            }
        )
    return {
        "lines": out,
        "complete": complete,
        "total_duty": f"{totals['duty']:f}",
        "total_levy": f"{totals['levy']:f}",
        "total_gst": f"{totals['gst']:f}",
        "total": f"{totals['duty'] + totals['levy'] + totals['gst']:f}",
    }


def as_decimal(value) -> Decimal | None:
    return Decimal(str(value)) if value not in (None, "") else None


def _s(value) -> str:
    return f"{Decimal(str(value)).normalize():f}"


def measure(
    session: Session,
    org_id: UUID,
    pairs: list,
    on: date,
    step_overrides: list[UUID | ExecutionStep | None] | None = None,
    output_overrides: list[UUID | None] | None = None,
) -> list[dict]:
    """Litres, ABV, LAL and duty at ``on`` for (item, quantity) pairs: stocktake lines, stock position.

    Fields are None where they can't be worked out (not an excise product, no pack volume,
    no ABV, or no rate), so callers show a gap instead of a wrong number.
    """
    return measure_many(
        session,
        org_id,
        {on: pairs},
        step_overrides={on: step_overrides} if step_overrides is not None else None,
        output_overrides={on: output_overrides} if output_overrides is not None else None,
    )[on]


def measure_many(
    session: Session,
    org_id: UUID,
    groups: dict[date, list],
    step_overrides: dict[date, list[UUID | ExecutionStep | None]] | None = None,
    output_overrides: dict[date, list[UUID | None]] | None = None,
) -> dict[date, list[dict]]:
    """Measure dated groups of stock pairs while loading profiles, rates and steps once.

    A pair's profile is its lot's output's (``source_output_id``, NAMEID-EXCISE); ``output_overrides``
    names the output instead where the caller knows it better (a batch output reconciled into an
    older lot that carries none).
    """
    if not groups:
        return {}

    profiles = profiles_by_output(session, org_id)
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    step_ids = {
        item.source_execution_step_id for pairs in groups.values() for item, _ in pairs if item.source_execution_step_id
    }
    for overrides in (step_overrides or {}).values():
        step_ids.update(
            override if isinstance(override, UUID) else override.id for override in overrides if override is not None
        )
    steps = (
        {
            step.id: step
            for step in session.query(ExecutionStep)
            .filter(ExecutionStep.org_id == org_id, ExecutionStep.id.in_(step_ids))
            .all()
        }
        if step_ids
        else {}
    )
    result: dict[date, list[dict]] = {}
    for on, pairs in groups.items():
        overrides = step_overrides.get(on) if step_overrides is not None else None
        outputs = output_overrides.get(on) if output_overrides is not None else None
        out = []
        for index, (item, quantity) in enumerate(pairs):
            output_id = (outputs[index] if outputs is not None else None) or item.source_output_id
            profile = profiles.get(output_id) if output_id is not None else None
            qty = Decimal(str(quantity))
            if not qty.is_finite():
                out.append({"litres": None, "abv_percent": None, "lal": None, "duty": None})
                continue
            litres = _litres(abs(qty), item.unit, profile)
            override = overrides[index] if overrides is not None else None
            override_id = override if isinstance(override, UUID) else override.id if override is not None else None
            step = steps.get(override_id) if override_id is not None else steps.get(item.source_execution_step_id)
            abv = _lot_abv(session, item, profile, step, step_first=override_id is not None)
            lal = (litres * abv / 100).quantize(_Q4, ROUND_HALF_UP) if litres is not None and abv is not None else None
            rate = resolve_rate(rates, tariff_item_for(profile, abv), on) if profile else None
            duty = duty_for(rate, litres.quantize(_Q4, ROUND_HALF_UP), lal) if lal is not None else None
            sign = -1 if qty < 0 else 1
            out.append(
                {
                    "litres": _s(sign * litres.quantize(_Q4, ROUND_HALF_UP)) if litres is not None else None,
                    "abv_percent": _s(abv) if abv is not None else None,
                    "lal": _s(sign * lal) if lal is not None else None,
                    "duty": f"{sign * duty:f}" if duty is not None else None,  # keeps cents: 138.20
                }
            )
        result[on] = out
    return result


def _facts_at_site(session: Session, org_id: UUID, facts: list[tuple], site_id: UUID) -> list[tuple]:
    """The part of each lodged fact that left this site, by the lots it names. One that names no lot
    was lodged before entries kept them, so its site isn't known and it is left out."""
    named = {item_id for _, _, ids in facts for item_id in ids if item_id}
    here = {
        item_id
        for (item_id,) in session.query(InventoryItem.id).filter(
            InventoryItem.org_id == org_id, InventoryItem.id.in_(named), InventoryItem.site_id == site_id
        )
    }
    out = []
    for fact, output_id, ids in facts:
        if ids and ids <= here:
            out.append((fact, output_id, ids))
        elif ids & here:
            rows = [r for r in fact["removals"] if as_uuid(r.get("item_id")) in here]
            lal = sum((Decimal(str(r["lal"])) for r in rows), Decimal("0"))
            out.append(({**fact, "lal": _s(lal)}, output_id, ids & here))
    return out


def lodged_between(
    session: Session, org_id: UUID, start: date | None, end: date, site_id: UUID | None = None
) -> list[dict]:
    """LAL by output in lodged entries starting in [start, end), including the late removals in their totals.
    With ``site_id``, only what left that site: one licence's entry can cover several."""
    from app.features.compliant.modules.nz_alcohol.late_removals import in_total, left_out_of_lodged

    query = session.query(ExciseLodgement).filter(ExciseLodgement.org_id == org_id, ExciseLodgement.period_start < end)
    if start is not None:
        query = query.filter(ExciseLodgement.period_start >= start)
    facts = []
    for lodgement in query.all():
        snap = lodgement.snapshot or {}
        # Left out because its duty was paid another way: declared, unless it was put back since.
        elsewhere = [r for r in left_out_of_lodged(session, org_id, snap) if r["put_back_at"] is None]
        for fact in [*snap.get("lines", []), *filter(in_total, snap.get("adjustments", [])), *elsewhere]:
            if fact["lal"] is None:
                continue
            item_ids = {as_uuid(removal.get("item_id")) for removal in fact.get("removals", [fact])}
            facts.append((fact, as_uuid(fact.get("output_id")), item_ids))

    if site_id is not None and facts:
        facts = _facts_at_site(session, org_id, facts, site_id)

    # A pre-identity snapshot can be tied back through its recorded lots when they all agree.
    old_item_ids = {item_id for _, output_id, ids in facts if output_id is None for item_id in ids if item_id}
    outputs = (
        dict(
            session.query(InventoryItem.id, InventoryItem.source_output_id)
            .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(old_item_ids))
            .all()
        )
        if old_item_ids
        else {}
    )
    profiles = ProductProfiles(session, org_id)
    totals = {}
    for fact, output_id, item_ids in facts:
        if output_id is None:
            candidates = set()
            for item_id in item_ids:
                candidates.add(profiles.setup_output_id(outputs.get(item_id)))
            if len(candidates) == 1:
                output_id = candidates.pop()
        product = profiles.label(None, output_id, fact["product"])
        key = (output_id, product if output_id is None else None)
        row = totals.setdefault(key, {"output_id": output_id, "product": product, "measure": Decimal("0")})
        row["measure"] += Decimal(str(fact["lal"]))
    return [{**row, "measure": _s(row["measure"])} for row in totals.values()]


# --- drafts, lodging, reminders ---------------------------------------------------------------


def settings_for(profile) -> dict:
    settings = (getattr(profile, "settings", None) or {}) if profile is not None else {}
    frequency = settings.get("excise_frequency") if settings.get("excise_frequency") in FREQUENCIES else "monthly"
    tracking_from = settings.get("excise_tracking_from")
    created = getattr(profile, "created_at", None)
    reminders_from = tracking_from or (created.date().isoformat() if created is not None else None)
    return {"frequency": frequency, "tracking_from": tracking_from, "reminders_from": reminders_from}


def tracked_from(session: Session, org_id: UUID) -> date:
    """The day this organisation's entries are kept in biz-e from ("Remind me from"), or the first there could be."""
    from app.features.compliant.models import ComplianceProfile

    profile = session.query(ComplianceProfile).filter(ComplianceProfile.org_id == org_id).one_or_none()
    since = settings_for(profile)["reminders_from"]
    return date.fromisoformat(since) if since else date(1900, 1, 1)


def _licence_dict(licence) -> dict:
    return {"id": str(licence.id), "number": licence.number, "name": licence.name, "kind": licence.kind}


def _lodged_for(paid, licence_id: UUID | None) -> list[ExciseLodgement]:
    """The entries that leave this licence nothing to lodge for their days (``DutyPaid.covering``)."""
    return paid.covering(licence_id)


def _in_force(licence, start: date, end: date) -> bool:
    return licence.valid_from < end and (licence.valid_until is None or licence.valid_until >= start)


@dataclass
class _Unsettled:
    """What earlier periods leave for one entry."""

    owed: list[dict]
    credits: list[dict]
    left_out: list[dict]
    duty_paid: list[dict]
    to_check: list[dict]


def unsettled(session: Session, org_id: UUID, start: date, licence_id: UUID | None, paid) -> _Unsettled:
    """What is still to charge or to check on the entry from ``start``: the one place that says so. A draft shows it,
    and what no draft can show is listed by ``not_on_an_entry``."""
    late = _late_adjustments(session, org_id, start, licence_id, paid)
    return _Unsettled(*late, _to_check(paid, licence_id, start))


def _is_nil(entry: dict) -> bool:
    """Whether there is nothing to charge or to check on a draft."""
    return not any(entry[part] for part in ("lines", "adjustments", "problems", "to_check"))


def not_on_an_entry(session: Session, org_id: UUID, frequency: str, today: date, paid) -> list[dict]:
    """Everything still to charge or to check, for the whole business, less what the entries people can open show. So
    nothing is known here and seen nowhere, whichever entries a licence happens to have. An entry shows what belongs
    to a period before its own (``unsettled``), and what left with no licence by its end: what no entry still to lodge
    comes after is left."""
    waiting, licences = [], paid.licences or [None]
    for licence_id in licences:
        late = unsettled(session, org_id, date.max, licence_id, paid)
        waiting += [(licence_id, row, "to_charge") for row in late.owed]
        waiting += [(licence_id, row, "to_check") for row in late.to_check]
    unlicensed = paid.on_no_entry(paid.tracked_from, today + timedelta(days=1))
    if not waiting and not unlicensed:
        return []
    last: dict[UUID | None, date] = {}
    first = [*(row["belongs_to"] for _licence, row, _still in waiting), *(row["date"] for row in unlicensed)]
    oldest = date.fromisoformat(min(first))
    window, closing = period_for(today, frequency)[0], closing_periods(session, org_id, frequency, paid)
    to_lodge = [(start, end, licence) for start, end, licence in closing if start <= today]
    while True:
        for start, end, licence_id, entry in entry_periods(session, org_id, window, frequency, paid):
            # With no licence registered there is only a draft that says to: it shows nothing.
            if entry is None and start <= today and licence_id in paid.licences:
                to_lodge.append((start, end, licence_id))
        if window <= oldest:
            break
        window = previous_period(window, frequency)[0]
    for start, _end, licence_id in to_lodge:
        last[licence_id] = max(start, last.get(licence_id, start))
    numbers = {licence.id: licence.number for licence in paid.register}
    left = [
        {**row, "still": still, "licence": numbers.get(licence_id)}
        for licence_id, row, still in waiting
        if licence_id not in last or row["belongs_to"] >= last[licence_id].isoformat()
    ]
    shown = max((end for _start, end, _licence in to_lodge), default=date.min).isoformat()
    left += [{**row, "still": "no_licence", "licence": None} for row in unlicensed if row["date"] >= shown]
    return sorted(left, key=lambda row: (row["date"], row["reference"], row["record"] or ""))


def _closing_period(session: Session, org_id: UUID, licence, frequency: str, paid) -> tuple[date, date] | None:
    """Where an ended licence settles sales recorded after its last entry was lodged: the period straight after that
    entry, whether that is an ordinary unfiled entry or an extra one after expiry. None when nothing is owed: what is
    only to check needs no entry of its own (``not_on_an_entry``)."""
    lodged = _lodged_for(paid, licence.id)
    if licence.valid_until is None or not lodged:
        return None
    start = max(entry.period_end for entry in lodged) + timedelta(days=1)
    # This can be an ordinary unfiled entry. Keep it reachable just like an extra closing entry.
    if not unsettled(session, org_id, start, licence.id, paid).owed:
        return None
    return entry_period(start, frequency, lodged)[:2]


def closing_periods(session: Session, org_id: UUID, frequency: str, paid) -> list[tuple[date, date, UUID]]:
    """``_closing_period`` of every licence that has one, however long ago it ended."""
    if paid.licences == [None]:
        return []  # as one site, the business's next entry carries them
    found = [(lic.id, _closing_period(session, org_id, lic, frequency, paid)) for lic in paid.register]
    return [(*period, licence_id) for licence_id, period in found if period]


def _own_periods(session: Session, org_id: UUID, licence, periods: list, frequency: str, paid) -> list:
    """Those of ``periods`` this licence has an entry for: lodged, in force then, or its closing one."""
    closing = _closing_period(session, org_id, licence, frequency, paid)
    return [p for p in periods if _is_own(paid, licence, p) or p[:2] == closing]


def _is_own(paid, licence, period: tuple) -> bool:
    """Whether to show this licence a period: it lodged it or was in force then. One lodged as one site before any
    licence began shows for every licence."""
    start, end, entry = period
    if (entry is not None and entry.licence_id is not None) or _in_force(licence, start, end):
        return True
    return entry is not None and not any(_in_force(lic, start, end) for lic in paid.register)


def _one_site_periods(session: Session, org_id: UUID, day: date, frequency: str, paid) -> list[tuple]:
    """``(start, end, licence, entry)`` in the period containing ``day``, now that the business works as one site.

    Days a licence lodged before stay by licence: its entry, and one still to lodge for any other licence in force
    then that hasn't. Every other day is the whole business's."""
    start, end = period_for(day, frequency)
    ours = paid.covering(None)
    theirs = [e for e in paid.entries if e.licence_id is not None and e.period_start < end and e.period_end >= start]
    if not theirs:
        return [(a, b, None, entry) for a, b, entry in periods_within(day, frequency, ours)]
    found = [
        (a, b, entry.licence_id if entry else None, entry)
        for a, b, entry in periods_within(day, frequency, ours + theirs)
    ]
    for licence in paid.register:
        for a, b, entry in periods_within(day, frequency, paid.covering(licence.id)):
            if entry is not None:
                continue
            # Its open days, cut to the runs that another licence lodged.
            for first, last in _runs(
                [(max(a, e.period_start), min(b, e.period_end + timedelta(days=1))) for e in theirs]
            ):
                if _in_force(licence, first, last):
                    found.append((first, last, licence.id, None))
    return sorted(found, key=lambda p: (p[0], p[3] is not None))


def _runs(spans: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Overlapping or touching ``[start, end)`` spans joined; empty ones dropped."""
    out: list[tuple[date, date]] = []
    for start, end in sorted(s for s in spans if s[0] < s[1]):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _licence_periods_within(session: Session, org_id: UUID, day: date, frequency: str, paid) -> list[tuple]:
    """``(licence, its entries in the period containing day)`` for each licence, by number."""
    return [
        (
            licence,
            _own_periods(
                session,
                org_id,
                licence,
                periods_within(day, frequency, _lodged_for(paid, licence.id)),
                frequency,
                paid,
            ),
        )
        for licence in paid.register
    ]


def listed_periods(
    session: Session, org_id: UUID, frequency: str, licence_id: UUID | None, today: date
) -> list[tuple[date, date, ExciseLodgement | None]]:
    """Recent entries and any entry needed to carry late sales."""
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid

    paid = DutyPaid(session, org_id)
    licence = next((lic for lic in paid.register if lic.id == licence_id), None)
    return _listed_for(session, org_id, frequency, licence, today, None, paid)


def _listed_for(session, org_id, frequency, licence, today, since, paid):
    lodged = _lodged_for(paid, licence.id if licence else None)
    recent = recent_periods(today, frequency, lodged, 12, since)
    if licence is None:
        return recent
    closing = _closing_period(session, org_id, licence, frequency, paid)
    found = [p for p in recent if _is_own(paid, licence, p)]
    if closing and closing[0] <= today and closing not in [p[:2] for p in found]:
        found.append((*closing, None))
    return sorted(found, key=lambda p: p[0], reverse=True)


def period_picker(session: Session, org_id: UUID, cfg: dict, licence_id: UUID | None, today: date) -> tuple:
    """Periods for the selected licence and links to outstanding entries on other licences."""
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid

    paid = DutyPaid(session, org_id)
    frequency = cfg["frequency"]
    since = date.fromisoformat(cfg["reminders_from"]) if cfg["reminders_from"] else None
    if paid.switched and paid.licences == [None]:
        return _one_site_picker(session, org_id, frequency, today, since, paid)
    licences = paid.register if per_cca(session, org_id) else []
    if licence_id is None:
        licence_id = next((lic.id for lic in licences if _in_force(lic, *period_for(today, frequency))), None)
    choices = []
    selected = None
    for lic in licences:
        rows = _listed_for(session, org_id, frequency, lic, today, since, paid)
        pending = [a for a, b, rec in rows if not rec and (not since or b > since)]
        if pending:
            choices.append({**_licence_dict(lic), "period_start": min(pending).isoformat()})
            if licence_id is None:
                licence_id = lic.id
        if lic.id == licence_id:
            selected = rows
    if selected is None:
        selected = _listed_for(session, org_id, frequency, None, today, since, paid) if licence_id is None else []
    return selected, choices, licence_id


def _one_site_picker(session: Session, org_id: UUID, frequency: str, today: date, since, paid) -> tuple:
    """``period_picker`` for a business back at one site: one row for each first day, showing what is left to lodge
    before what is lodged, and a link to each licence that still has an entry to lodge from before."""
    rows, start, reached = {}, period_for(today, frequency)[0], 0
    waiting: dict = {}  # by licence: several can still have the same month to lodge
    while reached < 12 or (since and start.year > 1 and start >= period_for(since, frequency)[0]):
        for a, b, licence, entry in _one_site_periods(session, org_id, start, frequency, paid):
            if (reached < 12 or entry is None) and (a not in rows or (entry is None and rows[a][2] is not None)):
                rows[a] = (a, b, entry, licence)
            if entry is None and licence is not None and (not since or b > since):
                waiting[licence] = min(a, waiting.get(licence, a))
        start, reached = previous_period(start, frequency)[0], reached + 1
    choices = [
        {**_licence_dict(lic), "period_start": waiting[lic.id].isoformat()}
        for lic in paid.register
        if lic.id in waiting
    ]
    return [rows[key][:3] for key in sorted(rows, reverse=True)], choices, None


def entry_periods(
    session: Session, org_id: UUID, day: date, frequency: str, paid
) -> list[tuple[date, date, UUID | None, ExciseLodgement | None]]:
    """``(start, end, licence, lodged entry)`` for every entry in the period containing ``day``, oldest first: one
    per CCA licence with several sites, and more when some of its days were lodged at another frequency."""
    if paid.licences == [None] and paid.switched:
        return _one_site_periods(session, org_id, day, frequency, paid)
    if paid.licences == [None]:  # one site (``per_cca``), asked once however many periods are read
        return [
            (start, end, None, entry) for start, end, entry in periods_within(day, frequency, _lodged_for(paid, None))
        ]
    found = [
        (start, end, licence.id, entry)
        for licence, periods in _licence_periods_within(session, org_id, day, frequency, paid)
        for start, end, entry in periods
    ]
    if found:
        return sorted(found, key=lambda p: p[0])
    # With no licence yet there is still the period to ask about, less what was lodged as one site: its draft says to
    # register them.
    return [(start, end, None, entry) for start, end, entry in periods_within(day, frequency, _lodged_for(paid, None))]


def credited_waiting(session: Session, org_id: UUID, start: date, end: date) -> list[dict]:
    """Credited sales dated in [start, end) that have taken no stock, though their goods left or may have
    (CRM-MATCH-CREDITED-SALE): ``went_out`` is None until somebody says, then the units that did and wait for a
    batch. None is in the entry's totals, so the entry names them. Which licence one left isn't known until it takes
    stock, so with several every licence's entry does. A sale to another CCA is left out: no duty is owed on it
    either way. One matched after lodging is carried to the next entry as any late removal is. ``reason`` is why no
    duty can be claimed on the product, as for a removal of it."""
    from app.features.compliant.modules.nz_alcohol import cca_transfers
    from app.features.crm.services.credited_sales import waiting_between

    waiting = waiting_between(session, org_id, start, end)
    if not waiting:
        return []
    transfers = cca_transfers.for_invoices(session, org_id, [invoice for invoice, _sale in waiting])
    profiles = ProductProfiles(session, org_id)
    out = []
    for invoice, sale in waiting:
        if invoice.xero_invoice_id in transfers:
            continue
        profile = profiles.for_output(sale.output_id)
        marked = profiles.is_not_alcohol(sale.output_id)
        out.append(
            {
                "reference": invoice.invoice_number or "Sale with no invoice number",
                "date": sale.sold_on.isoformat(),
                "product": profiles.label(profile, sale.output_id, "Product"),
                "units": _s(sale.sold),
                "credited": _s(sale.credited),
                "went_out": None if sale.asks else _s(sale.sold - sale.not_sent),
                "reason": "Marked as not alcohol" if marked else _no_duty_reason(profile),
            }
        )
    return out


def on_no_entry(session: Session, org_id: UUID, since: date, paid) -> list[dict]:
    """What left from ``since`` on from a place a CCA licence covers at other times but not that day, so it is on no
    licence's entry (EXCISE-SALE-BEFORE-LICENCE). Each row has the ``duty`` it would owe, or why that isn't known. Only
    ever a warning: which licence should answer for it, or whether its duty was paid another way, a person has to say.

    Not listed: stock from a place never licensed, or sent there as a removal, whose duty was paid then; days lodged as
    one site, whose late sales the next entry carries; and what owes nothing. A business that works as one site again
    has the rest on its own entries, all but the days lodged by licence."""
    profiles = ProductProfiles(session, org_id)
    found = [r for r in uncovered(session, org_id, since, date.max, paid) if not _left_out(session, r, profiles)]
    if not found:
        return []
    sites = {s.id: s.name for s in session.query(Site).filter(Site.org_id == org_id)}
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    out = []
    for removal in found:
        # Less what an entry declared when the sale had another date.
        units = paid.sales.left.get(removal.record, removal.quantity)
        if units <= 0:
            continue
        row = _late_row(session, removal if units == removal.quantity else less(removal, units), profiles, rates)
        out.append(
            {
                "record": row["record"],
                "kind": row["kind"],
                "reference": row["reference"],
                "date": row["date"],
                "product": row["product"],
                "quantity": row["quantity"],
                "unit": removal.item.unit,
                "site": sites.get(removal.item.site_id),
                "duty": row.get("duty"),
                "reason": row.get("reason"),
            }
        )
    return sorted(out, key=lambda row: (row["date"], row["reference"], row["product"], row["record"] or ""))


def uncovered(session: Session, org_id: UUID, since: date, until: date, paid) -> list[Removal]:
    """What left in [since, until) from a place a CCA licence covers at other times but not that day. ``on_no_entry``
    says what isn't here."""
    if not paid.register or (paid.licences == [None] and not paid.switched):
        return []
    # As one site an area's own flag counts too: what an entry has, or will have, by that needs no warning.
    whole = [(e.period_start, e.period_end) for e in paid.entries if e.licence_id is None]
    flagged = {r.record for r in _removals(session, org_id, since, until)} if whole or paid.licences == [None] else ()
    found = [
        r
        for r in _removals(session, org_id, since, until, licensed_only=False)
        if r.kind in ("sale", "moved_out", "contract_dispatch")
        and paid.place.of(r) is None
        and not paid.place.never_licensed(r)
        and not (r.record in flagged and _by_the_flag(paid, whole, r.occurred_on))
    ]
    return [r for r in found if r.item.id not in paid.place.sent_out and not paid.place.already_left(r)]


def _by_the_flag(paid, whole: list[tuple[date, date]], day: date) -> bool:
    """Whether a day is on an entry for the whole business: one already lodged, or the next, back at one site."""
    return any(first <= day <= last for first, last in whole) or (paid.licences == [None] and not paid.by_licence(day))


def _no_duty_reason(profile: AlcoholProductProfile | None) -> str | None:
    """Why a product can't be said to owe duty before its batch is known: excise doesn't know it as alcohol, or its
    own strength is under the dutiable minimum and no tariff item was typed for it."""
    if profile is None:
        return "Not set up as an excise product"
    if set_up_below_duty(profile):
        return f"Not dutiable at {_s(profile.abv_percent)}% ABV"
    return None


def draft(
    session: Session,
    org_id: UUID,
    start: date,
    frequency: str,
    today: date | None = None,
    licence_id: UUID | None = None,
    paid=None,
) -> dict:
    """The entry ``start`` is in (``entry_period``): a lodged one, else what is left of its period. With several sites,
    the entry for one CCA licence: the one asked for, else the first by number. ``ccas`` lists the period's licences
    and whether each has been lodged, for choosing between them. ``paid`` is the organisation's ``DutyPaid``, when
    several drafts are read together."""
    from app.features.compliant.modules.nz_alcohol import late_removals
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid

    paid = paid or DutyPaid(session, org_id)
    several = by_licence = per_cca(session, org_id)
    day, chosen, ccas = start, None, []
    if several:
        for lic, periods in _licence_periods_within(session, org_id, day, frequency, paid):
            period = entry_period(day, frequency, _lodged_for(paid, lic.id))
            if period in periods:
                ccas.append((lic, period))
        chosen = next((c for c in ccas if str(c[0].id) == str(licence_id)), None) if licence_id else None
        if licence_id and chosen is None:
            raise ValueError("Choose a CCA licence in force in this period")
        chosen = chosen or (ccas[0] if ccas else None)
        # With no licence at all, what was lodged as one site still shows.
        start, end, lodged = chosen[1] if chosen else entry_period(day, frequency, _lodged_for(paid, None))
    elif paid.switched:
        here = [p for p in _one_site_periods(session, org_id, day, frequency, paid) if p[0] <= day < p[1]]
        licences = {lic.id: lic for lic in paid.register}
        ccas = [(licences[p[2]], (p[0], p[1], p[3])) for p in here if p[2] is not None]
        ccas.sort(key=lambda c: c[0].number)
        chosen = next((c for c in ccas if str(c[0].id) == str(licence_id)), None)
        # A day lodged by licence, first the one still to lodge. Any other day is the whole business's.
        chosen = chosen or next((c for c in ccas if c[1][2] is None), ccas[0] if ccas else None)
        several = chosen is not None
        start, end, lodged = chosen[1] if chosen else (here[0][0], here[0][1], here[0][3])
    else:
        start, end, lodged = entry_period(day, frequency, _lodged_for(paid, None))
    base = {
        "period_start": start.isoformat(),
        "period_end": (end - timedelta(days=1)).isoformat(),
        "label": period_label(start, end),
        "frequency": frequency,
        "due": entry_due(end).isoformat(),
        "open": (today or date.today()) < end,
        "per_cca": several,
        "cca": None,
        "ccas": [{**_licence_dict(lic), "lodged": period[2] is not None} for lic, period in ccas],
        "credited_waiting": credited_waiting(session, org_id, start, end),
        "on_no_entry": [],
    }
    if by_licence or paid.switched:
        # A lodged entry names those of its own days; one still to lodge, earlier ones too, so none is forgotten.
        since = start if lodged is not None else min(start, paid.tracked_from)
        base["on_no_entry"] = paid.on_no_entry(since, end)
    if several:
        if chosen is None and lodged is None:
            # Nothing to lodge against, and no ground for a nil return either.
            return {
                **base,
                "status": "draft",
                "lines": [],
                "returns": [],
                "cca_transfers": [],
                "not_alcohol": [],
                "adjustments": [],
                "left_out": [],
                "to_check": [],
                "declared_elsewhere": [],
                "duty_paid": [],
                "problems": [
                    {
                        "product": "CCA licences",
                        "reason": "Register the CCA licences for your sites so each can lodge its own entry",
                        "removals": 0,
                    }
                ],
                "entry": None,
                "total_lal": None,
                "total_duty": None,
                "nil_return": None,
            }
        if chosen is not None:
            base["cca"] = _licence_dict(chosen[0])
        licence_id = chosen[0].id if chosen is not None else None
    else:
        licence_id = None

    if lodged is not None:
        return {
            **base,
            "not_alcohol": [],
            "declared_elsewhere": [],
            "duty_paid": [],
            "to_check": [],
            **lodged.snapshot,
            # What each credit's bottles owe now: an answer can change after lodging, the entry can't.
            "returns": paid.describe(lodged.snapshot.get("returns", [])),
            "left_out": late_removals.left_out_of_lodged(session, org_id, lodged.snapshot),
            "status": "lodged",
            "lodged_on": lodged.lodged_on.isoformat(),
            "entry_reference": lodged.entry_reference,
            "nil_return": lodged.nil_return,
            # Lodged as one site, before the business worked by licence: its figures aren't this licence's alone.
            "whole_business": several and lodged.licence_id is None,
            # Those still waiting now; the snapshot keeps the ones it was lodged without.
            "credited_waiting": base["credited_waiting"],
            "on_no_entry": base["on_no_entry"],
        }

    elsewhere = late_removals.belonging_to(start, declared_facts(paid, licence_id))
    removals = entry_removals(session, org_id, start, end, licence_id, paid)
    removals = paid.undeclared(licence_id, removals, start)
    period = {"belongs_to": base["period_start"], "belongs_to_label": base["label"]}
    removals, duty_paid = paid.split(removals, ProductProfiles(session, org_id), period)
    current = compute_lines(session, org_id, removals, start)
    # Rates are taken at the period's start; a lodged snapshot above keeps the rates it was filed with.
    base["rates_guide"] = excise_tariff.guide_status(start)
    late = unsettled(session, org_id, start, licence_id, paid)
    adjustments, credits, late_left_out, late_paid = late.owed, late.credits, late.left_out, late.duty_paid
    current["returns"] = paid.describe(current["returns"] + credits)
    current["not_alcohol"] = _join_left_out(current["not_alcohol"], late_left_out)
    late_removals.add_to_totals(current, adjustments)
    for adjustment in adjustments:
        if adjustment.get("unresolved"):
            _add_late_problem(current["problems"], adjustment)
            current["entry"]["complete"] = False
    if licence_id is not None:
        unassigned = unassigned_tastings(session, org_id, start, end)
        if unassigned:
            current["problems"].extend(unassigned)
            if current.get("entry"):
                current["entry"]["complete"] = False
    return {
        **base,
        **current,
        "status": "draft",
        "adjustments": adjustments,
        "left_out": [
            row
            for ledger in [licence_id, *(paid.left_out_before() if _takes_unplaced(paid, licence_id) else [])]
            for row in late_removals.left_out_of_draft(session, org_id, start, ledger)
        ],
        "to_check": late.to_check,
        "declared_elsewhere": elsewhere,
        "duty_paid": duty_paid + late_paid,
    }


def _to_check(paid, licence_id: UUID | None, before: date) -> list[dict]:
    """The sales an earlier entry may have under another number, for this licence's entry: its own, and those that entries
    lodged before a switch may have. Each is listed once."""
    rows = {row["record"]: row for row, _ in paid.late(licence_id).to_check}
    for ledger in paid.before_switch(licence_id):
        for row, removal in paid.late(ledger).to_check:
            if licence_id is None or paid.carrier(removal.item, removal) == licence_id:
                rows.setdefault(row["record"], row)
    return [row for row in rows.values() if row["belongs_to"] < before.isoformat()]


def _takes_unplaced(paid, licence_id: UUID | None) -> bool:
    """Whether what no licence can be found for goes on this one's entries."""
    return paid.licences == [None] or licence_id == paid._first_licence


def _join_left_out(current: list[dict], late: list[dict]) -> list[dict]:
    """The period's own rows with the late ones added to the same product, unit and reason."""
    rows = {_left_out_key(row): row for row in current}
    for row in late:
        same = rows.setdefault(_left_out_key(row), row)
        if same is not row:
            same["quantity"] = _s(Decimal(same["quantity"]) + Decimal(row["quantity"]))
            same["removals"].extend(row["removals"])
    return list(rows.values())


def _add_late_problem(problems: list[dict], adjustment: dict) -> None:
    """A late removal that can't be worked out stops the entry, on one line with others needing the same setup."""
    if "profile_id" not in adjustment:  # a tasting: its own recorded reason
        problems.append({"product": adjustment["product"], "reason": adjustment["reason"], "removals": 1})
        return
    problem = {k: adjustment[k] for k in ("product", "reason", "profile_id", "output_id", "can_mark_not_alcohol")}
    same = next((p for p in problems if all(p.get(k) == v for k, v in problem.items())), None)
    if same is None:
        problems.append({**problem, "removals": 1})
    else:
        same["removals"] += 1


def _still_owed(late: list[dict], carried: list[dict]) -> list[dict]:
    """The late removals no lodged entry has declared yet. Each carried one accounts for one removal, never more.

    It is matched by its record's id. Two kinds of carried removal can't be: one from an entry lodged before entries
    kept that id, and one whose record has since been replaced (editing an invoice puts the line's stock back and
    takes it again, in new records). Those account for one removal alike in period, reference, day and amount: of the
    same lot if there is one, else the same product. Only an entry too old to name either may account for any.
    """
    from app.features.compliant.modules.nz_alcohol.late_removals import alike

    owed = list(late)
    present = {a["record"] for a in late if a["record"]}
    unmatched = []
    for c in carried:
        same = next((a for a in owed if c.get("record") and a["record"] == c["record"] and alike(a) == alike(c)), None)
        if same is not None:
            owed.remove(same)
        elif c.get("record") not in present:
            unmatched.append(c)
    # Every same-lot match first, so a looser one can't take the removal another carried one names exactly.
    for same in (
        lambda c, a: c.get("item_id") and c["item_id"] == a.get("item_id"),
        lambda c, a: c.get("output_id") and c["output_id"] == a.get("output_id"),
        lambda c, a: not (c.get("item_id") or c.get("output_id")) and c.get("product") == a["product"],
        lambda c, a: not (c.get("item_id") or c.get("output_id")),
    ):
        for c in list(unmatched):
            found = next((a for a in owed if alike(a) == alike(c) and same(c, a)), None)
            if found is not None:
                owed.remove(found)
                unmatched.remove(c)
    return owed


def _late_row(session: Session, removal: Removal, profiles: ProductProfiles, rates: list[ExciseRate]) -> dict:
    """One late removal: its own entry line at the rates on the day it left, or why that can't be worked out."""
    row = {
        "item_id": str(removal.item.id) if removal.item.id else None,
        "record": removal.record,
        **({"invoice_id": removal.invoice_id} if removal.invoice_id else {}),
        "reference": removal.reference,
        "date": removal.occurred_on.isoformat(),
        "quantity": _s(removal.quantity),
        "kind": removal.kind,
    }
    fact = removal.frozen_basis
    if fact is not None:  # a tasting: the duty recorded when it left
        row |= {"product": fact["product"], "tariff_item": fact.get("tariff_item")}
        if fact.get("problems"):
            return {**row, "lal": None, "unresolved": True, "reason": "; ".join(fact["problems"])}
        return {
            **row,
            "quantity": fact["quantity"],
            "output_id": fact.get("source_output_id"),
            "lal": fact["lal"],
            "frozen_basis": fact,
            "duty": fact["duty"],
            "rate_date": fact["rate_date"],
        }
    profile = profiles.for_item(removal.item)
    litres = _litres(removal.quantity, removal.item.unit, profile)
    problem = _setup_problem(removal.item, profiles, profile, litres, _removal_abv(session, removal, profile))
    if problem is not None:
        return {**row, **problem, "tariff_item": None, "lal": None, "unresolved": True}
    worked = _period_lines(session, [removal], removal.occurred_on, profiles, rates)
    (line,), (entry_line,) = worked["lines"], worked["entry"]["lines"]
    row |= {
        "product": line["product"],
        "output_id": line["output_id"],
        "unit": line["unit"],
        "tariff_item": line["tariff_item"],
        "lal": line["lal"],
    }
    if not worked["entry"]["complete"]:
        return {
            **row,
            "unresolved": True,
            "reason": "No duty rate for this tariff item on the day it left",
            "profile_id": str(profile.id),
            "can_mark_not_alcohol": False,
        }
    return {
        **row,
        "duty": entry_line["duty"],
        "rate_date": row["date"],
        "entry": {key: value for key, value in entry_line.items() if key != "line"},
    }


@dataclass
class _Late:
    """What earlier lodged periods leave for the next entry, before duty-paid bottles are taken off."""

    owed: list[tuple[dict, Removal]] = field(default_factory=list)
    credits: list[dict] = field(default_factory=list)  # possible credits no lodged entry has listed
    left_out: list[tuple[Removal, dict, dict]] = field(default_factory=list)  # as ``_list_left_out`` takes them
    back: dict[str, Removal] = field(default_factory=dict)  # the goods that came back in ``credits``, by record
    # Sales an old entry may have under another number (``OldRows``): listed, and in no total.
    to_check: list[tuple[dict, Removal]] = field(default_factory=list)


def _late_adjustments(
    session: Session, org_id: UUID, before: date, licence_id: UUID | None, paid
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """``(owed, credits, left out, duty paid)``: removals recorded after their (earlier) period was lodged, not yet
    carried; what may be a duty credit and no entry has listed; the late ones of products marked "Not alcohol", not yet
    listed on an entry; and the late units that owe nothing because their duty is already paid. Per CCA licence when
    one is given: each licence carries only its own."""
    owed, credits, left_out = _carries(session, org_id, licence_id, paid)
    owed = [(row, removal) for row, removal in owed if row["belongs_to"] < before.isoformat()]
    credits = [row for row in credits if row["belongs_to"] < before.isoformat()]
    left_out = [row for row in left_out if row[2]["belongs_to"] < before.isoformat()]
    if not (owed or credits or left_out):
        return [], [], [], []
    profiles = ProductProfiles(session, org_id)
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    out, duty_paid = [], []
    for row, removal in owed:
        period = {key: row[key] for key in ("belongs_to", "belongs_to_label", "ledger") if key in row}
        dutiable, rows = paid.split([removal], profiles, period)
        duty_paid += rows
        if rows:
            out += [{**row, **_late_row(session, r, profiles, rates)} for r in dutiable]
        else:
            out.append(row)
    return out, credits, _list_left_out(left_out, profiles), duty_paid


def entry_rows(snapshot: dict) -> list[dict]:
    """Every removal a lodged entry names, wherever in it."""
    rows = [row for part in ("lines", "not_alcohol") for line in snapshot.get(part, []) for row in line["removals"]]
    for part in ("adjustments", "duty_paid", "declared_elsewhere", "left_out", "cca_transfers"):
        rows += snapshot.get(part, [])
    return rows


def redated_since(
    session: Session, org_id: UUID, entry: ExciseLodgement, removals: list[Removal], old_rows
) -> set[str]:
    """The sales whose invoice was given a date in this period after the entry was lodged (EXCISE-REDATED-SALE-LOST).
    Their stock was taken before, so when that was recorded doesn't say they are late: the entry not naming them does.

    Only an invoice changed since counts, so what an entry never listed for another reason isn't raised years later.
    On an entry from before rows kept the sale's own record, ``old_rows`` says which invoices they are. Stock sold from
    a place it was moved out to is left alone: its duty was due when it moved."""
    from app.features.crm.models.xero_invoice import XeroInvoice

    if entry.created_at is None:
        return set()
    before = {
        r.record: r
        for r in removals
        if r.kind == "sale" and r.invoice_id and r.recorded_at is not None and r.recorded_at <= entry.created_at
    }
    if not before:
        return set()
    rows = entry_rows(entry.snapshot or {})
    named = {row["record"] for row in rows if row.get("record")}
    missing = {k: r for k, r in before.items() if k not in named and not old_rows.on_entry(entry.id, r.invoice_id)}
    if not missing:
        return set()
    changed = {
        invoice_id
        for (invoice_id,) in session.query(XeroInvoice.xero_invoice_id).filter(
            XeroInvoice.org_id == org_id,
            XeroInvoice.xero_invoice_id.in_({r.invoice_id for r in missing.values()}),
            XeroInvoice.updated_at > entry.created_at,
        )
    }
    moved_out = {
        lot
        for (lot,) in session.query(StockTransfer.to_item_id).filter(
            StockTransfer.org_id == org_id,
            StockTransfer.direction == "out",
            StockTransfer.to_item_id.in_({r.item.id for r in missing.values()}),
        )
    }
    return {k for k, r in missing.items() if r.invoice_id in changed and r.item.id not in moved_out}


def _carries(session: Session, org_id: UUID, licence_id: UUID | None, paid) -> tuple[list, list, list]:
    """``(owed, credits, left out)`` for this licence's next entry: its own, and what entries lodged before a switch
    left that falls to it. Those say whose they were (``ledger``), so that is where they count as declared."""
    late, before = paid.late(licence_id), paid.before_switch(licence_id)
    owed, credits, left_out = list(late.owed), list(late.credits), list(late.left_out)
    items = {as_uuid(row.get("item_id")) for ledger in before for row in paid.late(ledger).credits} - {None}
    lots = {}
    if items:
        found = session.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(items))
        lots = {item.id: item for item in found}
    for ledger in before:
        late, mark = paid.late(ledger), {"ledger": str(ledger) if ledger else None}
        # Back at one site, its next entry takes everything. With several, each licence takes its own.
        mine = (lambda *_: True) if licence_id is None else (lambda *of: paid.carrier(*of) == licence_id)
        owed = owed + [({**row, **mark}, r) for row, r in late.owed if mine(r.item, r)]
        left_out += [(r, why, period) for r, why, period in late.left_out if mine(r.item, r)]
        for row in late.credits:
            lot = lots.get(as_uuid(row.get("item_id")))
            back = late.back.get(row.get("record"))
            taken = mine(lot, back, date.fromisoformat(row["date"])) if lot else _takes_unplaced(paid, licence_id)
            credits += [{**row, **mark}] if taken else []
    return owed, credits, left_out


@dataclass
class LodgedPeriod:
    """The days of one lodged entry: what left (or came back) in them, and which of it was recorded since."""

    entry: ExciseLodgement
    removals: list[Removal]
    late: list[Removal]

    @property
    def belongs(self) -> dict:
        start, end = self.entry.period_start, self.entry.period_end
        return {"belongs_to": start.isoformat(), "belongs_to_label": period_label(start, end + timedelta(days=1))}


def _listed_not_dutiable(snapshots: list[dict]) -> dict[str, str]:
    """``{record: why}`` for removals entries were lodged without: not alcohol, or too weak to be dutiable."""
    return {
        r["record"]: product.get("reason", "not_alcohol")
        for snapshot in snapshots
        for product in snapshot.get("not_alcohol", [])
        for r in product["removals"]
        if r["record"]
    }


def lodged_periods(session: Session, org_id: UUID, licence_id: UUID | None, paid) -> list[LodgedPeriod]:
    """Oldest first. Late are removals recorded since; sales given a date in the period since; and those the entry was
    lodged without because they weren't dutiable, which are left out again if they still aren't."""
    lodged = sorted((e for e in paid.entries if e.licence_id == licence_id), key=lambda e: e.period_start)
    listed = _listed_not_dutiable([entry.snapshot or {} for entry in (paid.entries if paid.switched else lodged)])
    out = []
    for entry in lodged:
        cutoff = entry.created_at
        end = entry.period_end + timedelta(days=1)
        found = _ledger_removals(session, org_id, entry.period_start, end, licence_id, paid)
        redated = redated_since(session, org_id, entry, found, paid.old_rows)
        if licence_id is None and paid.switched:
            redated |= _registered_since(session, org_id, entry, found, paid)
        late = [
            r
            for r in found
            if r.kind not in ("returned", "cca_transfer")
            and (
                (r.recorded_at is not None and cutoff is not None and r.recorded_at > cutoff)
                or r.record in listed
                or r.record in redated
                or (licence_id and paid.place.licensed_since(r, cutoff))
            )
        ]
        out.append(LodgedPeriod(entry, found, late))
    return out


def _registered_since(
    session: Session, org_id: UUID, entry: ExciseLodgement, removals: list[Removal], paid
) -> set[str]:
    """What an entry lodged as one site was lodged without because its area wasn't flagged as licensed, though the
    register says it was. An old entry names a sale by its number, and nothing else for sure."""
    end = entry.period_end + timedelta(days=1)
    flagged = {r.record for r in removals_between(session, org_id, entry.period_start, end)}
    named = {row["record"] for row in entry_rows(entry.snapshot or {}) if row.get("record")}
    old = entry.id in paid.old_rows.entries
    return {
        r.record
        for r in removals
        if r.record not in flagged | named
        and (r.kind == "sale" or (r.kind == "contract_dispatch" and not old))
        and not paid.old_rows.on_entry(entry.id, r.invoice_id)
    }


def settle_late(session: Session, org_id: UUID, licence_id: UUID | None, paid) -> _Late:
    """What every period this licence has lodged leaves for a later entry. ``DutyPaid.late`` keeps it for one read.

    Owed are removals recorded since; sales given a date in the period since; those an entry was lodged without because
    their product was marked "Not alcohol" or too weak to be dutiable, once that no longer holds; those whose place was
    only put under the licence since, so it was on no entry (``on_no_entry``); and those lodged as duty paid that turn
    out not to be."""
    from app.features.compliant.modules.nz_alcohol import late_removals

    periods, sales = paid.lodged(licence_id), paid.sales
    if not periods:
        return _Late()
    entries_lodged = [period.entry for period in periods]
    snapshots = [entry.snapshot or {} for entry in entries_lodged]
    listed_only = {
        late_removals.alike(adj): period_label(entry.period_start, entry.period_end + timedelta(days=1))
        for entry in entries_lodged
        for adj in (entry.snapshot or {}).get("adjustments", [])
        if not late_removals.in_total(adj)
    }
    out, credits = [], []
    removal_of: dict[int, Removal] = {}
    covered: set[str] = set()
    # What came back is listed once, on the first entry lodged after it was recorded.
    everywhere = [entry.snapshot or {} for entry in paid.entries] if paid.switched else snapshots
    listed_back = {ret.get("record") for snapshot in everywhere for ret in snapshot.get("returns", [])}
    profiles = ProductProfiles(session, org_id)
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    listed = _listed_not_dutiable(everywhere)
    late_left_out: list[tuple[Removal, dict, dict]] = []
    to_check: list[tuple[dict, Removal]] = []

    def in_doubt(removal: Removal, moved: bool = False) -> ExciseLodgement | None:
        """An old entry that may have this sale already, unless one has it for sure."""
        if removal.kind != "sale":
            return None
        if (removal.invoice_id, removal.item.source_output_id) in sales.on_an_entry:
            # The rest of a sale can still be the row that has its number.
            return paid.old_rows.could_be(removal, moved) if paid.old_rows.still_asked(removal.invoice_id) else None
        return paid.old_rows.could_be(removal, moved)

    def check(removal: Removal, entry: ExciseLodgement) -> dict:
        label = period_label(entry.period_start, entry.period_end + timedelta(days=1))
        return {
            **_late_row(session, removal, profiles, rates),
            "belongs_to": entry.period_start.isoformat(),
            "belongs_to_label": label,
        }

    came_back: dict[str, Removal] = {}
    for lodged in periods:
        in_period, late, period = lodged.removals, list(lodged.late), lodged.belongs
        cutoff = lodged.entry.created_at
        back = [
            r
            for r in in_period
            if r.kind == "returned"
            and r.record not in listed_back
            and r.recorded_at is not None
            and cutoff is not None
            and r.recorded_at > cutoff
        ]
        came_back |= {r.record: r for r in back}
        if back:
            credits += [
                {**row, **period}
                for row in _period_lines(session, back, lodged.entry.period_start, profiles, rates)["returns"]
            ]
        for r in in_period:
            rest = paid.owed_after_all(r)
            if rest is not None:
                covered.add(r.record)
                late = [x for x in late if x is not r] + ([replace(r, quantity=rest)] if rest > 0 else [])
        removals = [r for r in late if r.record not in sales.left]
        removals += [replace(r, quantity=sales.left[r.record]) for r in in_period if sales.left.get(r.record)]
        # After settling, so a sale declared before its product was marked is still set against what was declared:
        # only its extra units are left out, and fewer can still be a credit if alcohol was declared.
        left_out = [(r, why) for r in removals if (why := _left_out(session, r, profiles))]
        late_left_out += [(r, why, period) for r, why in left_out if r.record not in listed]
        skipped = {id(r) for r, _why in left_out}
        removals = [r for r in removals if id(r) not in skipped]
        for removal in removals:
            if (entry := in_doubt(removal)) is not None:
                to_check.append((check(removal, entry), removal))
                continue
            row = {
                **period,
                **_late_row(session, removal, profiles, rates),
                # A sale declared already, and now larger: this is only the extra.
                **({"already_declared": sales.already[removal.record]} if removal.record in sales.already else {}),
            }
            out.append(row)
            removal_of[id(row)] = removal
    credits += [
        c for c in sales.credits[licence_id] if Decimal(c["lal"]) > 0 or not profiles.is_not_alcohol(c["output_id"])
    ]
    if paid.old_rows.entries:
        # Dated in another month since: its own entry would charge for what an old one may have.
        seen = {row["record"] for row, _ in to_check} | {r.record for r in removal_of.values()}
        since = min(e.period_start for e in entries_lodged)
        if licence_id is None and paid.switched:
            dated_since = _one_site_removals(session, org_id, since, date.max, paid, every=True)
        else:
            dated_since = entry_removals(session, org_id, since, date.max, licence_id, paid)
        for r in dated_since:
            if r.record in seen or (entry := in_doubt(r, moved=True)) is None:
                continue
            units = sales.left.get(r.record, r.quantity)
            if units and not _left_out(session, r, profiles):
                rest = replace(r, quantity=units)
                to_check.append((check(rest, entry), rest))
    # A sale's carried units were handed out with the rest of it.
    carried = [c for c in paid.accounted(licence_id) if id(c) not in sales.counted and c.get("record") not in covered]
    # An entry can name a carried removal's lot but not its product: the lot's own product, by id, then.
    lots = {as_uuid(c.get("item_id")) for c in carried if c.get("item_id") and not c.get("output_id")} if out else set()
    if lots:
        products = {
            str(lot): str(output)
            for lot, source in session.query(InventoryItem.id, InventoryItem.source_output_id).filter(
                InventoryItem.org_id == org_id, InventoryItem.id.in_(lots)
            )
            if (output := profiles.setup_output_id(source))
        }
        carried = [c if c.get("output_id") else {**c, "output_id": products.get(c.get("item_id"))} for c in carried]
    for adjustment in out:
        if adjustment["record"] in listed:
            low = listed[adjustment["record"]] == "low_strength"
            adjustment["was_low_strength" if low else "was_not_alcohol"] = True
        if late_removals.alike(adjustment) in listed_only:
            adjustment["listed_on"] = listed_only[late_removals.alike(adjustment)]
    out.sort(key=lambda a: (a["belongs_to"], a["date"], a["product"], a["reference"], a["record"] or ""))
    return _Late(
        owed=[(row, removal_of[id(row)]) for row in _still_owed(out, carried)],
        credits=credits,
        left_out=late_left_out,
        to_check=to_check,
        back=came_back,
    )


def also_lodged(session: Session, org_id: UUID, paid):
    """``f(sale an entry declared)``: whether its licence lodged that day too, before biz-e treated an entry lodged as
    one site as covering it. The licence's own entry then settles the sale, so it isn't settled twice."""
    if not paid.switched:
        return None
    ours = [e for e in paid.entries if e.licence_id is None]
    if not any(
        e.licence_id and o.period_start <= e.period_end and e.period_start <= o.period_end
        for e in paid.entries
        for o in ours
    ):
        return None

    def also(fact: dict) -> bool:
        lot = session.get(InventoryItem, as_uuid(fact.get("item_id"))) if fact.get("item_id") else None
        if lot is None or lot.org_id != org_id:
            return False
        day = date.fromisoformat(fact["date"])
        return _lodged_by(paid, paid.place(lot.site_id, lot.location_id, day), day)

    return also


ENTRY_CHANGED = "This entry has changed since you opened the page. Reload and check the entry again."


def lodge(
    session: Session,
    org_id: UUID,
    start: date,
    frequency: str,
    lodged_on: date,
    entry_reference: str | None,
    user_id,
    today: date | None = None,
    licence_id: UUID | None = None,
    period_end: date | None = None,
) -> ExciseLodgement:
    """Record an entry as lodged. ``start`` to ``period_end`` is what the person saw: how often the organisation
    lodges may have changed since, and months they didn't file must not be recorded with the ones they did."""
    if per_cca(session, org_id) and not licence_id:
        raise ValueError("With several sites, each CCA licence lodges its own entry: choose the licence")
    from app.features.compliant.modules.nz_alcohol import late_removals

    late_removals.lock(session, org_id)
    current = draft(session, org_id, start, frequency, today=today, licence_id=licence_id)
    if current["status"] != "lodged" and (str(licence_id) if licence_id else None) != (current["cca"] or {}).get("id"):
        # A form opened before several sites were switched off names a licence whose days are now the whole business's.
        raise ValueError("This entry is for one CCA licence: choose the licence" if current["cca"] else ENTRY_CHANGED)
    if current["status"] == "lodged":
        raise ValueError(f"{current['label']} is already recorded as lodged.")
    seen = (start.isoformat(), period_end.isoformat()) if period_end is not None else None
    if seen and seen != (current["period_start"], current["period_end"]):
        raise ValueError(ENTRY_CHANGED)
    if current["open"]:
        raise ValueError(f"{current['label']} hasn't finished yet.")
    if current["problems"] or not (current.get("entry") or {}).get("complete"):
        raise ValueError("Resolve excise capture problems before recording a complete or nil return")
    snapshot = {
        k: current[k]
        for k in ("lines", "entry", "total_lal", "total_duty", "problems", "returns", "adjustments", "cca_transfers")
    }
    if current["credited_waiting"]:
        snapshot["credited_waiting"] = current["credited_waiting"]
    if current["on_no_entry"]:
        snapshot["on_no_entry"] = current["on_no_entry"]
    if current["not_alcohol"]:
        snapshot["not_alcohol"] = current["not_alcohol"]
    if current["left_out"]:
        # Who left it out and whether it was put back since stay with the decision, not in the locked figures.
        apart = ("left_out_by", "put_back_at")
        snapshot["left_out"] = [{k: v for k, v in row.items() if k not in apart} for row in current["left_out"]]
    if current["to_check"]:
        snapshot["to_check"] = current["to_check"]
    if current["declared_elsewhere"]:
        snapshot["declared_elsewhere"] = current["declared_elsewhere"]
    if current["duty_paid"]:
        snapshot["duty_paid"] = current["duty_paid"]
    if current.get("cca"):
        snapshot["cca"] = current["cca"]
    record = ExciseLodgement(
        org_id=org_id,
        licence_id=UUID(current["cca"]["id"]) if current.get("cca") else None,
        period_start=date.fromisoformat(current["period_start"]),
        period_end=date.fromisoformat(current["period_end"]),
        lodged_on=lodged_on,
        entry_reference=(entry_reference or "").strip()[:100] or None,
        nil_return=_is_nil(current),
        snapshot=snapshot,
        lodged_by_user_id=user_id,
    )
    session.add(record)
    session.flush()
    _record_lodgement_evidence(session, record, current, user_id)
    return record


def _record_lodgement_evidence(session: Session, lodgement: ExciseLodgement, current: dict, user_id) -> None:
    """Lodging is itself the proof for Customs' "each period lodged" control."""
    from app.features.compliant.models.compliance_record import ComplianceRecord

    entry = current.get("entry") or {}
    totals = {k: entry.get(k) for k in ("total_duty", "total_levy", "total_gst", "total")}
    session.add(
        ComplianceRecord(
            org_id=lodgement.org_id,
            framework_slug="customs-alcohol",
            control_id="period-lodgement",
            record_type="lodgement",
            status="complete",
            title=f"Excise {'nil return' if lodgement.nil_return else 'entry'} lodged for {current['label']}",
            period_start=lodgement.period_start,
            period_end=lodgement.period_end,
            evidence_reference=lodgement.entry_reference or ("Nil return" if lodgement.nil_return else None),
            source_refs=[],
            details={
                "excise_lodgement_id": str(lodgement.id),
                "lodged_on": lodgement.lodged_on.isoformat(),
                "total_lal": current.get("total_lal"),
                **totals,
            },
            created_by_user_id=user_id,
        )
    )
    session.flush()


# Customs lets a licensee lodge less often once the yearly duty is low enough, after at least
# six months of monthly entries (customs.govt.nz, "Entry lodgement timing").
SIX_MONTHLY_LIMIT = Decimal("100000")
TWELVE_MONTHLY_LIMIT = Decimal("50000")
MONTHLY_FIRST_MONTHS = 6


def entries(
    session: Session, org_id: UUID, start: date, frequency: str, today: date | None = None, paid=None
) -> list[dict]:
    """Every entry in a period, lodged or not, oldest first (``entry_periods``)."""
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid

    paid = paid or DutyPaid(session, org_id)
    return [
        draft(session, org_id, first, frequency, today=today, licence_id=licence, paid=paid)
        for first, _end, licence, _entry in entry_periods(session, org_id, start, frequency, paid)
    ]


def _sum(values) -> str | None:
    values = list(values)
    if not values or any(v is None for v in values):
        return None
    return _s(sum((Decimal(str(v)) for v in values), Decimal("0")))


def _year_entry(start: date, end: date, frequency: str, year_ago: date) -> bool:
    """Keep the usual start-date rule for whole periods. A split or former-frequency entry can straddle it."""
    return start >= year_ago or (end > year_ago and (start, end) != period_for(start, frequency))


def _year_duty(result: dict, start: date, end: date, year_ago: date) -> Decimal:
    """Use the same recorded figures before and after lodging. For a split across the cutoff, allocate each
    rounded line by its dated LAL (or litres). Keep adjustments, old closing entries and incomplete evidence
    in full rather than risk understating duty."""
    entry = result.get("entry") or {}
    total = Decimal(str(entry.get("total_duty") or result.get("total_duty") or 0))
    if not start < year_ago < end:
        return total
    for line, charge in zip(result.get("lines", []), entry.get("lines", []), strict=False):
        removals = line.get("removals", [])
        if not charge.get("duty") or any(not r.get("date") or r.get("lal") is None for r in removals):
            continue
        measures = [Decimal(r["lal"]) for r in removals]
        if charge.get("basis") == excise_tariff.PER_LITRE:
            if any(not Decimal(r.get("abv_percent") or 0) for r in removals):
                continue
            measures = [m / Decimal(r["abv_percent"]) for m, r in zip(measures, removals, strict=True)]
        if sum(measures):
            inside = sum(m for m, r in zip(measures, removals, strict=True) if r["date"] >= year_ago.isoformat())
            duty = Decimal(charge["duty"])
            total -= duty - (duty * inside / sum(measures)).quantize(_Q2, ROUND_HALF_UP)
    return total


def _owed_since(session: Session, org_id: UUID, profile, cfg: dict, paid) -> date | None:
    """How far back an entry nobody lodged is still asked for once it is over a year old: to "Remind me from", when that
    is set. Without it, not to before the business was in biz-e or had a licence: records brought in from another system
    can date its profile years earlier, and it lodged those months elsewhere."""
    created_at = getattr(profile, "created_at", None)
    if cfg["tracking_from"] or created_at is None:
        return date.fromisoformat(cfg["reminders_from"]) if cfg["reminders_from"] else None
    joined = session.query(Organisation.created_at).filter(Organisation.id == org_id).scalar()
    starts = [moment.date() for moment in (created_at, joined) if moment is not None]
    if paid.register:
        starts.append(min(licence.valid_from or date.min for licence in paid.register))
    return max(starts)


def _finished_estimates(
    session: Session,
    org_id: UUID,
    frequency: str,
    today: date,
    year_ago: date,
    current: dict,
    paid,
    since: date | None = None,
):
    """Yield (period end, due date, duty) for finished entries still to be lodged.

    One too old for the year's duty is still owed: it comes with no duty, back to ``since``.

    A late adjustment not yet carried shows on every unlodged later draft, because whichever is
    lodged first carries it. Over the year it is one amount, so it is counted once: in the
    earliest unlodged entry after the period it belongs to, for its own licence.
    """
    from app.features.compliant.modules.nz_alcohol import late_removals

    counted: set[tuple] = set()

    def first_time(adjustment: dict, licence: str | None) -> bool:
        key = (licence, adjustment["belongs_to"], adjustment["record"])
        if key in counted:
            return False
        counted.add(key)
        return True

    # Not only earlier periods: a month missed before the last lodged entry is finished inside the current one.
    windows = [period_for(today, frequency)]
    reach = min(since or year_ago, year_ago)
    while windows[-1][0] > reach and windows[-1][0].year > 1:
        windows.append(previous_period(windows[-1][0], frequency))
    # Oldest first, so a repeated adjustment stays in the entry that would carry it first.
    waiting = [
        (start, end, licence)
        for window, _ in reversed(windows)
        for start, end, licence, entry in entry_periods(session, org_id, window, frequency, paid)
        if entry is None
        and end <= today
        # Days that none of the licences covers are nobody's to lodge. ``reminder`` still says to register one.
        and (licence is not None or paid.licences == [None] or not paid.register)
    ]
    pending = [p for p in waiting if _year_entry(p[0], p[1], frequency, year_ago)]
    # Owed until it is lodged, however long ago the licence ended.
    pending += [p for p in closing_periods(session, org_id, frequency, paid) if p not in pending and p[1] <= today]
    for period in waiting:
        if period not in pending and period[1] > (since or year_ago):
            yield period[1], entry_due(period[1]), Decimal("0")

    # Licence allocation depends on the register in force on each removal date.
    # Keep using the full draft for that path and when no batching is possible.
    if current["per_cca"] or paid.switched or len(pending) < 2 or current["status"] == "lodged":
        for start, end, licence_id in pending:
            d = draft(session, org_id, start, frequency, today=today, licence_id=licence_id, paid=paid)
            duty = _year_duty(d, start, end, year_ago)
            licence = (d.get("cca") or {}).get("id")
            repeated = [a for a in d.get("adjustments") or [] if not first_time(a, a.get("ledger", licence))]
            duty -= sum(map(late_removals.duty_of, repeated), Decimal("0"))
            yield end, date.fromisoformat(d["due"]), duty
        return

    # All single-site sources use half-open ranges and expose the same removal
    # day used by the source filter (including the NZ date of dispatch).
    buckets: dict[date, list[Removal]] = {start: [] for start, _, _ in pending}
    for removal in entry_removals(session, org_id, pending[0][0], pending[-1][1], None, paid):
        key = next((start for start, end, _ in pending if start <= removal.occurred_on < end), None)
        if key is not None:
            buckets[key].append(removal)

    profiles = ProductProfiles(session, org_id)
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    for start, end, _ in pending:
        # Rates, levy and rounding still apply independently to each entry.
        removals, _duty_paid = paid.split(paid.undeclared(None, buckets[start], start), profiles)
        result = _period_lines(session, removals, start, profiles, rates)
        # _late_adjustments excludes amounts carried in ANY lodged snapshot.
        # The current draft contains the same pending set, with a later cutoff.
        adjustments = [a for a in current["adjustments"] if a["belongs_to"] < start.isoformat() and first_time(a, None)]
        late_removals.add_to_totals(result, adjustments)
        yield end, entry_due(end), _year_duty(result, start, end, year_ago)


def position(session: Session, org_id: UUID, profile, today: date | None = None) -> dict:
    """Where the org stands with Customs right now, for the Customs pages' summary.

    The duty over the last twelve months (lodged entries plus estimates for finished periods
    not yet lodged) against Customs' thresholds for six- and twelve-monthly lodging; the
    period in progress; the stocktake; breakages to claim a remission for; and product setup.
    """
    from app.core.db.models.inventory_item import InventoryItem
    from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
    from app.features.inventory import stocktake

    today = today or date.today()
    cfg = settings_for(profile)
    frequency = cfg["frequency"]
    year_ago = _months_before(today, 12)
    lodged_duty = estimated_duty = Decimal("0")
    lodged_count = unlodged = overdue = 0
    paid = DutyPaid(session, org_id)
    for lg in paid.entries:
        end = lg.period_end + timedelta(days=1)
        if _year_entry(lg.period_start, end, frequency, year_ago):
            lodged_duty += _year_duty(lg.snapshot or {}, lg.period_start, end, year_ago)
            lodged_count += 1
    start = period_for(today, frequency)[0]
    # With several sites the period's figures are the sum of each CCA's entry. One lodged as one site shows for every
    # licence, and counts once.
    running = [p for p in entry_periods(session, org_id, start, frequency, paid) if p[0] <= today < p[1]]
    once = {entry.id if entry else (first, licence): (first, licence) for first, _end, licence, entry in running}
    currents = [
        draft(session, org_id, first, frequency, today=today, licence_id=licence, paid=paid)
        for first, licence in once.values()
    ]
    # No licence is in force any more: the draft says to register one.
    currents = currents or [draft(session, org_id, today, frequency, today=today, paid=paid)]
    current = currents[0]
    since = date.fromisoformat(cfg["reminders_from"]) if cfg["reminders_from"] else None
    owed_since = _owed_since(session, org_id, profile, cfg, paid)
    for p_end, due, duty in _finished_estimates(session, org_id, frequency, today, year_ago, current, paid, owed_since):
        estimated_duty += Decimal(str(duty or 0))
        if since is None or p_end > since:
            unlodged += 1
            overdue += today > due
    year_duty = lodged_duty + estimated_duty
    created = getattr(profile, "created_at", None)
    monthly_until = _months_after(created.date(), MONTHLY_FIRST_MONTHS) if created is not None else None

    plan = stocktake.schedule(session, org_id, (getattr(profile, "settings", None) or {}), today)
    variances = stocktake.open_variances(session, org_id, today)
    remission_rows = (
        session.query(StocktakeResolution, StocktakeLine, Stocktake, InventoryItem)
        .join(StocktakeLine, StocktakeLine.id == StocktakeResolution.line_id)
        .join(Stocktake, Stocktake.id == StocktakeLine.stocktake_id)
        .join(InventoryItem, InventoryItem.id == StocktakeLine.inventory_item_id)
        .filter(
            StocktakeResolution.org_id == org_id,
            StocktakeResolution.reason == "broken",
            StocktakeResolution.occurred_on >= year_ago,
        )
        .order_by(StocktakeResolution.occurred_on.desc())
        .all()
    )
    remission_measures = measure(session, org_id, [(row[3], row[0].quantity) for row in remission_rows], today)
    remissions = [
        {
            "product": _base_name(item.name),
            "quantity": _s(res.quantity),
            "unit": item.unit,
            "date": res.occurred_on.isoformat(),
            "lal": m["lal"],
            "duty": m["duty"],
            "stocktake_id": str(st.id),
        }
        for (res, _line, st, item), m in zip(remission_rows, remission_measures, strict=True)
    ]

    profiles = session.query(AlcoholProductProfile).filter(AlcoholProductProfile.org_id == org_id).all()
    active = [p for p in profiles if p.is_active]
    not_alcohol = not_alcohol_outputs(session, org_id, index_profiles(active))
    # A profile with no workflow output describes no stock (wb NAMEID-EXCISE): it needs its pick.
    incomplete = [
        p.inventory_name
        for p in active
        if p.output_id not in not_alcohol
        and (
            p.output_id is None
            or not (set_up_below_duty(p) or (p.pack_volume_ml and (p.excise_category or p.customs_product_code)))
        )
    ]
    complete = all((d.get("entry") or {}).get("complete") for d in currents)
    return {
        "today": today.isoformat(),
        "frequency": frequency,
        "this_period": {
            "period_start": current["period_start"],
            "label": current["label"],
            "total_lal": _sum(d.get("total_lal") for d in currents),
            "estimate": _sum((d.get("entry") or {}).get("total") for d in currents) if complete else None,
            "due": current["due"],
            "ccas": len(currents) if current["per_cca"] else 0,
        },
        "unlodged_periods": unlodged,
        "overdue_periods": overdue,
        "on_no_entry": not_on_an_entry(session, org_id, frequency, today, paid),
        "year": {
            "from": year_ago.isoformat(),
            "duty": _money(year_duty),
            "lodged_duty": _money(lodged_duty),
            "estimated_duty": _money(estimated_duty),
            "lodged_periods": lodged_count,
            "six_monthly_allowed": year_duty <= SIX_MONTHLY_LIMIT,
            "twelve_monthly_allowed": year_duty <= TWELVE_MONTHLY_LIMIT,
            "six_monthly_limit": _money(SIX_MONTHLY_LIMIT),
            "twelve_monthly_limit": _money(TWELVE_MONTHLY_LIMIT),
            "monthly_until": monthly_until.isoformat() if monthly_until else None,
        },
        "stocktake": {
            **plan,
            "open_differences": len(variances),
            # "cost" is the module's money figure for the difference: excise duty here.
            "open_duty": _money(sum((abs(Decimal(v["cost"])) for v in variances if v.get("cost")), Decimal("0"))),
        },
        "remissions": remissions,
        "setup": {"products": len(active), "incomplete": incomplete},
    }


def _money(value: Decimal) -> str:
    return f"{Decimal(value).quantize(_Q2, ROUND_HALF_UP):f}"


def _months_before(day: date, months: int) -> date:
    serial = day.year * 12 + day.month - 1 - months
    return date(serial // 12, serial % 12 + 1, 1)


def _months_after(day: date, months: int) -> date:
    serial = day.year * 12 + day.month - 1 + months
    return date(serial // 12, serial % 12 + 1, min(day.day, 28))


def reminder(session: Session, org_id: UUID, profile, today: date | None = None) -> dict | None:
    """The monthly system check: what the latest finished period still has to lodge, oldest first.

    On from the period the NZ Alcohol module was switched on (or from "Remind me from" when
    set), so a new org is reminded about the month it is in, not years of history. Only the
    latest finished period is ever raised, with any months missed before the last lodged entry in the period
    now running (it lodged them more often before) and any late sales of a CCA licence that has ended. One click
    opens the figures: Sales -> Excise for that month when lodging monthly, else the Customs page on that period.
    """
    cfg = settings_for(profile)
    today = today or date.today()
    if not cfg["reminders_from"]:
        return None
    from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid

    frequency = cfg["frequency"]
    since = date.fromisoformat(cfg["reminders_from"])
    running = period_for(today, frequency)[0]
    paid = DutyPaid(session, org_id)
    periods = [
        (start, end, licence)
        for window in (previous_period(running, frequency)[0], running)
        if window >= period_for(since, frequency)[0]
        for start, end, licence, entry in entry_periods(session, org_id, window, frequency, paid)
        if entry is None and since < end <= today
    ]
    # Older ones first: no later entry will carry what an ended licence still owes.
    closing = [
        p for p in closing_periods(session, org_id, frequency, paid) if p not in periods and since < p[1] <= today
    ]
    waiting = [
        draft(session, org_id, start, frequency, today=today, licence_id=licence, paid=paid)
        for start, _end, licence in sorted(closing) + periods
    ]
    nowhere = not_on_an_entry(session, org_id, frequency, today, paid)
    count = f"{len(nowhere)} sale{' is' if len(nowhere) == 1 else 's are'} on no excise entry"
    also = f" {count}: the Customs page says what to do." if nowhere else ""
    if not waiting:
        if not nowhere:
            return None
        return {
            "id": "excise-on-no-entry",
            "title": count,
            "description": "Duty may still be owed on "
            f"{'it' if len(nowhere) == 1 else 'them'}. The Customs page says what to do.",
            "due_date": today.isoformat(),
            "href": "/compliant/nz-alcohol/customs",
            "action_label": "See what to check",
            "overdue": False,
        }
    current = waiting[0]
    due = date.fromisoformat(current["due"])
    cca = current.get("cca")
    query = f"period={current['period_start']}" + (f"&cca={cca['id']}" if cca else "")
    customs_href = f"/compliant/nz-alcohol/customs?{query}"
    if current.get("entry") is None:
        return {
            "id": f"excise-lodgement-{current['period_start']}",
            "title": f"Excise for {current['label']}: register your CCA licences",
            "description": f"With several sites each CCA licence lodges its own entry. Register the licences first.{also}",
            "due_date": due.isoformat(),
            "href": "/compliant/nz-alcohol/premises",
            "action_label": "Register CCA licences",
            "overdue": today > due,
        }
    nil = _is_nil(current)
    entry = current.get("entry") or {}
    if nil:
        what = "nil return"
    elif entry.get("complete"):
        what = f"entry: est. ${Decimal(entry['total']):,.2f} ({current['total_lal']} LAL)"
    else:
        what = f"entry: {current['total_lal']} LAL"
    for_cca = f" ({cca['number']})" if cca else ""
    more = (
        f" {len(waiting) - 1} other {'CCA ' if cca else ''}{'entry is' if len(waiting) == 2 else 'entries are'} also due."
        if len(waiting) > 1
        else ""
    )
    more += also
    if doubtful := len(current["to_check"]):
        more = f" Check {doubtful} sale{'' if doubtful == 1 else 's'} an earlier entry may already have.{more}"
    unanswered = sum(w["went_out"] is None for w in current["credited_waiting"])
    unmatched = len(current["credited_waiting"]) - unanswered
    if unmatched:
        more = (
            f" {unmatched} credited sale{' ' if unmatched == 1 else 's '}went out with no batch matched, "
            f"so {'it isn' if unmatched == 1 else 'they aren'}'t in it: match {'it' if unmatched == 1 else 'them'} "
            f"first.{more}"
        )
    if unanswered:
        more = (
            f" {unanswered} credited sale{' isn' if unanswered == 1 else 's aren'}'t in it: "
            f"say whether the goods went out first.{more}"
        )
    missing = len(current["on_no_entry"])
    if missing:
        more = (
            f" {missing} removal{' is' if missing == 1 else 's are'} on no entry, because no CCA licence covered the "
            f"stock that day: see what to do before you lodge.{more}"
        )
    return {
        "id": f"excise-lodgement-{current['period_start']}" + (f"-{cca['id']}" if cca else ""),
        "title": f"Excise {'nil return' if nil else 'entry'}{for_cca} for {current['label']} due {due.strftime('%-d %b %Y')}",
        "description": (
            f"{'Overdue: ' if today > due else ''}Lodge the {current['label']} {what} with Customs, then record it "
            f"as lodged.{more}"
        ),
        "due_date": due.isoformat(),
        # Lodging and recording it as lodged both happen on Customs -> Excise entry.
        "href": customs_href,
        "action_label": "Prepare the entry",
        "overdue": today > due,
    }
