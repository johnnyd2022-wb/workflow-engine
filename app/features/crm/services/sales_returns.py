"""GL-P01b: record goods a customer sent back.

Money, goods and duty stay three separate records (docs/returns-and-credits.md):

* a Xero credit note (GL-P01a) is the money; it never moves stock;
* a ``SalesReturn`` (this module) is the goods; only it moves stock;
* goods back inside the licensed area become a *possible* duty credit on the excise draft
  (``excise._customer_returns``), never claimed automatically.

By condition:

* ``resaleable`` - back into the batch it was sold from when the sale line is known
  (the FIFO allocation behind the credited invoice), else into a new lot;
* ``damaged``    - into a new lot of its own, placed on quality hold (GL-P02);
* ``destroyed``  - nothing usable: a lot is recorded and written off at once (wastage register).

Goods go back into the batch they were sold from only when received at that batch's place;
received anywhere else they are a new lot there, so excise classifies the return by where it
was actually received.

A line can't have more returned than was credited (or sold), counting earlier returns.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.services import lot_holds
from app.core.utils.time import utc_now
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import CONDITIONS, SalesReturn
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.services.sale_overlaps import credit_copies, sale_keys
from app.features.crm.services.sales_traceability_service import (
    _SALE_STATUSES,
    SaleLinesChangedError,
    SalesTraceabilityService,
    lock_sale_lines_stably,
)

MAX_NOTE = 500


class ReturnError(ValueError):
    """A return that can't be recorded as asked; the message is shown as-is."""


class ReturnConflictError(ReturnError):
    pass


def _quantity(value) -> Decimal:
    try:
        qty = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError):
        raise ReturnError("Enter how many came back") from None
    if not qty.is_finite() or qty <= 0:
        raise ReturnError("Enter how many came back")
    if qty > Decimal("1e9"):
        raise ReturnError("That quantity is too large")
    return qty


def _stored(value) -> Decimal:
    """A quantity read back from the database. Postgres NUMERIC can hold NaN, and comparing a
    NaN Decimal raises InvalidOperation (not a ValueError), so a non-finite stored value is
    refused here, before any comparison, as a plain error the route turns into a 400."""
    try:
        number = Decimal(str(value if value is not None else 0))
    except (InvalidOperation, ValueError):
        raise ReturnError(
            "A stored quantity on this sale is not a number; correct it before recording a return"
        ) from None
    if not number.is_finite():
        raise ReturnError("A stored quantity on this sale is not a number; correct it before recording a return")
    return number


def _returned_on_line(session: Session, org_id: UUID, line_id: UUID) -> Decimal:
    total = (
        session.query(func.coalesce(func.sum(SalesReturn.quantity), 0))
        .filter(SalesReturn.org_id == org_id, SalesReturn.credit_note_line_id == line_id)
        .scalar()
    )
    return _stored(total)


def returned_on_copies(session: Session, org_id: UUID, *, stock_only: bool = False) -> dict[UUID, Decimal]:
    """Goods already back against the other copy of a credit both systems have, per credit line.
    ``stock_only`` gives the part of them that came back as stock, leaving out what was destroyed.

    While the two count as one credit, one bottle back is one bottle: recording it against either copy
    covers both. Matched by product, never more than the line has left. Saying they are two credits ends it."""
    copies = credit_copies(session, org_id)
    if not copies:
        return {}
    lines = (
        session.query(XeroCreditNoteLine, ProductMapping)
        .join(
            ProductMapping,
            (ProductMapping.org_id == XeroCreditNoteLine.org_id)
            & (ProductMapping.id == XeroCreditNoteLine.product_mapping_id),
        )
        .filter(
            XeroCreditNoteLine.org_id == org_id,
            XeroCreditNoteLine.credit_note_id.in_(list(copies)),
            XeroCreditNoteLine.is_current.is_(True),
        )
        .order_by(XeroCreditNoteLine.id)
        .all()
    )
    own = {
        line_id: _stored(total)
        for line_id, total in session.query(SalesReturn.credit_note_line_id, func.sum(SalesReturn.quantity))
        .filter(SalesReturn.org_id == org_id, SalesReturn.credit_note_line_id.in_([line.id for line, _m in lines]))
        .group_by(SalesReturn.credit_note_line_id)
    }
    if not own:
        return {}
    destroyed = (
        {
            line_id: _stored(total)
            for line_id, total in session.query(SalesReturn.credit_note_line_id, func.sum(SalesReturn.quantity))
            .filter(
                SalesReturn.org_id == org_id,
                SalesReturn.credit_note_line_id.in_(list(own)),
                SalesReturn.condition == "destroyed",
            )
            .group_by(SalesReturn.credit_note_line_id)
        }
        if stock_only
        else {}
    )

    def product(mapping):
        return mapping.biz_e_source_output_id or mapping.id

    back: dict[tuple, Decimal] = {}
    in_stock: dict[tuple, Decimal] = {}
    for line, mapping in lines:
        key = (copies[line.credit_note_id], product(mapping))
        total = own.get(line.id, Decimal(0))
        back[key] = back.get(key, Decimal(0)) + total
        in_stock[key] = in_stock.get(key, Decimal(0)) + total - destroyed.get(line.id, Decimal(0))
    covered = {}
    for line, mapping in lines:
        key = (line.credit_note_id, product(mapping))
        credited = abs(_stored(line.quantity if line.quantity is not None else 1))
        room = credited * credited_units_per_line(line, mapping) - own.get(line.id, Decimal(0))
        take = max(min(room, back.get(key, Decimal(0))), Decimal(0))
        if take:
            back[key] -= take
            kept = min(take, in_stock[key])
            in_stock[key] -= kept
            covered[line.id] = kept if stock_only else take
    return covered


def _refuse_held_sale(session: Session, org_id: UUID, allocation: SalesFifoAllocation) -> None:
    """A Xero sale that biz-e already has gives its stock back by itself, so goods can't come back against it too.
    Call with the sale line locked: whoever holds the sale needs that lock before its stock moves."""
    held = session.query(XeroInvoice.overlap).filter(
        XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id == allocation.xero_invoice_id
    )
    if held.scalar() is not None:
        raise ReturnConflictError(
            "This Xero invoice isn't counted any more: biz-e already has the sale, or it's from before your sales "
            "count. Reload the page, then record the return against the invoice that counts."
        )


def _returned_on_allocation(session: Session, org_id: UUID, allocation_id: UUID) -> Decimal:
    total = (
        session.query(func.coalesce(func.sum(SalesReturn.quantity), 0))
        .filter(SalesReturn.org_id == org_id, SalesReturn.allocation_id == allocation_id)
        .scalar()
    )
    return _stored(total)


def _same_product(session: Session, org_id: UUID, mapping: ProductMapping):
    """Sale lines of the credited product by identity (wb NAMEID-FIFO): the lines this mapping made,
    or lines whose batch was made from the mapping's workflow output. Never by product name."""
    same_product = SalesFifoAllocation.product_mapping_id == mapping.id
    if mapping.biz_e_source_output_id is not None:
        same_product = same_product | SalesFifoAllocation.inventory_item_id.in_(
            session.query(InventoryItem.id).filter(
                InventoryItem.org_id == org_id,
                InventoryItem.source_output_id == mapping.biz_e_source_output_id,
            )
        )
    return same_product


def units_per_line(mapping: ProductMapping | None) -> Decimal:
    """Stock units in one document unit of the product (a case of 3 is 3): what the sale took from
    stock for each unit invoiced, and so what comes back for each unit credited."""
    return Decimal(int(getattr(mapping, "units_per_line", None) or 1))


def credited_units_per_line(line: XeroCreditNoteLine, mapping: ProductMapping | None) -> Decimal:
    """Stock units in one credited unit of this credit line: the pack size recorded on the line when
    it was mapped (!852 review), so a later edit to the mapping's pack size never changes how much an
    existing credit can have back. Only a line from before that snapshot reads the mapping."""
    if line.units_per_line is not None:
        return Decimal(int(line.units_per_line))
    return units_per_line(mapping)


def _sale_line_for(session: Session, org_id: UUID, note: XeroCreditNote, mapping: ProductMapping, qty: Decimal):
    """The FIFO sale line on a credited invoice that this return most likely came from.

    Newest first (a credit usually follows the latest delivery), skipping tasting sales (they
    never moved warehouse stock) and lines already fully returned.
    """
    invoice_ids = sale_keys(session, org_id, note.allocated_invoice_ids)
    if not invoice_ids:
        return None
    same_product = _same_product(session, org_id, mapping)

    # Locked in id order, the order a Xero sync locks the sale lines it will undo in before it
    # moves any stock (wb XERO-VOID-AFTER-RETURN): a void either waits for this return and nets it off, or
    # has already removed the line, which the lock then skips. What came back is counted after
    # the lock, so a return committed meanwhile is seen. A sale line reassigned while this waited
    # is replaced by new ones: those are locked too, never left out (``lock_sale_lines_stably``).
    def current() -> set[UUID]:
        return {
            a_id
            for (a_id,) in session.query(SalesFifoAllocation.id).filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.xero_invoice_id.in_(invoice_ids),
                SalesFifoAllocation.tasting_allocation_id.is_(None),
                same_product,
            )
        }

    try:
        held = lock_sale_lines_stably(SalesTraceabilityService(session), org_id, current)
    except SaleLinesChangedError as exc:
        raise ReturnError(str(exc)) from None
    candidates = (
        session.query(SalesFifoAllocation)
        .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.id.in_(held))
        .populate_existing()
        .all()
        if held
        else []
    )
    candidates.sort(key=lambda a: a.id)
    candidates.sort(key=lambda a: a.created_at, reverse=True)
    most = Decimal(0)
    for allocation in candidates:
        left = _stored(allocation.quantity) - _returned_on_allocation(session, org_id, allocation.id)
        if left >= qty:
            return allocation
        most = max(most, left)
    if candidates:
        # The credited invoice's sale lines are known, so every return against them must land on
        # one: that is the guard the invoice path shares, so the two can never add up past what
        # was sold. A quantity no single line can take is recorded in parts.
        if not most.is_finite() or most <= 0:
            raise ReturnError("Everything sold on the credited invoice has already come back")
        raise ReturnError(
            f"Only {most.normalize():f} can come back against one sale line on the credited invoice; "
            "record the rest separately"
        )
    if _voided_sale_put_back(session, org_id, invoice_ids, mapping):
        # wb XERO-VOID-FIRST-RETURN: every unit this sale took is back already (by the void, or by
        # returns before it). Recording these goods as a lot of their own would count them twice.
        raise ReturnConflictError(
            "The credited invoice was voided in Xero, so everything it sold is already accounted for: "
            "put back by the void or returned earlier. "
            "If some came back damaged or broken, hold or write off those units in their batch instead."
        )
    return None


def _voided_sale_put_back(session: Session, org_id: UUID, invoice_ids: list[str], mapping: ProductMapping) -> bool:
    """Did one of these invoices, now voided, sell this product out of biz-e stock?

    If so, every unit it sold is accounted for already: put back by the void, or by a return
    recorded before it. A sale that took stock leaves a stock event referenced
    ``xero:<invoice>:<line>`` on its batch (taken by FIFO or by hand, or put back), and that
    record stays when the void deletes the sale lines, even when everything had come back and the
    void put nothing back (Codex on !872). Read after the sale lines are locked, so a void
    committed while this waited is seen. A voided sale that never took biz-e stock (unmatched,
    or before go-live) has no such event: its goods coming back are new stock.
    """
    from app.core.db.models.entity_event import EntityEvent

    voided = [
        invoice_id
        for (invoice_id,) in session.query(XeroInvoice.xero_invoice_id).filter(
            XeroInvoice.org_id == org_id,
            XeroInvoice.xero_invoice_id.in_(invoice_ids),
            func.upper(func.coalesce(XeroInvoice.status, "")).notin_(_SALE_STATUSES),
        )
    ]
    if not voided:
        return False
    reference = EntityEvent.payload["reference"].astext
    query = session.query(EntityEvent.id).filter(
        EntityEvent.org_id == org_id,
        EntityEvent.entity_type == "inventory_item",
        EntityEvent.event_type == "inventory_item.quantity_adjusted",
        EntityEvent.payload["reason"].astext.in_(
            ("sales_fifo_consumption", "sales_manual_allocation", "sales_fifo_reversal")
        ),
        or_(*(reference.like(f"xero:{_like_literal(invoice_id)}:%", escape="\\") for invoice_id in voided)),
    )
    if mapping.biz_e_source_output_id is not None:
        # This product by identity (wb NAMEID-FIFO): a batch made from the mapping's output.
        query = query.filter(
            EntityEvent.entity_id.in_(
                session.query(InventoryItem.id).filter(
                    InventoryItem.org_id == org_id,
                    InventoryItem.source_output_id == mapping.biz_e_source_output_id,
                )
            )
        )
    return session.query(query.exists()).scalar()


def _like_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _place(session: Session, org_id: UUID, location_id: UUID | None, fallback: InventoryItem | None):
    """Where the goods were received: a named area (and its site), else where the batch is."""
    from app.core.db.models.stock_location import StockLocation

    if location_id is not None:
        loc = (
            session.query(StockLocation)
            .filter(StockLocation.org_id == org_id, StockLocation.id == location_id)
            .one_or_none()
        )
        if loc is None:
            raise LookupError("Stock area not found")
        return loc.site_id, loc.id
    if fallback is not None:
        return fallback.site_id, fallback.location_id
    return None, None


class ReturnNeedsCustomerError(ReturnConflictError):
    """The credit note's customer isn't known by identity: a person chooses one (never by name)."""

    def __init__(self, message: str, choices: list[dict]):
        super().__init__(message)
        self.choices = choices


def _customer_identity(
    session: Session, org_id: UUID, invoice_id: str | None, note: XeroCreditNote | None
) -> tuple[UUID | None, str | None]:
    """Resolve agreeing customer references from the credit and its original sale."""
    from app.features.crm.models.customer_link import LINKED, CustomerLink
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.repositories.customer_link_repo import CustomerLinkRepository

    invoice_ids = {str(value) for value in (note.allocated_invoice_ids or [])} if note else set()
    if invoice_id and invoice_id not in invoice_ids and invoice_id in sale_keys(session, org_id, invoice_ids):
        # Xero credited its copy of a biz-e sale (SALES-NX-OVERLAP): the sale that counts says whose it is.
        note, invoice_ids = None, set()
    if invoice_id:
        invoice_ids.add(invoice_id)
    query = (
        session.query(
            XeroInvoice.xero_contact_id,
            XeroContact.id,
            # A linked customer may be a different contact now, in another Xero organisation: the one
            # that counts is its contact in the sale's organisation (SALES-NX-IDENTITY).
            func.coalesce(CustomerLink.xero_contact_id, XeroContact.xero_contact_id),
            XeroInvoice.xero_tenant_id,
        )
        .select_from(XeroInvoice)
        .outerjoin(
            CustomerLink,
            (CustomerLink.org_id == org_id)
            & (CustomerLink.contact_id == XeroInvoice.contact_id)
            & (CustomerLink.xero_tenant_id == XeroInvoice.xero_tenant_id)
            & (CustomerLink.status == LINKED),
        )
        .outerjoin(
            XeroContact,
            (XeroContact.id == XeroInvoice.contact_id)
            & (XeroContact.org_id == org_id)
            # A biz-e invoice has no Xero connection: its contact is the one it names.
            & (
                (XeroContact.xero_tenant_id == XeroInvoice.xero_tenant_id)
                | XeroContact.xero_tenant_id.is_(None)
                | XeroInvoice.xero_tenant_id.is_(None)
                | CustomerLink.id.isnot(None)
            ),
        )
        .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id.in_(invoice_ids))
    )
    invoices = query.all() if invoice_ids else []
    if note is not None and any(tenant != note.xero_tenant_id for _, _, _, tenant in invoices):
        raise ReturnConflictError("The credit note and sale belong to different Xero connections.")
    remote_ids = {value for remote, _, linked, _ in invoices for value in (remote, linked) if value}
    if note is not None and note.xero_contact_id:
        remote_ids.add(note.xero_contact_id)
    local_ids = {local for _, local, _, _ in invoices if local is not None}
    remote_id = next(iter(remote_ids)) if len(remote_ids) == 1 else None
    found = None
    if remote_id:
        tenant_id = note.xero_tenant_id if note is not None else invoices[0].xero_tenant_id
        found = (
            session.query(XeroContact.id)
            .filter(
                XeroContact.org_id == org_id,
                XeroContact.xero_contact_id == remote_id,
                (XeroContact.xero_tenant_id == tenant_id) | XeroContact.xero_tenant_id.is_(None),
            )
            .scalar()
        )
        if found is None:
            linked = CustomerLinkRepository(session).customer_by_xero_id(org_id, remote_id)
            found = linked.id if linked is not None else None
        if found is not None:
            local_ids.add(found)
    if len(remote_ids) > 1 or len(local_ids) > 1:
        raise ReturnConflictError("The credit note and sale records identify different customers. Check them in Xero.")
    if note is not None and note.xero_contact_id:
        # A stored credit ContactID takes precedence over missing invoice data.
        return found, remote_id
    if len(invoices) == len(invoice_ids) and all(remote or local for remote, local, _, _ in invoices):
        return next(iter(local_ids), None), remote_id
    return None, remote_id


def pending_customer_choices(session: Session, org_id: UUID, note: XeroCreditNote) -> list[dict] | None:
    """A credit naming a customer that still needs a person's confirmation."""
    try:
        known, remote = _customer_identity(session, org_id, None, note)
    except ReturnConflictError:
        # The write displays the conflict. Choosing a contact cannot resolve inconsistent records.
        return None
    if known is None and (remote or (note.contact or "").strip()):
        return customer_choices(session, org_id, note, remote)
    return None


def customer_choices(session: Session, org_id: UUID, note: XeroCreditNote, remote_id: str | None = None) -> list[dict]:
    """Customers a person can choose from, labelled so two with one name can be told apart.

    Those whose name reads like the note's come first; the name only orders the list, the person
    still chooses. Ids are carried for the API; labels never show them."""
    from sqlalchemy import case

    from app.features.crm.models.xero_contact import XeroContact

    key = (note.contact or "").strip().lower()
    query = session.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.is_customer.is_(True))
    query = query.filter((XeroContact.xero_tenant_id == note.xero_tenant_id) | XeroContact.xero_tenant_id.is_(None))
    if remote_id:
        query = query.filter(XeroContact.xero_contact_id.is_(None) | (XeroContact.xero_contact_id == remote_id))
    order = [
        func.lower(XeroContact.name),
        XeroContact.email_address.asc().nulls_last(),
        XeroContact.created_at,
        XeroContact.id,
    ]
    if key:
        order.insert(0, case((func.lower(func.trim(XeroContact.name)) == key, 0), else_=1))
    rows = query.order_by(*order).all()
    return _labelled(rows, key)


def _labelled(rows, key: str) -> list[dict]:
    by_name: dict[str, list] = {}
    for row in rows:
        by_name.setdefault((row.name or "").strip().lower(), []).append(row)
    out = []
    seen: dict[str, int] = {}
    for row in rows:
        name = (row.name or "").strip() or "Unnamed customer"
        label = name
        if len(by_name[(row.name or "").strip().lower()]) > 1:
            details = []
            if row.email_address:
                details.append(row.email_address)
            if (row.contact_status or "").upper() == "ARCHIVED":
                details.append("archived in Xero")
            elif not row.xero_contact_id:
                details.append("not in Xero yet")
            if row.account_number:
                details.append(f"account {row.account_number}")
            if not details:
                details.append("no email")
            label = f"{name} · {' · '.join(details)}"
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            label = f"{label} ({seen[label]})"
        out.append(
            {
                "id": str(row.id),
                "label": label,
                "matches_credit_note": bool(key) and (row.name or "").strip().lower() == key,
            }
        )
    return out


def _chosen_contact(session: Session, org_id: UUID, contact_id: UUID | None):
    from app.features.crm.models.xero_contact import XeroContact

    if contact_id is None:
        return None
    found = (
        session.query(XeroContact)
        .filter(XeroContact.org_id == org_id, XeroContact.id == contact_id, XeroContact.is_customer.is_(True))
        .one_or_none()
    )
    if found is None:
        raise LookupError("Customer not found")
    return found


def _customer_for(
    session: Session,
    org_id: UUID,
    invoice_id: str | None,
    credit_note: XeroCreditNote | None,
    chosen,
) -> UUID | None:
    """Attribute the return before changing stock."""
    known, remote_id = _customer_identity(session, org_id, invoice_id, credit_note)
    if known is not None:
        if chosen is not None and chosen.id != known:
            raise ReturnError("That isn't the customer this sale or credit note is for")
        return known
    if chosen is not None:
        if credit_note is not None and chosen.xero_tenant_id not in (None, credit_note.xero_tenant_id):
            raise ReturnError("That customer belongs to a different Xero connection")
        if remote_id and chosen.xero_contact_id and chosen.xero_contact_id != remote_id:
            raise ReturnError("That isn't the customer on this sale or credit note in Xero")
        return chosen.id
    if credit_note is not None and (remote_id or (credit_note.contact or "").strip()):
        raise ReturnNeedsCustomerError(
            "Choose which customer sent this back: biz-e can't tell from the credit note",
            customer_choices(session, org_id, credit_note, remote_id),
        )
    return None


def _write_off(session: Session, org_id: UUID, lot: InventoryItem, qty: Decimal, reason: str, user_id) -> UUID:
    """The same dual write as recording waste (inventory_wastage + a WASTAGE movement)."""
    from app.core.db.models.inventory_movement import InventoryMovement, InventoryMovementType
    from app.core.db.models.inventory_wastage import InventoryWastage
    from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
    from app.core.utils.inventory_quantity import coerce_stored_quantity, parse_stored_quantity_to_decimal

    with allow_inventory_quantity_write(InventoryQuantityWriteReason.WASTAGE_RECORD):
        lot.quantity = coerce_stored_quantity(parse_stored_quantity_to_decimal(lot.quantity) - qty)
        record = InventoryWastage(
            org_id=org_id,
            inventory_item_id=lot.id,
            quantity_wasted=str(qty),
            unit=lot.unit,
            reason=reason[:500],
            recorded_by=str(user_id) if user_id else None,
        )
        session.add(record)
        session.flush()
        session.add(
            InventoryMovement(
                org_id=org_id,
                inventory_item_id=lot.id,
                source_wastage_id=record.id,
                movement_type=InventoryMovementType.WASTAGE.value,
                quantity=coerce_stored_quantity(-qty),
                unit=lot.unit,
                movement_metadata={"wastage_record_id": str(record.id), "customer_return": True},
            )
        )
        session.flush()
    return record.id


def record_return(
    session: Session,
    org_id: UUID,
    user_id: UUID | None,
    *,
    condition: str,
    quantity,
    received_on: date,
    note: str | None = None,
    credit_note_line_id: UUID | None = None,
    allocation_id: UUID | None = None,
    product_name: str | None = None,
    unit: str | None = None,
    location_id: UUID | None = None,
    contact_id: UUID | None = None,
) -> SalesReturn:
    """Record one physical return. Caller commits.

    Sources, most specific first: a sale line (``allocation_id``, from an invoice), a credited
    line (``credit_note_line_id``), or just a product name. ``contact_id`` is the customer a
    person chose; it is needed only when the customer isn't known by identity.
    """
    if condition not in CONDITIONS:
        raise ReturnError("Say what condition it came back in")
    qty = _quantity(quantity)
    note = (note or "").strip() or None
    if note and len(note) > MAX_NOTE:
        raise ReturnError(f"Keep the note under {MAX_NOTE} characters")
    # Server time is UTC; New Zealand is up to a day ahead, so "today there" is still allowed.
    if received_on > utc_now().date() + timedelta(days=1):
        raise ReturnError("The return can't be received in the future")

    allocation = None
    credit_note = None
    source_output_id = None
    chosen = _chosen_contact(session, org_id, contact_id)
    # One lock order for every return and every Xero sync: the credited line, then sale lines by
    # id, then the batch. Two returns naming the same credit (one also naming its sale line) can't
    # then hold each other's next lock. A biz-e credit's void takes the same line locks before it
    # commits, so the read of the credit's status below, a statement after this lock, sees a void
    # that this return waited for.
    if credit_note_line_id is not None:
        # With it, the lines of the credit's copy in the other system: goods back on either count for both.
        note_id = (
            session.query(XeroCreditNoteLine.credit_note_id)
            .filter(XeroCreditNoteLine.org_id == org_id, XeroCreditNoteLine.id == credit_note_line_id)
            .scalar()
        )
        copy_id = credit_copies(session, org_id).get(note_id)
        wanted = XeroCreditNoteLine.id == credit_note_line_id
        if copy_id is not None:
            wanted = XeroCreditNoteLine.credit_note_id.in_([note_id, copy_id])
        session.query(XeroCreditNoteLine.id).filter(XeroCreditNoteLine.org_id == org_id, wanted).order_by(
            XeroCreditNoteLine.id
        ).with_for_update().all()
    if allocation_id is not None:
        allocation = (
            session.query(SalesFifoAllocation)
            .filter(
                SalesFifoAllocation.org_id == org_id,
                SalesFifoAllocation.id == allocation_id,
                SalesFifoAllocation.tasting_allocation_id.is_(None),
            )
            # The one sale line, then its batch: the lock order a Xero sync keeps too. Read afresh
            # once locked (wb XERO-EDIT-AFTER-RETURN): a sale line this session loaded earlier may
            # have been changed by a Xero edit committed while this waited, and its old quantity
            # would let more come back than the customer still holds.
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if allocation is None:
            raise LookupError("Sale line not found")
        _refuse_held_sale(session, org_id, allocation)
        left = _stored(allocation.quantity) - _returned_on_allocation(session, org_id, allocation.id)
        if qty > left:
            raise ReturnError(f"Only {left.normalize():f} more can be returned from this sale")
        product_name = allocation.product_name
    if credit_note_line_id is not None:
        found = (
            session.query(XeroCreditNoteLine, XeroCreditNote, ProductMapping)
            .join(
                XeroCreditNote,
                (XeroCreditNote.org_id == XeroCreditNoteLine.org_id)
                & (XeroCreditNote.id == XeroCreditNoteLine.credit_note_id),
            )
            .join(
                ProductMapping,
                (ProductMapping.org_id == XeroCreditNoteLine.org_id)
                & (ProductMapping.id == XeroCreditNoteLine.product_mapping_id),
            )
            .filter(
                XeroCreditNoteLine.org_id == org_id,
                XeroCreditNoteLine.id == credit_note_line_id,
                XeroCreditNoteLine.is_current.is_(True),
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
            )
            .with_for_update(of=XeroCreditNoteLine)
            .one_or_none()
        )
        if found is None:
            raise LookupError("Credit note line not found")
        line, note_row, mapping = found
        credit_note = note_row
        if allocation is not None and allocation.xero_invoice_id not in sale_keys(
            session, org_id, credit_note.allocated_invoice_ids
        ):
            raise ReturnError("This credit note is not allocated to that invoice")
        if (
            allocation is not None
            and session.query(SalesFifoAllocation.id)
            .filter(SalesFifoAllocation.id == allocation.id, _same_product(session, org_id, mapping))
            .first()
            is None
        ):
            # The same identity rule as an inferred sale line: never put back another product.
            raise ReturnError("That sale line isn't the credited product")
        if line.no_return_at is not None:
            raise ReturnConflictError("This line was recorded as credit only: no more goods are expected")
        # Credited by the document unit (a case), returned by the stock unit (its bottles).
        credited = (
            abs(_stored(line.quantity)) * credited_units_per_line(line, mapping) if line.quantity is not None else None
        )
        on_copy = returned_on_copies(session, org_id).get(line.id, Decimal(0))
        already = _returned_on_line(session, org_id, line.id) + on_copy
        if credited is not None and already + qty > credited:
            if on_copy:
                other = "biz-e" if credit_note.source == "xero" else "Xero"
                left = credited - already
                more = f"only {left.normalize():f} more" if left > 0 else "no more"
                raise ReturnError(
                    f"{on_copy.normalize():f} already came back on the matching {other} credit, so {more} can be "
                    "returned here. If they are two separate "
                    "credits, say so in Sales in both Xero and biz-e, then record this return."
                )
            raise ReturnError(f"Only {(credited - already).normalize():f} more can be returned against this credit")
        if allocation is None:
            product_name = mapping.biz_e_product_name
            source_output_id = mapping.biz_e_source_output_id
            allocation = _sale_line_for(session, org_id, note_row, mapping, qty)
            if allocation is not None:
                _refuse_held_sale(session, org_id, allocation)
    if allocation is None:
        product_name = (product_name or "").strip()
        if not product_name:
            raise ReturnError("Say which product came back")
        if len(product_name) > 500:
            raise ReturnError("That product name is too long")
    xero_invoice_id = allocation.xero_invoice_id if allocation else None
    # Before any stock moves: a return whose customer isn't known waits for a person's choice.
    customer_id = _customer_for(session, org_id, xero_invoice_id, credit_note, chosen)
    unit = allocation.unit if allocation else unit
    if not unit and source_output_id is not None:
        # The product's unit, read from its own stock by identity, never from a same-named product.
        unit = (
            session.query(InventoryItem.unit)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.source_output_id == source_output_id,
                InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            )
            .order_by(InventoryItem.created_at.desc())
            .limit(1)
            .scalar()
        )
    if not unit:
        raise ReturnError("Say what unit it came back in")

    original = session.get(InventoryItem, allocation.inventory_item_id) if allocation else None
    if original is not None and original.org_id != org_id:
        original = None
    if original is not None:
        source_output_id = original.source_output_id
    site_id, received_at_location = _place(session, org_id, location_id, original)

    # The stock moves first, then the row is written whole: the table's check ties condition to
    # what happened to the stock, and Postgres can't defer a CHECK to the end of the transaction.
    return_id = uuid4()
    repo = InventoryRepository(session)
    hold = None
    wastage_id = None
    same_place = original is not None and (original.site_id, original.location_id) == (site_id, received_at_location)
    if condition == "resaleable" and same_place:
        # Back into the very batch it was sold from, received where that batch is: its history
        # and its duty stay its own.
        repo.reverse_final_product_fifo_consumption(
            org_id,
            original.id,
            qty,
            reference=f"Customer return {return_id}",
            commit=False,
            sale_context={"customer_return_id": str(return_id), "invoice": xero_invoice_id},
        )
        resulting_lot_id = original.id
    else:
        # Somewhere else, damaged or destroyed: a lot of its own at the place it was received,
        # carrying the batch number so the trace still reads through.
        extra = {"customer_return": {"return_id": str(return_id), "received_on": received_on.isoformat()}}
        batch = (original.extra_data or {}).get("batch_number") if original is not None else None
        if batch is not None:
            extra["batch_number"] = batch
        lot = repo.create_inventory_item(
            org_id=org_id,
            name=product_name,
            quantity=qty,
            unit=unit,
            inventory_type=InventoryType.FINAL_PRODUCT.value,
            # Still the same product by identity, so a resaleable return can be sold again by
            # FIFO and a recall of that output finds it (wb NAMEID-FIFO).
            source_output_id=source_output_id,
            extra_data=extra,
            commit=False,
            site_id=site_id,
            location_id=received_at_location,
        )
        resulting_lot_id = lot.id
        if condition == "damaged":
            hold = lot_holds.place_hold(
                session, org_id, lot.id, f"Returned damaged{': ' + note if note else ''}"[:500], user_id
            )[0]
        elif condition == "destroyed":
            wastage_id = _write_off(
                session, org_id, lot, qty, f"Customer return destroyed{': ' + note if note else ''}", user_id
            )

    ret = SalesReturn(
        id=return_id,
        org_id=org_id,
        credit_note_line_id=credit_note_line_id,
        allocation_id=allocation.id if allocation else None,
        xero_invoice_id=xero_invoice_id,
        contact_id=customer_id,
        product_name=product_name,
        quantity=qty,
        unit=unit,
        condition=condition,
        received_on=received_on,
        site_id=site_id,
        location_id=received_at_location,
        original_lot_id=original.id if original is not None else None,
        resulting_lot_id=resulting_lot_id,
        hold_id=hold.id if hold else None,
        wastage_id=wastage_id,
        note=note,
        recorded_by=user_id,
        created_at=utc_now(),
    )
    session.add(ret)
    session.flush()
    session.add(
        AuditLog(
            org_id=org_id,
            user_id=user_id,
            action="customer_return_recorded",
            entity="sales_return",
            entity_id=ret.id,
            meta_data={
                "condition": condition,
                "quantity": str(qty),
                "product": product_name,
                "credit_note_line_id": str(credit_note_line_id) if credit_note_line_id else None,
                "allocation_id": str(ret.allocation_id) if ret.allocation_id else None,
                "resulting_lot_id": str(resulting_lot_id),
                "location_id": str(received_at_location) if received_at_location else None,
                "contact_id": str(customer_id) if customer_id else None,
                "customer_chosen": chosen is not None,
            },
        )
    )
    session.flush()
    return ret


def _plain(value) -> str:
    """6, 2.5 -- not 6.0000."""
    return format(Decimal(str(value)).normalize(), "f")


def returnable_sale_lines(session: Session, org_id: UUID, xero_invoice_id: str) -> list[dict]:
    """The sale lines on one invoice that goods could come back from, with what's left of each."""
    rows = (
        session.query(SalesFifoAllocation)
        .filter(
            SalesFifoAllocation.org_id == org_id,
            SalesFifoAllocation.xero_invoice_id == xero_invoice_id,
            SalesFifoAllocation.tasting_allocation_id.is_(None),
        )
        .order_by(SalesFifoAllocation.product_name, SalesFifoAllocation.created_at)
        .all()
    )
    returned = (
        dict(
            session.query(SalesReturn.allocation_id, func.sum(SalesReturn.quantity))
            .filter(SalesReturn.org_id == org_id, SalesReturn.allocation_id.in_([r.id for r in rows]))
            .group_by(SalesReturn.allocation_id)
            .all()
        )
        if rows
        else {}
    )
    out = []
    for row in rows:
        try:
            back = _stored(returned.get(row.id) or 0)
            left = _stored(row.quantity) - back
        except ReturnError:
            continue  # a corrupt stored quantity: not offered, rather than failing the list
        out.append(
            {
                "allocation_id": str(row.id),
                "product_name": row.product_name,
                "unit": row.unit,
                "sold": _plain(row.quantity),
                "returned": _plain(back),
                "returnable": _plain(left),
            }
        )
    return out


def serialise(ret: SalesReturn) -> dict:
    return {
        "id": str(ret.id),
        "credit_note_line_id": str(ret.credit_note_line_id) if ret.credit_note_line_id else None,
        "xero_invoice_id": ret.xero_invoice_id,
        "product_name": ret.product_name,
        "quantity": str(ret.quantity),
        "unit": ret.unit,
        "condition": ret.condition,
        "received_on": ret.received_on.isoformat(),
        "original_lot_id": str(ret.original_lot_id) if ret.original_lot_id else None,
        "resulting_lot_id": str(ret.resulting_lot_id) if ret.resulting_lot_id else None,
        "on_hold": ret.hold_id is not None,
        "written_off": ret.wastage_id is not None,
        "location_id": str(ret.location_id) if ret.location_id else None,
        "contact_id": str(ret.contact_id) if ret.contact_id else None,
        "note": ret.note,
        "created_at": ret.created_at.isoformat() if ret.created_at else None,
    }


def recent(session: Session, org_id: UUID, limit: int = 50, contact_id: UUID | None = None) -> list[SalesReturn]:
    query = session.query(SalesReturn).filter(SalesReturn.org_id == org_id)
    if contact_id is not None:
        query = query.filter(SalesReturn.contact_id == contact_id)
    return query.order_by(SalesReturn.received_on.desc(), SalesReturn.created_at.desc()).limit(limit).all()
