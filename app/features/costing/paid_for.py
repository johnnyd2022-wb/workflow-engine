"""Who paid for stock, and the purchase that did (wb LIVE-COGS-PAIDBY; Johnny, 2026-12-25: both).

Two optional facts about one delivery, given as the stock is added:

* **who paid**: one of the business's own short list (``paid_for_choices``), by id. It is a note about
  the receipt and changes no cost, so it works with no accounting connected;
* **the Xero purchase that paid**: an ordinary ``purchase_allocations`` row, the same link the Purchases
  page makes. The purchase then *is* the price of that delivery, so no typed price is kept beside it.

Neither may stop stock being added: what can't be saved comes back as a sentence for the person adding it.

Every business starts with ``STARTERS``. Their ids are worked out from the organisation, so nothing is
written until one is used, renamed or retired. A choice is retired, never deleted: old stock still names it.
Callers own the commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.utils.time import utc_now
from app.features.costing import actions, service
from app.features.costing.models import (
    DIRECT_KINDS,
    CostFlow,
    PaidForChoice,
    PurchaseAllocation,
    PurchaseDocument,
    PurchaseLine,
    StockReceiptPayer,
)
from app.features.costing.service import CostingError, CostingNotFoundError

ZERO = Decimal("0")
NAME_MAX = 60
MAX_CHOICES = 20
OPEN_PURCHASES = 50
# (key the id is made from, name). Never change a key: it is the choice's identity.
STARTERS = (
    ("business_account", "Business account"),
    ("credit_card", "Credit card"),
    ("owner_personally", "Owner personally"),
)


class PaidForConflictError(CostingError):
    """Another choice in use has that name (409)."""


def _starter_id(org_id: UUID, key: str) -> UUID:
    return uuid5(org_id, f"paid_for:{key}")


# --- the list ---------------------------------------------------------------------------------------


def choices(db: Session, org_id: UUID) -> list[dict]:
    """The starters in their own order, then the business's own, each ``{id, name, is_active}``."""
    stored = {
        row.id: row
        for row in db.query(PaidForChoice)
        .filter(PaidForChoice.org_id == org_id)
        .order_by(PaidForChoice.created_at, PaidForChoice.id)
    }
    out = []
    for key, name in STARTERS:
        row = stored.pop(_starter_id(org_id, key), None)
        out.append(
            {
                "id": str(_starter_id(org_id, key)),
                "name": row.name if row else name,
                "is_active": row.is_active if row else True,
            }
        )
    out.extend({"id": str(row.id), "name": row.name, "is_active": row.is_active} for row in stored.values())
    return out


def _choice(db: Session, org_id: UUID, raw: Any) -> PaidForChoice:
    """The choice with this id in this organisation, storing a starter the first time it is needed."""
    choice_id = actions._uuid(raw)
    starter = next((name for key, name in STARTERS if _starter_id(org_id, key) == choice_id), None)
    if starter:
        db.execute(
            insert(PaidForChoice.__table__)
            .values(
                id=choice_id, org_id=org_id, name=starter, is_active=True, created_at=utc_now(), updated_at=utc_now()
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
    row = (
        db.query(PaidForChoice)
        .filter(PaidForChoice.org_id == org_id, PaidForChoice.id == choice_id)
        .with_for_update()
        .one_or_none()
        if choice_id
        else None
    )
    if row is None:
        raise CostingNotFoundError("That choice isn’t on your list")
    return row


def _name(raw: Any) -> str:
    name = " ".join(raw.split()) if isinstance(raw, str) else ""
    if not name or "\x00" in name:
        raise CostingError("Give it a name, like Owner personally")
    if len(name) > NAME_MAX:
        raise CostingError(f"The name can be at most {NAME_MAX} characters")
    return name


def _free(db: Session, org_id: UUID, name: str, *, besides: UUID | None = None) -> None:
    in_use = [c for c in choices(db, org_id) if c["is_active"] and c["id"] != str(besides)]
    if any(c["name"].casefold() == name.casefold() for c in in_use):
        raise PaidForConflictError(f"{name} is already on the list")
    if len(in_use) >= MAX_CHOICES:
        raise CostingError(f"The list can hold {MAX_CHOICES}. Stop using one first")


def _lock_list(db: Session, org_id: UUID) -> None:
    """One change to an organisation's list at a time, so two can't both take a name."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"paid_for:{org_id}"})


def create(db: Session, org_id: UUID, body: dict) -> dict:
    if set(body) - {"name"}:
        raise CostingError("Only a name can be set")
    name = _name(body.get("name"))
    _lock_list(db, org_id)
    _free(db, org_id, name)
    row = PaidForChoice(org_id=org_id, name=name, is_active=True)
    db.add(row)
    db.flush()
    return as_dict(row)


def update(db: Session, org_id: UUID, choice_id: Any, body: dict) -> dict:
    """Rename a choice, stop using it, or use it again. Stock already marked with it follows its name."""
    if not body or set(body) - {"name", "is_active"}:
        raise CostingError("Send a name, is_active, or both")
    if "is_active" in body and not isinstance(body["is_active"], bool):
        raise CostingError("is_active must be true or false")
    _lock_list(db, org_id)
    row = _choice(db, org_id, choice_id)
    name = _name(body["name"]) if "name" in body else row.name
    active = body.get("is_active", row.is_active)
    if active:
        _free(db, org_id, name, besides=row.id)
    row.name, row.is_active = name, active
    db.flush()
    return as_dict(row)


def as_dict(row: PaidForChoice) -> dict:
    return {"id": str(row.id), "name": row.name, "is_active": row.is_active}


# --- one delivery -------------------------------------------------------------------------------------


def receipts(db: Session, org_id: UUID, item_id: UUID) -> list[dict]:
    """Each time stock was added to this lot, oldest first, and who paid for it (None: nobody has said)."""
    rows = (
        db.query(CostFlow, PaidForChoice)
        .outerjoin(
            StockReceiptPayer,
            (StockReceiptPayer.org_id == CostFlow.org_id) & (StockReceiptPayer.cost_flow_id == CostFlow.id),
        )
        .outerjoin(
            PaidForChoice,
            (PaidForChoice.org_id == StockReceiptPayer.org_id) & (PaidForChoice.id == StockReceiptPayer.choice_id),
        )
        .filter(
            CostFlow.org_id == org_id,
            CostFlow.inventory_item_id == item_id,
            CostFlow.direction == "in",
            CostFlow.kind.in_(DIRECT_KINDS),
        )
        .order_by(CostFlow.created_at, CostFlow.id)
        .all()
    )
    return [
        {
            "receipt_id": str(flow.id),
            "added_at": flow.created_at.isoformat(),
            "quantity": f"{actions._d(flow.quantity).normalize():f}",
            "choice": as_dict(choice) if choice else None,
        }
        for flow, choice in rows
    ]


def set_payer(db: Session, org_id: UUID, receipt: CostFlow, choice_id: Any, user_id=None) -> None:
    """Say who paid for this delivery, or clear it with None."""
    if choice_id in (None, ""):
        db.query(StockReceiptPayer).filter(
            StockReceiptPayer.org_id == org_id, StockReceiptPayer.cost_flow_id == receipt.id
        ).delete(synchronize_session=False)
        return
    values = {"choice_id": _choice(db, org_id, choice_id).id, "recorded_by_user_id": user_id, "updated_at": utc_now()}
    db.execute(
        insert(StockReceiptPayer.__table__)
        .values(id=uuid5(receipt.id, "payer"), org_id=org_id, cost_flow_id=receipt.id, created_at=utc_now(), **values)
        .on_conflict_do_update(index_elements=["org_id", "cost_flow_id"], set_=values)
    )


def set_receipt_payer(db: Session, org_id: UUID, item_id: Any, receipt_id: Any, body: dict, user_id=None) -> None:
    if set(body) != {"choice_id"}:
        raise CostingError("Send choice_id, or null to clear it")
    item = service.get_lot(db, org_id, item_id, for_update=True)
    receipt_uuid = actions._uuid(receipt_id)
    receipt = (
        db.query(CostFlow)
        .filter(
            CostFlow.org_id == org_id,
            CostFlow.id == receipt_uuid,
            CostFlow.inventory_item_id == item.id,
            CostFlow.direction == "in",
            CostFlow.kind.in_(DIRECT_KINDS),
        )
        .one_or_none()
        if receipt_uuid
        else None
    )
    if receipt is None:
        raise CostingNotFoundError("That delivery isn’t part of this lot")
    set_payer(db, org_id, receipt, body["choice_id"], user_id)


# --- the purchase that paid ---------------------------------------------------------------------------


def open_purchases(db: Session, org_id: UUID) -> list[dict]:
    """Purchases still waiting to be recorded, newest first, with what is left on each: the ones a new
    delivery can be linked to. Empty with no accounting connected."""
    settings = service.get_settings(db, org_id)
    used = (
        db.query(
            PurchaseAllocation.purchase_line_id.label("line_id"), func.sum(PurchaseAllocation.amount).label("amount")
        )
        .filter(PurchaseAllocation.org_id == org_id, PurchaseAllocation.status == "active")
        .group_by(PurchaseAllocation.purchase_line_id)
        .subquery()
    )
    left = PurchaseLine.amount_ex_tax - func.coalesce(used.c.amount, 0) - PurchaseLine.not_stock_amount
    query = (
        db.query(PurchaseLine, PurchaseDocument, left)
        .join(
            PurchaseDocument,
            (PurchaseDocument.org_id == PurchaseLine.org_id) & (PurchaseDocument.id == PurchaseLine.document_id),
        )
        .outerjoin(used, used.c.line_id == PurchaseLine.id)
        .filter(
            PurchaseLine.org_id == org_id,
            PurchaseLine.superseded_at.is_(None),
            PurchaseLine.review_reason.is_(None),
            PurchaseLine.treatment == "stock",
            PurchaseLine.state.in_(("open", "partly_recorded")),
            PurchaseDocument.status == "active",
            PurchaseDocument.kind == "spend",
            left > 0,
        )
    )
    if settings.get("start_date"):
        query = query.filter(
            PurchaseDocument.document_date.is_(None) | (PurchaseDocument.document_date >= settings["start_date"])
        )
    rows = query.order_by(PurchaseDocument.document_date.desc().nullslast(), PurchaseLine.position, PurchaseLine.id)
    return [
        {
            "line_id": str(line.id),
            "payee": doc.payee_name,
            "date": doc.document_date.isoformat() if doc.document_date else None,
            "description": line.description,
            "open": str(actions._q(actions._d(open_left))),
        }
        for line, doc, open_left in rows.limit(OPEN_PURCHASES)
    ]


def _link(db: Session, org_id: UUID, item: InventoryItem, receipt: CostFlow, line_id, amount, user_id) -> None:
    """The purchase pays for exactly this delivery: ``amount``, or all it has left when none is given."""
    line = actions.get_line(db, org_id, line_id)
    doc, left = actions._actionable(db, line)
    if doc.kind != "spend" or line.treatment != "stock" or line.state not in ("open", "partly_recorded"):
        raise CostingError("That purchase is no longer waiting to be recorded")
    if item.inventory_type not in actions.RECORDABLE_TYPES:
        raise CostingError("Only raw materials and finished goods can be linked to a purchase")
    reason = service.editable_reason(db, org_id, item, cost_flow_id=receipt.id)
    if reason:
        raise CostingError(reason)
    already = db.query(PurchaseAllocation.id).filter(
        PurchaseAllocation.org_id == org_id,
        PurchaseAllocation.purchase_line_id == line.id,
        PurchaseAllocation.inventory_item_id == item.id,
    )
    if already.first():
        raise CostingError("That purchase already pays for an earlier delivery of this stock")
    if left <= 0:
        raise CostingError("That purchase has nothing left on it")
    if amount is None:
        amount = left
    if amount <= 0:
        raise CostingError("You typed $0.00, so the purchase didn’t pay for it")
    if amount > left:
        raise CostingError(f"That purchase has only ${left.quantize(Decimal('0.01'))} left on it")
    db.add(
        PurchaseAllocation(
            org_id=org_id,
            purchase_line_id=line.id,
            inventory_item_id=item.id,
            cost_flow_id=receipt.id,
            amount=amount,
            quantity=receipt.quantity,
            status="active",
            created_by_user_id=user_id,
        )
    )
    db.flush()
    actions.derive_state(db, line)
    db.flush()


# --- adding stock -------------------------------------------------------------------------------------


@dataclass
class PaidFor:
    """What the person adding stock said about paying for it."""

    choice_id: UUID | None = None
    purchase_line_id: UUID | None = None

    def __bool__(self) -> bool:
        return bool(self.choice_id or self.purchase_line_id)


def lock_purchase(db: Session, org_id: UUID, paid_for: PaidFor) -> None:
    """Take the purchase's lock before the lot's, the order every other purchase action uses."""
    if paid_for.purchase_line_id:
        db.query(PurchaseLine.id).filter(
            PurchaseLine.org_id == org_id, PurchaseLine.id == paid_for.purchase_line_id
        ).with_for_update().first()


def settle_receipt(
    db: Session,
    org_id: UUID,
    item: InventoryItem,
    receipt: CostFlow | None,
    paid_for: PaidFor,
    total_paid: Decimal | None,
    user_id=None,
) -> list[str]:
    """Price the delivery once (its purchase, else ``total_paid``) and note who paid. A typed price that
    can't be kept still raises, as it always has; nothing said about who paid ever does. Returns what
    couldn't be saved, in words for the person."""
    problems: list[str] = []
    linked = False
    if receipt is None:
        if total_paid is not None:
            raise CostingError("This delivery can't take a price")
        return ["Who paid couldn’t be saved for this stock."] if paid_for else problems
    if paid_for.purchase_line_id:
        try:
            with db.begin_nested():
                _link(db, org_id, item, receipt, paid_for.purchase_line_id, total_paid, user_id)
            linked = True
        except (CostingError, CostingNotFoundError) as error:
            kept = " The total you typed is its cost instead." if total_paid is not None else ""
            problems.append(f"It isn’t linked to the Xero purchase. {error}.{kept}")
    if total_paid is not None and not linked:
        service.set_lot_price(
            db,
            org_id,
            item.id,
            amount=total_paid,
            quantity=receipt.quantity,
            kind="manual",
            cost_flow_id=receipt.id,
            user_id=user_id,
        )
    if paid_for.choice_id:
        try:
            with db.begin_nested():
                set_payer(db, org_id, receipt, paid_for.choice_id, user_id)
        except CostingNotFoundError:
            problems.append("Who paid wasn’t saved, because that choice isn’t on your list.")
    return problems
