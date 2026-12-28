"""What a late removal adds to the entry that carries it, and leaving one out (WB EXCISE-LATE-NOT-IN-TOTAL).

A removal recorded after its period was lodged is owed on the next entry lodged: its own line, with the duty, levy and
GST at the rates on the day it left, added to the totals. It has then been declared, and no later entry asks for it.

A person can leave one out with a reason, because its duty was paid another way (say, by amending the old entry). Its
units then count as declared, as if an entry had carried them, so an edit to the sale owes only the difference. Putting
it back makes it owed on the next entry again. Lodged entries never change.

Entries lodged before this listed late sales and left their duty out of the totals. Those were never declared, so they
are still owed: ``listed_only``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.utils.time import utc_now
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.product_profiles import as_uuid

_ZERO = Decimal("0")
_TOTALS = {"total_duty": "duty", "total_levy": "levy", "total_gst": "gst_on_levy", "total": "total"}


class NotOnEntryError(ValueError):
    """What the person saw has changed since: they must look again before deciding."""


def lock(session: Session, org_id: UUID) -> None:
    """One change to an organisation's entries at a time, so nothing is both carried and left out, or carried twice."""
    session.query(Organisation.id).filter(Organisation.id == org_id).with_for_update(key_share=True).one()


def in_total(adjustment: dict) -> bool:
    """Whether the entry holding this late removal has its duty in the totals."""
    return bool(adjustment.get("entry") or adjustment.get("frozen_basis"))


def alike(adjustment: dict) -> tuple:
    """What two different removals can share: a product or lot line on the same invoice or docket, day and amount."""
    return adjustment["belongs_to"], adjustment["reference"], adjustment["date"], adjustment["quantity"]


# --- the totals ---------------------------------------------------------------------------------


def add_to_totals(current: dict, adjustments: list[dict]) -> None:
    """Give each late removal its own line in the entry, and add it to the totals."""
    from app.features.tastings.services.excise_adapter import add_frozen_adjustments

    entry = current["entry"]
    for adjustment in adjustments:
        if not in_total(adjustment):
            continue
        if adjustment.get("frozen_basis"):  # a tasting brings the duty recorded when it left
            add_frozen_adjustments(current, [adjustment])
        else:
            row = {**adjustment["entry"], "line": len(entry["lines"]) + 1}
            entry["lines"].append(row)
            for key, source in _TOTALS.items():
                entry[key] = f"{Decimal(entry[key]) + Decimal(row[source]):f}"
            current["total_duty"] = f"{Decimal(current['total_duty']) + Decimal(row['duty']):f}"
            current["total_lal"] = f"{Decimal(current['total_lal']) + Decimal(adjustment['lal']):f}"
        entry["lines"][-1]["late"] = {
            key: adjustment[key] for key in ("reference", "date", "belongs_to", "belongs_to_label", "kind")
        }


def duty_of(adjustment: dict) -> Decimal:
    """What one late removal adds to an entry's total duty."""
    from app.features.tastings.services.excise_adapter import frozen_adjustment_duty

    if adjustment.get("entry"):
        return Decimal(adjustment["entry"]["duty"])
    return frozen_adjustment_duty(adjustment)


def less_already_declared(removals: list, facts: list[dict]) -> list:
    """A period's removals less what other entries have carried for it, or a person left out (``facts``).

    Only when a period is recorded as lodged again after its first record was taken away: its late sales may be on a
    later entry already."""
    left = list(removals)
    for fact in facts:
        units = Decimal(str(fact["quantity"]))
        same = [i for i, r in enumerate(left) if fact.get("record") and r.record == fact["record"]] or [
            i
            for i, r in enumerate(left)
            if (r.kind, r.reference, r.occurred_on.isoformat()) == (fact.get("kind"), fact["reference"], fact["date"])
            and str(r.item.id) == str(fact.get("item_id"))
        ]
        for i in same:
            taken = min(units, left[i].quantity)
            left[i] = replace(left[i], quantity=left[i].quantity - taken)
            units -= taken
    return [r for r in left if r.quantity > 0]


# --- leaving one out ------------------------------------------------------------------------------


def _rows(session: Session, org_id: UUID, licence_id: UUID | None):
    return session.query(ExciseLeftOutRemoval).filter(
        ExciseLeftOutRemoval.org_id == org_id, ExciseLeftOutRemoval.licence_id.is_not_distinct_from(licence_id)
    )


def left_out_facts(session: Session, org_id: UUID, licence_id: UUID | None) -> list[dict]:
    """The late removals left out of this licence's entries now, as the entry listed them."""
    return [
        row.removal for row in _rows(session, org_id, licence_id).filter(ExciseLeftOutRemoval.put_back_at.is_(None))
    ]


def confirmed_owed(session: Session, org_id: UUID) -> set[tuple]:
    """``(invoice, product)`` of each sale somebody said is owed: put back, or answered when an old entry might have had
    it. They aren't asked about again, on any licence's entry."""
    answered = session.query(ExciseLeftOutRemoval.removal).filter(
        ExciseLeftOutRemoval.org_id == org_id, ExciseLeftOutRemoval.put_back_at.isnot(None)
    )
    rows = [removal for (removal,) in answered]
    lots = {as_uuid(row.get("item_id")) for row in rows} - {None}
    if not lots:
        return set()
    products = {
        str(lot): product
        for lot, product in session.query(InventoryItem.id, InventoryItem.source_output_id).filter(
            InventoryItem.org_id == org_id, InventoryItem.id.in_(lots)
        )
    }
    return {(row["invoice_id"], products.get(row.get("item_id"))) for row in rows if row.get("invoice_id")}


def _snapshots(session: Session, org_id: UUID, licence_id: UUID | None) -> list[dict]:
    return [
        snapshot or {}
        for (snapshot,) in session.query(ExciseLodgement.snapshot).filter(
            ExciseLodgement.org_id == org_id, ExciseLodgement.licence_id.is_not_distinct_from(licence_id)
        )
    ]


def declared_facts(session: Session, org_id: UUID, licence_id: UUID | None) -> list[dict]:
    """Every late removal an entry of this licence has carried in its totals, or a person has left out."""
    carried = [a for s in _snapshots(session, org_id, licence_id) for a in s.get("adjustments", []) if in_total(a)]
    return carried + left_out_facts(session, org_id, licence_id)


def belonging_to(start: date, facts: list[dict]) -> list[dict]:
    return [fact for fact in facts if fact["belongs_to"] == start.isoformat()]


def _shown(row: ExciseLeftOutRemoval, name: str | None) -> dict:
    return {
        **row.removal,
        "id": str(row.id),
        "reason": row.reason,
        "left_out_by": name,
        "left_out_at": row.left_out_at.isoformat(),
        "put_back_at": row.put_back_at.isoformat() if row.put_back_at else None,
    }


def _named(query) -> list[dict]:
    from app.core.db.models.user import User

    name = func.nullif(func.trim(func.concat_ws(" ", User.first_name, User.last_name)), "")
    rows = (
        query.add_columns(func.coalesce(name, User.email))
        .outerjoin(User, User.id == ExciseLeftOutRemoval.left_out_by)
        .order_by(ExciseLeftOutRemoval.belongs_to, ExciseLeftOutRemoval.left_out_at, ExciseLeftOutRemoval.id)
    )
    return [_shown(row, who) for row, who in rows]


def left_out_of_draft(session: Session, org_id: UUID, before: date, licence_id: UUID | None) -> list[dict]:
    """What is left out of the draft starting ``before``: each stays listed until an entry is lodged naming it."""
    # Any entry: after a switch between one site and several, another licence's may be the one that named it.
    lodged = session.query(ExciseLodgement.snapshot).filter(ExciseLodgement.org_id == org_id)
    named = {UUID(r["id"]) for (snapshot,) in lodged for r in (snapshot or {}).get("left_out", [])}
    query = _rows(session, org_id, licence_id).filter(
        ExciseLeftOutRemoval.put_back_at.is_(None),
        ExciseLeftOutRemoval.belongs_to < before,
        ExciseLeftOutRemoval.id.notin_(named),
    )
    return _named(query)


def left_out_of_lodged(session: Session, org_id: UUID, snapshot: dict) -> list[dict]:
    """What a lodged entry was lodged without, and whether each has been put back since."""
    ids = [UUID(row["id"]) for row in snapshot.get("left_out", [])]
    if not ids:
        return []
    query = session.query(ExciseLeftOutRemoval).filter(
        ExciseLeftOutRemoval.org_id == org_id, ExciseLeftOutRemoval.id.in_(ids)
    )
    return _named(query)


def leave_out(
    session: Session,
    org_id: UUID,
    start: date,
    frequency: str,
    *,
    record: str,
    belongs_to: date,
    quantity: Decimal,
    reason: str,
    user_id,
    licence_id: UUID | None = None,
    today: date | None = None,
    owed: bool = False,
) -> ExciseLeftOutRemoval:
    """Leave one late removal out of the draft starting ``start``. Doesn't commit.

    For a sale the draft asks to be checked (``to_check``) this is the answer: an old entry has it already, or with
    ``owed`` it doesn't, and the sale is charged for like any other. Both are kept, the second as left out and put back.

    ``quantity`` is what the person saw: if the sale has changed since, they are asked to look again."""
    from app.features.compliant.modules.nz_alcohol import excise

    lock(session, org_id)
    current = excise.draft(session, org_id, start, frequency, today=today, licence_id=licence_id)
    if current["status"] == "lodged":
        raise NotOnEntryError(f"{current['label']} is already recorded as lodged, so it can't change.")
    found = next(
        (
            a
            for a in current["to_check"] + ([] if owed else current["adjustments"])
            if a["record"] == record and a["belongs_to"] == belongs_to.isoformat()
        ),
        None,
    )
    if found is None or Decimal(found["quantity"]) != quantity:
        raise NotOnEntryError("This sale has changed since you opened the page. Reload and check it again.")
    if found["lal"] is None:
        raise NotOnEntryError("Finish setting this product up first, so its alcohol can be worked out.")
    row = ExciseLeftOutRemoval(
        org_id=org_id,
        licence_id=UUID(current["cca"]["id"]) if current.get("cca") else None,
        belongs_to=belongs_to,
        removal=found,
        reason=reason,
        left_out_by=user_id,
        **({"put_back_by": user_id, "put_back_at": utc_now()} if owed else {}),
    )
    session.add(row)
    session.flush()
    return row


def put_back(session: Session, org_id: UUID, row_id: UUID, user_id) -> ExciseLeftOutRemoval | None:
    """Make a left-out removal owed again on the next entry; None when there is no such row. Doesn't commit."""
    lock(session, org_id)
    row = (
        session.query(ExciseLeftOutRemoval)
        .filter(ExciseLeftOutRemoval.org_id == org_id, ExciseLeftOutRemoval.id == row_id)
        .populate_existing()
        .one_or_none()
    )
    if row is not None and row.put_back_at is None:
        row.put_back_by, row.put_back_at = user_id, utc_now()
        session.flush()
    return row
