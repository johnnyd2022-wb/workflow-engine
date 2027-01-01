"""Correct the dates of a Customs licence or of an area it covers (WB CCA-LICENCE-FIX-DATES).

Only dates: never the number, and nothing is deleted. The person first sees what the change does to their excise
entries (``effect``), and saving is refused if that has changed since. A lodged entry never changes: dates that would
take a licence away from something on one are refused. What new dates bring under a licence goes on the entry for its
own period or, when that is lodged, on the licence's next one (``excise.Places.licensed_since``).

An area that began, or ends, the same day as its licence moves with it."""

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockTransfer
from app.core.db.models.stock_location import StockLocation
from app.core.db.models.user import User
from app.features.compliant.models import ComplianceProfile
from app.features.compliant.models.customs_date_change import CustomsDateChange
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.excise import ExciseRate
from app.features.compliant.modules.nz_alcohol import excise, premises
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from app.features.compliant.modules.nz_alcohol.excise import as_uuid

LISTED = 50
_LEAVES = ("sale", "moved_out", "contract_dispatch")


class DatesChangedError(ValueError):
    """Somebody else corrected these dates, or what saving would do is no longer what the person was shown."""

    def __init__(self, message: str, effect: dict | None = None):
        super().__init__(message)
        self.effect = effect


class LodgedCoverError(ValueError):
    """The new dates would take a licence away from something on a lodged entry."""


def preview(session: Session, org_id: UUID, kind: str, row_id: UUID, data: dict, today: date | None = None) -> dict:
    """What saving would do. It makes the change to work that out: the caller rolls it back."""
    return _change(session, org_id, kind, row_id, data, None, today)


def save(
    session: Session, org_id: UUID, kind: str, row_id: UUID, data: dict, user_id: UUID, today: date | None = None
) -> dict:
    """Make the change ``preview`` showed. ``data["effect"]`` is that preview's ``effect_id``."""
    effect = _change(session, org_id, kind, row_id, data, user_id, today)
    if data.get("effect") != effect["effect_id"]:
        raise DatesChangedError(
            "What this change does is different now, so nothing was saved. Check it again, then save.", effect
        )
    return effect


def _change(session, org_id, kind, row_id, data, user_id, today) -> dict:
    today = today or date.today()
    # Before reading anything: an entry being lodged finishes first, or waits for this.
    premises.lock_register(session, org_id)
    row = _row(session, org_id, kind, row_id)
    start, end = premises._dates(data)
    seen = data.get("seen") or {}
    now = {"valid_from": row.valid_from.isoformat(), "valid_until": _iso(row.valid_until)}
    if {key: seen.get(key) for key in now} != now:
        raise DatesChangedError(
            f"Somebody changed these dates while you had them open. They now run {_span(row.valid_from, row.valid_until)}"
            ". Nothing was saved. Close this and open it again."
        )
    if (start, end) == (row.valid_from, row.valid_until):
        raise ValueError("Those are the dates it has now")
    changes = _with_its_areas(session, org_id, row, start, end)
    affected = _affected_days(session, org_id, changes)
    paid = DutyPaid(session, org_id)
    frequency = _settings(session, org_id)
    removals = [
        r for since, until in affected for r in excise._removals(session, org_id, since, until, licensed_only=False)
    ]
    was = {r.record: paid.place.of(r) for r in removals if r.record}
    kept = _kept_under(session, org_id, affected, paid.place)
    entries = _entries(session, org_id, row, frequency, today, paid)
    names = _names(session, org_id, [changed for changed, _dates in changes])
    for name, (changed, (new_from, new_until)) in zip(names, changes, strict=True):
        name |= {"new_from": new_from.isoformat(), "new_until": _iso(new_until)}
        session.add(
            CustomsDateChange(
                org_id=org_id,
                licence_id=changed.id if isinstance(changed, CustomsLicence) else changed.licence_id,
                coverage_id=None if isinstance(changed, CustomsLicence) else changed.id,
                old_from=changed.valid_from,
                old_until=changed.valid_until,
                new_from=new_from,
                new_until=new_until,
                reason=premises._text(data, "reason", 500),
                changed_by=user_id,
            )
        )
        changed.valid_from, changed.valid_until = new_from, new_until
    session.flush()
    after = DutyPaid(session, org_id)
    moved = [(r, was[r.record], after.place.of(r)) for r in removals if r.record]
    moved = [(r, before, now) for r, before, now in moved if before != now]
    _refuse_lodged(moved, after)
    for reference, day, place, licence_id in kept:
        if after.place(*place, day) != licence_id:
            raise LodgedCoverError(
                f"{reference} on {_day(day)} is recorded as leaving or arriving under a licence, and these dates would "
                "leave it without that one. Its record can’t change, so keep that day covered."
            )
    effect = {
        "changes": names,
        **_what_moves(session, org_id, moved, after),
        "entries": _entry_changes(entries, _entries(session, org_id, row, frequency, today, after)),
    }
    effect["effect_id"] = hashlib.sha256(json.dumps(effect, sort_keys=True).encode()).hexdigest()[:32]
    return effect


def _kept_under(session, org_id, affected, place) -> list[tuple]:
    """``(reference, day, (site, area), licence)`` for each dispatch between sites and each tasting on these days. Its
    record names the licence for good, so what it says is never worked out again from the register's dates."""
    from app.features.tastings.models.tasting import TastingStockLot

    if not affected:
        return []
    found = []
    dispatches = session.query(SiteStockTransfer).filter(
        SiteStockTransfer.org_id == org_id,
        or_(*(and_(SiteStockTransfer.occurred_on >= a, SiteStockTransfer.occurred_on < b) for a, b in affected)),
    )
    for sent in dispatches.order_by(SiteStockTransfer.occurred_on, SiteStockTransfer.id):
        for end in ("source", "destination"):
            licence = (sent.decision_snapshot or {}).get(f"{end}_licence") or {}
            where = getattr(sent, f"{end}_site_id"), getattr(sent, f"{end}_location_id")
            name = f"Dispatch {sent.consignment_reference}"
            found.append((name, sent.occurred_on, where, as_uuid(licence.get("id"))))
    tastings = session.query(TastingStockLot).filter(
        TastingStockLot.org_id == org_id,
        or_(*(and_(TastingStockLot.removed_on >= a, TastingStockLot.removed_on < b) for a, b in affected)),
    )
    for lot in tastings.order_by(TastingStockLot.removed_on, TastingStockLot.id):
        fact = lot.snapshot or {}
        where = as_uuid(fact.get("source_site_id")), as_uuid(fact.get("source_location_id"))
        name = f"The tasting of {fact.get('product') or 'your stock'}"
        found.append((name, lot.removed_on, where, as_uuid((fact.get("source_cca") or {}).get("id"))))
    return [row for row in found if row[3] is not None and place(*row[2], row[1]) == row[3]]


def _row(session, org_id, kind, row_id):
    model = CustomsLicence if kind == "licence" else CustomsCoverage
    row = session.query(model).filter(model.org_id == org_id, model.id == row_id).populate_existing().one_or_none()
    if row is None:
        raise LookupError
    return row


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def _day(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


def _span(start: date, end: date | None) -> str:
    return f"from {_day(start)} " + (f"to {_day(end)}" if end else "with no end date")


def _within(start: date, end: date | None, outer_start: date, outer_end: date | None) -> bool:
    return start >= outer_start and (outer_end is None or (end is not None and end <= outer_end))


def _with_its_areas(session, org_id, row, start, end) -> list[tuple]:
    """``[(row, new dates)]``: the row and, for a licence, the areas that shared a changed end with it."""
    if isinstance(row, CustomsCoverage):
        licence = _row(session, org_id, "licence", row.licence_id)
        if not _within(start, end, licence.valid_from, licence.valid_until):
            raise ValueError(
                f"{licence.number} runs {_span(licence.valid_from, licence.valid_until)}, and an area can only be "
                "covered inside those dates. Correct the licence’s dates first."
            )
        _refuse_overlap(session, org_id, row, start, end)
        return [(row, (start, end))]
    changes = [(row, (start, end))]
    areas = session.query(CustomsCoverage).filter(
        CustomsCoverage.org_id == org_id, CustomsCoverage.licence_id == row.id
    )
    for area in areas.order_by(CustomsCoverage.valid_from, CustomsCoverage.id).populate_existing():
        dates = (
            start if area.valid_from == row.valid_from else area.valid_from,
            end if area.valid_until == row.valid_until else area.valid_until,
        )
        if (dates[1] is not None and dates[1] < dates[0]) or not _within(*dates, start, end):
            (name,) = _names(session, org_id, [area])
            raise ValueError(
                f"{name['name']} is covered {_span(area.valid_from, area.valid_until)}, which the new dates would cut "
                "short. Correct that area’s dates first."
            )
        if dates != (area.valid_from, area.valid_until):
            _refuse_overlap(session, org_id, area, *dates)
            changes.append((area, dates))
    return changes


def _refuse_overlap(session, org_id, area, start, end) -> None:
    other = (
        session.query(CustomsCoverage)
        .filter(
            CustomsCoverage.org_id == org_id,
            CustomsCoverage.site_id == area.site_id,
            CustomsCoverage.location_id.is_not_distinct_from(area.location_id),
            CustomsCoverage.id != area.id,
            CustomsCoverage.valid_from <= (end or date.max),
            or_(CustomsCoverage.valid_until.is_(None), CustomsCoverage.valid_until >= start),
        )
        .first()
    )
    if other is not None:
        licence = _row(session, org_id, "licence", other.licence_id)
        raise ValueError(
            f"{licence.number} already covers that area {_span(other.valid_from, other.valid_until)}. An area can only "
            "be under one licence at a time."
        )


def _affected_days(session, org_id, changes) -> list[tuple[date, date]]:
    """``[start, end)`` ranges in which some place gains or loses cover: the days in one set of dates only."""
    ends = lambda until: until + timedelta(days=1) if until and until < date.max else date.max  # noqa: E731
    found = []
    for changed, (start, until) in changes:
        before, after = (changed.valid_from, ends(changed.valid_until)), (start, ends(until))
        for a, b in ((before[0], after[0]), (before[1], after[1])):
            if a != b:
                found.append((min(a, b), max(a, b)))
    merged: list[tuple[date, date]] = []
    for a, b in sorted(found):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def _settings(session, org_id) -> dict:
    return excise.settings_for(
        session.query(ComplianceProfile).filter(ComplianceProfile.org_id == org_id).one_or_none()
    )


def _names(session, org_id, rows) -> list[dict]:
    """Each row by name, with its dates now."""
    sites = dict(session.query(Site.id, Site.name).filter(Site.org_id == org_id))
    places = dict(session.query(StockLocation.id, StockLocation.name).filter(StockLocation.org_id == org_id))
    out = []
    for row in rows:
        licence = isinstance(row, CustomsLicence)
        area = None if licence else places.get(row.location_id, "Main area")
        out.append(
            {
                "kind": "licence" if licence else "area",
                "name": row.number if licence else f"{sites.get(row.site_id, 'Archived site')} · {area}",
                "old_from": row.valid_from.isoformat(),
                "old_until": _iso(row.valid_until),
            }
        )
    return out


def _entries(session, org_id, row, cfg, today, paid) -> dict[str, dict]:
    """This licence's finished and running entries still to lodge, with what each comes to now. Every one of them shows
    what is late, until one is lodged; here only the oldest counts it."""
    licence_id = row.id if isinstance(row, CustomsLicence) else row.licence_id
    since = date.fromisoformat(cfg["reminders_from"]) if cfg["reminders_from"] else date.min
    if excise.per_cca(session, org_id):
        rows, _choices, _licence = excise.period_picker(session, org_id, cfg, licence_id, today)
        periods = [(start, end, licence_id) for start, end, lodged in rows if lodged is None]
    elif paid.switched:
        periods = _one_site_periods(session, org_id, licence_id, cfg["frequency"], today, since, paid)
    else:
        return {}
    numbers = {licence.id: licence.number for licence in paid.register}
    found, counted = {}, set()
    for start, end, licence in sorted(periods, key=lambda period: (period[0], str(period[2] or ""))):
        if end <= since:
            continue
        entry = excise.draft(session, org_id, start, cfg["frequency"], today=today, licence_id=licence, paid=paid)
        label = excise.period_label(start, end)
        if paid.licences == [None]:
            label += f" for {numbers[licence]}" if licence else " for the whole business"
        found[(start.isoformat(), str(licence or ""))] = {
            "label": label,
            "period_end": end.isoformat(),
            "open": entry["open"],
            "total": _total(entry.get("entry"), with_late=licence not in counted),
            "needs_attention": bool(entry["problems"]),
        }
        counted.add(licence)
    return found


def _one_site_periods(session, org_id, licence_id, frequency, today, since, paid) -> list[tuple]:
    """Back at one site: the whole business's entries still to lodge, and any this licence was left with."""
    found, start, reached = set(), excise.period_for(today, frequency)[0], 0
    while reached < 12 or (start.year > 1 and since > date.min and start >= excise.period_for(since, frequency)[0]):
        for a, b, licence, lodged in excise.entry_periods(session, org_id, start, frequency, paid):
            if lodged is None and licence in (None, licence_id):
                found.add((a, b, licence))
        start, reached = excise.previous_period(start, frequency)[0], reached + 1
    return sorted(found, key=lambda period: (period[0], str(period[2] or "")))


def _total(entry: dict | None, with_late: bool) -> str | None:
    if not entry or not entry["complete"]:
        return None
    lines = [line for line in entry["lines"] if with_late or not line.get("late")]
    return f"{sum((Decimal(line['total']) for line in lines), Decimal('0')):.2f}"


def _entry_changes(before: dict, after: dict) -> list[dict]:
    """The entries this adds, takes away or changes the total of, oldest first."""
    out = []
    for start in sorted(before.keys() | after.keys()):
        old, new = before.get(start), after.get(start)
        if old == new:
            continue
        entry = new or old
        out.append(
            {
                "period_start": start[0],
                "label": entry["label"],
                "open": entry["open"],
                "before": old["total"] if old else None,
                "after": new["total"] if new else None,
                "added": old is None,
                "removed": new is None,
                "needs_attention": bool(new and new["needs_attention"]),
            }
        )
    return out


def _refuse_lodged(moved, paid) -> None:
    """A lodged entry named these under a licence: new dates can't say no licence, or another, covered them. An edited
    invoice's stock is taken again in a new record, so a sale is also looked up by its invoice and product."""
    named = {
        row.get("record")
        for entry in paid.entries
        for row in excise.entry_rows(entry.snapshot or {})
        if row.get("record")
    }
    for removal, before, _now in moved:
        sale = (before, removal.invoice_id, removal.item.source_output_id)
        declared = paid.sales.declared_under.get(sale) if removal.kind == "sale" and removal.invoice_id else None
        for entry in paid.entries:
            if entry.licence_id is None or entry.licence_id != before:
                continue
            inside = entry.period_start <= removal.occurred_on <= entry.period_end
            had_it = (removal.recorded_at is None or removal.recorded_at <= entry.created_at) and (
                # Not one a mistaken correction brought under the licence since: no entry has that yet.
                before in paid.place.covering_at(removal, entry.created_at)
            )
            declared_here = declared and entry.period_start <= date.fromisoformat(declared) <= entry.period_end
            if removal.record in named or declared_here or (inside and had_it):
                label = excise.period_label(entry.period_start, entry.period_end + timedelta(days=1))
                raise LodgedCoverError(
                    f"{removal.reference} on {_day(removal.occurred_on)} is on a lodged entry ({label}), and these dates "
                    "would leave it without a licence. A lodged entry can’t change, so keep that day covered."
                )


def _what_moves(session, org_id, moved, paid) -> dict:
    """What leaves duty owing: what comes under the licence, with the entry that takes it, and what no longer does."""
    profiles = excise.ProductProfiles(session, org_id)
    rates = session.query(ExciseRate).filter(ExciseRate.org_id == org_id).all()
    sites = dict(session.query(Site.id, Site.name).filter(Site.org_id == org_id))
    dutiable = [step for step in moved if step[0].kind in _LEAVES and not excise._left_out(session, step[0], profiles)]
    if not excise.per_cca(session, org_id):
        dutiable = _by_the_register(session, org_id, dutiable, paid)
    out = {}
    for key, gains in (("covered", True), ("uncovered", False)):
        rows, duty, unknown, count = [], Decimal("0"), 0, 0
        for removal, _before, now in sorted(dutiable, key=lambda step: (step[0].occurred_on, step[0].record)):
            left = paid.sales.left.get(removal.record, removal.quantity)
            if (now is not None) != gains or left <= 0:
                continue
            row = excise._late_row(session, excise.less(removal, left), profiles, rates)
            count += 1
            if row.get("duty") is None:
                unknown += 1
            else:
                duty += Decimal(row["duty"])
            rows.append(
                {
                    "reference": row["reference"],
                    "kind": row["kind"],
                    "date": row["date"],
                    "product": row["product"],
                    "quantity": row["quantity"],
                    "unit": removal.item.unit,
                    "site": sites.get(removal.item.site_id),
                    "duty": row.get("duty"),
                    "late": gains and not _is_open(paid, now, removal.occurred_on),
                }
            )
        out[key] = {"count": count, "duty": f"{duty:.2f}", "unknown": unknown, "rows": rows[:LISTED]}
    return out


def _by_the_register(session, org_id, steps, paid) -> list[tuple]:
    """Those of these a licence's dates still matter for, at one site: on days lodged by licence before, or from an area
    that only the register says is licensed."""
    if not paid.switched or not steps:
        return []
    days = [removal.occurred_on for removal, _before, _now in steps]
    flagged = {r.record for r in excise._removals(session, org_id, min(days), max(days) + timedelta(days=1))}
    return [step for step in steps if paid.by_licence(step[0].occurred_on) or step[0].record not in flagged]


def _is_open(paid, licence_id, day: date) -> bool:
    if paid.licences == [None] and not paid.by_licence(day):
        licence_id = None  # that day is on the whole business's entry
    return paid.is_open(licence_id, day)


def history(session: Session, org_id: UUID) -> list[dict]:
    """Every correction, newest first."""
    name = func.nullif(func.trim(func.concat_ws(" ", User.first_name, User.last_name)), "")
    rows = (
        session.query(CustomsDateChange, func.coalesce(name, User.email))
        .outerjoin(User, User.id == CustomsDateChange.changed_by)
        .filter(CustomsDateChange.org_id == org_id)
        .order_by(CustomsDateChange.changed_at.desc(), CustomsDateChange.id)
    )
    return [
        {
            "licence_id": str(row.licence_id),
            "coverage_id": str(row.coverage_id) if row.coverage_id else None,
            "old_from": row.old_from.isoformat(),
            "old_until": _iso(row.old_until),
            "new_from": row.new_from.isoformat(),
            "new_until": _iso(row.new_until),
            "reason": row.reason,
            "changed_by": who,
            "changed_at": row.changed_at.isoformat(),
        }
        for row, who in rows
    ]
