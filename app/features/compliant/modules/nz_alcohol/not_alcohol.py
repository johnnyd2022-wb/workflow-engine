"""Marking a product "Not alcohol", so excise leaves its sales out (WB EXCISE-NOT-ALCOHOL).

A person's deliberate choice about one product, by its workflow output's id: never guessed, least of all from a
name. It is refused while anything on record says the product has alcohol in it, and asks again if the product was
ever declared on a lodged entry. Lodged entries never change.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem
from app.core.domain.library_stock import library_output_id
from app.core.utils.time import utc_now
from app.features.compliant import product_setup_history
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.not_alcohol_product import NotAlcoholProduct
from app.features.compliant.modules.nz_alcohol.excise import ABV_PROMPT_LABEL, period_label
from app.features.compliant.product_profiles import as_uuid, says_alcohol

_MARKED = {"not_alcohol": {"before": False, "after": True}}
_UNMARKED = {"not_alcohol": {"before": True, "after": False}}


class MarkRefusedError(ValueError):
    """The product can't be marked while this is on record."""


class DeclaredBeforeError(ValueError):
    """It was declared on a lodged entry: the person must say yes again, knowing that."""


def _positive(value) -> bool:
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 0
    except (InvalidOperation, ValueError):
        return False


def _batch_has_strength(session: Session, org_id: UUID, outputs: set[UUID]) -> bool:
    rows = (
        session.query(
            InventoryItem.extra_data["abv_percent"].astext, ExecutionStep.execution_data[ABV_PROMPT_LABEL].astext
        )
        .outerjoin(
            ExecutionStep,
            (ExecutionStep.org_id == InventoryItem.org_id)
            & (ExecutionStep.id == InventoryItem.source_execution_step_id),
        )
        .filter(InventoryItem.org_id == org_id, InventoryItem.source_output_id.in_(outputs))
        .distinct()
    )
    return any(_positive(lot) or _positive(step) for lot, step in rows)


def declared_on(session: Session, org_id: UUID, output_id: UUID) -> list[str]:
    """The lodged entries that declared this product, oldest first, by what a person calls them."""
    outputs = {output_id, library_output_id(output_id)}
    lots = {
        str(item_id)
        for (item_id,) in session.query(InventoryItem.id).filter(
            InventoryItem.org_id == org_id, InventoryItem.source_output_id.in_(outputs)
        )
    }
    found = []
    query = session.query(ExciseLodgement).filter(ExciseLodgement.org_id == org_id)
    for lodgement in query.order_by(ExciseLodgement.period_start):
        snapshot = lodgement.snapshot or {}
        for fact in [*snapshot.get("lines", []), *snapshot.get("adjustments", [])]:
            named = as_uuid(fact.get("output_id"))
            if named in outputs or (
                named is None and any(r.get("item_id") in lots for r in fact.get("removals", [fact]))
            ):
                found.append(period_label(lodgement.period_start, lodgement.period_end + timedelta(days=1)))
                break
    return list(dict.fromkeys(found))


def mark(session: Session, org_id: UUID, output_id: UUID, user_id, *, confirmed: bool = False) -> None:
    """Record that this product isn't alcohol. Doesn't commit; marking twice keeps the first mark."""
    profile = (
        session.query(AlcoholProductProfile)
        .filter(AlcoholProductProfile.org_id == org_id, AlcoholProductProfile.output_id == output_id)
        .with_for_update()
        .one_or_none()
    )
    if profile is not None and says_alcohol(profile):
        raise MarkRefusedError(
            "This product has a product type, strength or tariff item in Customs settings. "
            "Clear those and save first if it really isn't alcohol."
        )
    if _batch_has_strength(session, org_id, {output_id, library_output_id(output_id)}):
        raise MarkRefusedError("A batch of this product has an alcohol strength recorded, so it can't be marked.")
    declared = declared_on(session, org_id, output_id)
    if declared and not confirmed:
        names = declared[-1] if len(declared) == 1 else f"{declared[-1]} and {len(declared) - 1} earlier"
        raise DeclaredBeforeError(
            f"This product was declared on a lodged entry ({names}). That entry won't change. "
            "If it was declared by mistake, ask Customs whether it needs correcting."
        )
    marked = session.execute(
        insert(NotAlcoholProduct)
        .values(org_id=org_id, output_id=output_id, marked_by=user_id, marked_at=utc_now())
        .on_conflict_do_nothing(constraint="uq_not_alcohol_product_output")
    )
    if marked.rowcount:
        product_setup_history.record(session, org_id, output_id, _MARKED, user_id)


def unmark(session: Session, org_id: UUID, output_id: UUID) -> bool:
    """Take the mark off; True when there was one. Doesn't commit."""
    removed = bool(
        session.query(NotAlcoholProduct)
        .filter(NotAlcoholProduct.org_id == org_id, NotAlcoholProduct.output_id == output_id)
        .delete(synchronize_session=False)
    )
    if removed:
        product_setup_history.record(session, org_id, output_id, _UNMARKED)
    return removed


def marks(session: Session, org_id: UUID) -> dict[UUID, dict]:
    """``{output id: {"marked_by": name or None, "marked_at": time}}`` for the settings page."""
    from app.core.db.models.user import User

    name = func.nullif(func.trim(func.concat_ws(" ", User.first_name, User.last_name)), "")
    rows = (
        session.query(NotAlcoholProduct.output_id, NotAlcoholProduct.marked_at, func.coalesce(name, User.email))
        .outerjoin(User, User.id == NotAlcoholProduct.marked_by)
        .filter(NotAlcoholProduct.org_id == org_id)
    )
    return {output: {"marked_by": who, "marked_at": at.isoformat()} for output, at, who in rows}
