"""Inventory repository with tenancy enforcement"""

from datetime import date, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from uuid import UUID, uuid4

from sqlalchemy import Numeric, and_, case, exists, func, or_, text, true
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.stock_location import StockLocation
from app.core.domain.inventory_quantity_guard import (
    InventoryQuantityWriteReason,
    allow_inventory_quantity_write,
)
from app.core.domain.library_stock import library_output_id
from app.core.utils.inventory_quantity import coerce_stored_quantity, parse_stored_quantity_to_decimal
from app.core.utils.unit_conversion import is_count_unit, whole_count_error
from app.observability import get_logger, start_span

logger = get_logger(__name__)

_UNTRACKED_EXTRA_FILTER = {"untracked": True}


def producer_stock_predicate():
    """Producer acquisition/sales selectors exclude recorded or unresolved free issue."""
    return and_(
        InventoryItem.contract_customer_id.is_(None),
        or_(InventoryItem.extra_data.is_(None), ~InventoryItem.extra_data.has_key("contract_customer_id")),
    )


def order_goods_predicate():
    """Finished goods a contract order says belong to its customer. The batch link decides, by id, so a
    lot moved between sites stays the customer's. A cancelled order gives its goods back to the producer."""
    from app.features.contract_manufacturing.models.orders import ContractOrder, ContractOrderExecution

    return and_(
        InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
        exists().where(
            ContractOrderExecution.org_id == InventoryItem.org_id,
            ContractOrderExecution.execution_id == InventoryItem.source_execution_id,
            ContractOrder.org_id == ContractOrderExecution.org_id,
            ContractOrder.id == ContractOrderExecution.order_id,
            ContractOrder.finished_goods_owner == "customer",
            ContractOrder.status != "cancelled",
        ),
    )


def producer_goods_predicate():
    """What the producer may sell or plan with as its own: ``producer_stock_predicate`` less finished
    goods a contract order says belong to its customer."""
    return and_(producer_stock_predicate(), ~order_goods_predicate())


def physical_stock_predicate():
    """Exclude stock retained at a stocktake write-off place for movement history."""
    return ~exists().where(
        StockLocation.org_id == InventoryItem.org_id,
        StockLocation.id == InventoryItem.location_id,
        StockLocation.system_kind.is_not(None),
    )


def linked_stock_lots(session, org_id: UUID, item_id: UUID) -> set[UUID]:
    """Lots connected through recorded moves within this organisation."""
    rows = session.execute(
        text("""
            WITH RECURSIVE linked(id) AS (
                SELECT id FROM inventory_items WHERE id = :item_id AND org_id = :org_id
                UNION
                SELECT sibling.id
                FROM linked l
                JOIN stock_transfers t ON l.id IN (t.from_item_id, t.to_item_id) AND t.org_id = :org_id
                JOIN inventory_items sibling
                  ON sibling.id = CASE WHEN t.from_item_id = l.id THEN t.to_item_id ELSE t.from_item_id END
                 AND sibling.org_id = :org_id
            )
            SELECT id FROM linked WHERE id <> :item_id
        """),
        {"org_id": org_id, "item_id": item_id},
    )
    return set(rows.scalars())


def _parse_quantity(value: object | None) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _item_snapshot(item: InventoryItem) -> dict:
    return {
        "id": str(item.id),
        "org_id": str(item.org_id),
        "site_id": str(item.site_id) if item.site_id else None,
        "transfer_receipt_id": str(item.transfer_receipt_id) if item.transfer_receipt_id else None,
        "contract_customer_id": str(item.contract_customer_id) if item.contract_customer_id else None,
        "material_receipt_id": str(item.material_receipt_id) if item.material_receipt_id else None,
        "producer_acquisition_value_included": item.contract_customer_id is None
        and "contract_customer_id" not in (item.extra_data or {}),
        "free_issue_acquisition_cost": "0" if item.contract_customer_id else None,
        "name": item.name,
        "quantity": str(item.quantity),
        "unit": item.unit,
        "inventory_type": item.inventory_type,
        "supplier": item.supplier,
        "barcode": item.barcode,
        "purchase_date": item.purchase_date.isoformat() if item.purchase_date else None,
        "supplier_batch_number": item.supplier_batch_number,
        "expiry_date": item.expiry_date.isoformat() if item.expiry_date else None,
        "source_execution_id": str(item.source_execution_id) if item.source_execution_id else None,
        "source_execution_step_id": str(item.source_execution_step_id) if item.source_execution_step_id else None,
        "source_output_id": str(item.source_output_id) if item.source_output_id else None,
        "source_step_name": item.source_step_name,
        "extra_data": item.extra_data or {},
        "display_label": item.display_label,
    }


def _detect_add_method(extra_data: dict | None, source_execution_id) -> str:
    """Infer how an item was added from its metadata."""
    extra = extra_data or {}
    if source_execution_id:
        return "execution_output"
    if extra.get("barcode_scan"):
        return "barcode_scan"
    if extra.get("csv_import"):
        return "csv_import"
    if extra.get("opening_stock"):
        return "opening_stock"
    return "manual"


def _build_display_label(item: InventoryItem) -> str:
    parts = [item.name]
    if item.supplier_batch_number:
        parts.append(f"Batch #{item.supplier_batch_number}")
    if item.quantity is not None:
        parts.append(f"{item.quantity} {item.unit}")
    return " · ".join(parts)


def _require_whole_count(quantity, unit, name) -> None:
    """Counted goods (bottles, cans, units...) are written in whole numbers (plan 1.2)."""
    message = whole_count_error(quantity, unit, what=f"'{name}'" if name else "Quantity")
    if message:
        raise ValueError(message)


def _is_uuid(value) -> bool:
    try:
        UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return False
    return True


class InventoryRepository:
    """Repository for inventory operations with automatic tenancy enforcement"""

    def __init__(self, db: Session):
        self.db = db

    def find_by_barcode(self, org_id: UUID, barcode: str) -> InventoryItem | None:
        """Return the first inventory item with this barcode in the org (for product-level lookup)."""
        if not barcode or not barcode.strip():
            return None
        return (
            self.db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.barcode == barcode.strip())
            .limit(1)
            .first()
        )

    def _assert_source_refs_belong_to_org(
        self,
        org_id: UUID,
        source_execution_id: UUID | None,
        source_execution_step_id: UUID | None,
        source_output_id: UUID | None = None,
    ) -> None:
        """Reject provenance references that point outside `org_id`.

        All three are accepted from client JSON by `POST /api/core/inventory`, and
        `executions` / `execution_steps` are global tables — nothing in the schema stops a
        row in org A from referencing org B's execution. That reference is then followed by
        lineage enrichment, so an unvalidated reference is a cross-tenant read primitive,
        not just a cosmetic data-integrity problem.

        `source_output_id` is the odd one out: it is `steps.outputs[].id` inside a JSONB
        array with no foreign key at all, so there is nothing to join against. With a step,
        it must be one of that step's declared outputs, or the library stock of one
        (`app.core.domain.library_stock`). Without one (opening stock, a customer return booked
        into a lot of its own), it must be one of this organisation's own outputs: declared by
        one of its workflow steps (or the library stock of one), or already carried by its
        stock. Any other id is refused rather than trusted.

        Same shape as `ExecutionRepository.create_execution`, which already refuses to build
        an execution against a process outside the org.
        """
        from app.core.db.models.execution import Execution
        from app.core.db.models.execution_step import ExecutionStep
        from app.core.db.models.step import Step

        def _deny(reason: str, ref_kind: str, ref_id: object) -> None:
            """Log the refusal before raising.

            A rejected cross-tenant reference is a tenant-boundary probe, and the route
            turns it into an ordinary 400 — so without this it leaves no trace at all and
            prod-sentinel has nothing to find. Same `access_denied` event name the auth
            decorators use (app/core/security/permissions.py), so one query covers both.
            """
            logger.warning(
                "access_denied",
                reason=reason,
                feature="inventory",
                org_id=str(org_id),
                ref_kind=ref_kind,
                ref_id=str(ref_id),
            )

        if source_execution_id is not None:
            owned = (
                self.db.query(Execution.id)
                .filter(Execution.id == source_execution_id, Execution.org_id == org_id)
                .first()
            )
            if not owned:
                _deny("cross_org_source_execution", "source_execution_id", source_execution_id)
                raise ValueError("source_execution_id not found in this organisation")

        owned_step_row = None
        if source_execution_step_id is not None:
            owned_step_row = (
                self.db.query(ExecutionStep)
                .join(Execution, ExecutionStep.execution_id == Execution.id)
                .filter(ExecutionStep.id == source_execution_step_id, Execution.org_id == org_id)
                .first()
            )
            if not owned_step_row:
                _deny("cross_org_source_execution_step", "source_execution_step_id", source_execution_step_id)
                raise ValueError("source_execution_step_id not found in this organisation")
            # A step only means something inside its own batch (cost_flows keys on the pair).
            if source_execution_id is None or owned_step_row.execution_id != source_execution_id:
                _deny("source_step_not_in_execution", "source_execution_step_id", source_execution_step_id)
                raise ValueError("source_execution_step_id must belong to source_execution_id")

        if source_output_id is not None:
            if owned_step_row is None:
                # Stock not made by a batch here (opening stock, a customer return into a lot of
                # its own) still says which product it is (wb NAMEID-FIFO). With no step to check
                # against, the output must be one of this organisation's own: declared by one of
                # its workflow steps, or already carried by its stock.
                held = (
                    self.db.query(InventoryItem.id)
                    .filter(InventoryItem.org_id == org_id, InventoryItem.source_output_id == source_output_id)
                    .first()
                )
                declared_here = (
                    held is not None
                    or self.db.query(Step.id)
                    .filter(Step.org_id == org_id, Step.outputs.contains([{"id": str(source_output_id)}]))
                    .first()
                    is not None
                    or source_output_id in self._library_ids_of_org_outputs(org_id)
                )
                if not declared_here:
                    _deny("source_output_not_in_org", "source_output_id", source_output_id)
                    raise ValueError("source_output_id is not a product output in this organisation")
                return
            step_def = self.db.query(Step).filter(Step.id == owned_step_row.step_id).first()
            declared = (step_def.outputs if step_def else None) or []
            declared_ids = {str(o.get("id")) for o in declared if isinstance(o, dict) and o.get("id")}
            library_ids = {str(library_output_id(output_id)) for output_id in declared_ids if _is_uuid(output_id)}
            if str(source_output_id) not in declared_ids | library_ids:
                _deny("source_output_not_declared_by_step", "source_output_id", source_output_id)
                raise ValueError("source_output_id is not an output of that execution step")

    def _library_ids_of_org_outputs(self, org_id: UUID) -> set[UUID]:
        """The library-stock identity of every output this organisation's steps declare."""
        from app.core.db.models.step import Step

        ids: set[UUID] = set()
        declared = self.db.query(Step.outputs).filter(Step.org_id == org_id).all()
        for (outputs,) in declared:
            for output in outputs or []:
                if isinstance(output, dict) and _is_uuid(output.get("id")):
                    ids.add(library_output_id(output["id"]))
        return ids

    def create_inventory_item(
        self,
        org_id: UUID,
        name: str,
        quantity: str | Decimal,
        unit: str,
        inventory_type: str,
        supplier: str | None = None,
        barcode: str | None = None,
        purchase_date: date | None = None,
        supplier_batch_number: str | None = None,
        expiry_date: date | None = None,
        source_execution_id: UUID | None = None,
        source_execution_step_id: UUID | None = None,
        source_output_id: UUID | None = None,
        source_step_name: str | None = None,
        extra_data: dict | None = None,
        commit: bool = True,
        write_reason: InventoryQuantityWriteReason = InventoryQuantityWriteReason.REPOSITORY_CREATE,
        location_id: UUID | None = None,
        site_id: UUID | None = None,
        transfer_receipt_id: UUID | None = None,
        contract_customer_id: UUID | None = None,
        material_receipt_id: UUID | None = None,
        inventory_item_id: UUID | None = None,
    ) -> InventoryItem:
        """Create a new inventory item. If commit=False, caller is responsible for commit."""
        with start_span(
            "inventory.create",
            attributes={
                "org_id": str(org_id),
                "inventory_type": inventory_type,
                "has_source_execution": source_execution_id is not None,
            },
        ):
            self._assert_source_refs_belong_to_org(
                org_id, source_execution_id, source_execution_step_id, source_output_id
            )
            _require_whole_count(quantity, unit, name)
            with allow_inventory_quantity_write(write_reason):
                item = InventoryItem(
                    id=inventory_item_id or uuid4(),
                    org_id=org_id,
                    name=name,
                    quantity=coerce_stored_quantity(quantity),
                    unit=unit,
                    inventory_type=inventory_type,
                    supplier=supplier,
                    barcode=barcode,
                    purchase_date=purchase_date,
                    supplier_batch_number=supplier_batch_number,
                    expiry_date=expiry_date,
                    source_execution_id=source_execution_id,
                    source_execution_step_id=source_execution_step_id,
                    source_output_id=source_output_id,
                    source_step_name=source_step_name,
                    extra_data=extra_data or {},
                    location_id=location_id,
                    site_id=site_id,
                    transfer_receipt_id=transfer_receipt_id,
                    contract_customer_id=contract_customer_id,
                    material_receipt_id=material_receipt_id,
                )
                item.display_label = _build_display_label(item)
                self.db.add(item)
                self.db.flush()
                _ = item.id

                add_method = _detect_add_method(extra_data, source_execution_id)
                ew = EventWriter(self.db, org_id)
                ew.emit(
                    event_type="inventory_item.created",
                    entity_type="inventory_item",
                    entity_id=item.id,
                    payload={
                        **_item_snapshot(item),
                        "add_method": add_method,
                    },
                )
                # Live cost engine (8.1a): the lot's first inflow, same transaction.
                from app.features.costing.flows import on_lot_created

                on_lot_created(self.db, item, write_reason)

                if commit:
                    self.db.commit()
        return item

    def add_quantity_to_inventory_item(
        self,
        item_id: UUID,
        org_id: UUID,
        quantity_to_add: str,
        extra_data_merge: dict | None = None,
        commit: bool = True,
    ) -> InventoryItem | None:
        """Add quantity to an existing inventory item. Uses SELECT FOR UPDATE to avoid race conditions."""
        with start_span(
            "inventory.quantity_adjust",
            attributes={
                "org_id": str(org_id),
                "inventory_item_id": str(item_id),
                "reason": InventoryQuantityWriteReason.REPOSITORY_ADD_QUANTITY.value,
            },
        ):
            item = self.get_inventory_item_by_id_for_update(item_id, org_id)
            if not item:
                return None
            current = parse_stored_quantity_to_decimal(item.quantity)
            add_val = _parse_quantity(quantity_to_add) or Decimal("0")
            _require_whole_count(add_val, item.unit, item.name)
            if add_val <= 0:
                if commit:
                    self.db.commit()
                return item

            quantity_before = str(current)

            with allow_inventory_quantity_write(InventoryQuantityWriteReason.REPOSITORY_ADD_QUANTITY):
                item.quantity = coerce_stored_quantity(current + add_val)
                if extra_data_merge:
                    merged = dict(item.extra_data or {})
                    for key, value in extra_data_merge.items():
                        if key == "inventory_audit_history" and isinstance(value, list):
                            existing = list(merged.get(key) or [])
                            merged[key] = existing + value
                        else:
                            merged[key] = value
                    item.extra_data = merged

                ew = EventWriter(self.db, org_id)
                event = ew.emit(
                    event_type="inventory_item.quantity_adjusted",
                    entity_type="inventory_item",
                    entity_id=item.id,
                    payload={
                        **_item_snapshot(item),
                        "quantity_before": quantity_before,
                        "quantity_after": str(item.quantity),
                        "delta": str(add_val),
                        "reason": InventoryQuantityWriteReason.REPOSITORY_ADD_QUANTITY.value,
                    },
                    diff={"quantity": {"before": quantity_before, "after": str(item.quantity)}},
                )
                from app.features.costing.flows import on_quantity_added

                on_quantity_added(
                    self.db, item, add_val, event.id, InventoryQuantityWriteReason.REPOSITORY_ADD_QUANTITY
                )

                if commit:
                    self.db.commit()
            self.db.expire(item, ["updated_at"])
            _ = item.updated_at
            return item

    def set_inventory_item_quantity(
        self,
        item_id: UUID,
        org_id: UUID,
        new_quantity: str,
        commit: bool = True,
    ) -> InventoryItem | None:
        """Set inventory quantity to an absolute value, emitting a quantity_adjusted event."""
        with start_span(
            "inventory.quantity_set",
            attributes={
                "org_id": str(org_id),
                "inventory_item_id": str(item_id),
                "reason": InventoryQuantityWriteReason.MANUAL_API_UPDATE.value,
            },
        ):
            item = self.get_inventory_item_by_id_for_update(item_id, org_id)
            if not item:
                return None
            current = parse_stored_quantity_to_decimal(item.quantity)
            target = _parse_quantity(new_quantity)
            # is_finite() must be checked BEFORE any ordering comparison: Decimal("NaN") < 0
            # raises InvalidOperation, which is not a ValueError, so it escapes the route's
            # handler as an unlogged non-JSON 500 instead of a 400.
            if target is None or not target.is_finite() or target < 0:
                raise ValueError("new_quantity must be a non-negative finite number")
            _require_whole_count(target, item.unit, item.name)
            quantity_before = str(current)
            if current == target:
                if commit:
                    self.db.commit()
                return item
            with allow_inventory_quantity_write(InventoryQuantityWriteReason.MANUAL_API_UPDATE):
                item.quantity = coerce_stored_quantity(target)
                # Flush while the write reason is active: the guard authorizes quantity
                # writes at flush time, and EventWriter.emit() below flushes outside this
                # context, where the guard would reject the pending change.
                self.db.flush()
            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="inventory_item.quantity_adjusted",
                entity_type="inventory_item",
                entity_id=item.id,
                payload={
                    **_item_snapshot(item),
                    "quantity_before": quantity_before,
                    "quantity_after": str(item.quantity),
                    "delta": str(target - current),
                    "reason": "manual_correction",
                },
                diff={"quantity": {"before": quantity_before, "after": str(item.quantity)}},
            )
            if commit:
                self.db.commit()
            self.db.expire(item, ["updated_at"])
            _ = item.updated_at
            return item

    def sellable_lots(self, org_id: UUID, source_output_ids):
        """The ids of the lots a sale of these workflow outputs could take from now, as a query."""
        from app.core.services.lot_holds import held_lot_ids_subquery

        return self.db.query(InventoryItem.id).filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_output_id.in_(source_output_ids),
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            producer_goods_predicate(),
            physical_stock_predicate(),
            InventoryItem.quantity > 0,
            # GL-P02: a lot on quality hold is never matched to a sale; the next lot is.
            InventoryItem.id.not_in(held_lot_ids_subquery(org_id)),
        )

    def consume_final_product_fifo(
        self,
        org_id: UUID,
        source_output_id: UUID,
        quantity: str | Decimal,
        reference: str | None = None,
        commit: bool = True,
        sale_context: dict | None = None,
        correlation_id: UUID | None = None,
        site_id: UUID | None = None,
        label: str | None = None,
        within: set[UUID] | None = None,
    ) -> list[dict]:
        """Consume `quantity` units of the FINAL_PRODUCT lots made from workflow output
        `source_output_id` (`steps.outputs[].id`, wb NAMEID-FIFO), draining
        the oldest label/lot batch first -- `extra_data.batch_number` ascending (a batch
        with no number sorts last), ties broken by `purchase_date`/`created_at` -- and
        splitting across items when a batch boundary falls mid-request.

        This is the landing point for sales-driven consumption (including Xero invoice
        sync): batch numbers are assigned once, at production time (see
        scripts/whistlebird_replay_timeline.py's batch-splitting at Labelling), and this
        is the only place they get drained. Nothing is partially consumed if on-hand
        stock across all matching items is short -- raises ValueError instead.

        Lots are found by the output they were made from, never by name: two workflows can
        each make a "Gin 700ml", and either can be renamed. A lot with no output id (stock
        entered before outputs were linked) is never drawn here. `label` is display text for
        error messages only.

        `within` is the lots the caller locked before it changed any stock, when it takes for several
        sale lines: one that turned up since isn't used, because locking it now could deadlock.
        """
        if not isinstance(source_output_id, UUID):
            raise ValueError("Say which product (workflow output) to take stock from")
        what = label or "this product"
        needed = _parse_quantity(quantity)
        if needed is None or not needed.is_finite() or needed <= 0:
            raise ValueError("quantity must be a positive finite number")
        from app.core.db.site_operations import resolve_site

        selected_site = resolve_site(self.db, org_id, site_id)

        with start_span(
            "inventory.consume_fifo",
            attributes={
                "org_id": str(org_id),
                "source_output_id": str(source_output_id),
                "reason": InventoryQuantityWriteReason.SALES_FIFO_CONSUMPTION.value,
            },
        ):
            # Only whole numbers are read as numbers, of any length: one lot's "WB-26-041", or a date such as
            # 20261226001, must not stop every sale from matching. The rest follow, oldest first.
            batch_number = InventoryItem.extra_data["batch_number"].astext
            batch_number_sort = case((batch_number.op("~")(r"^-?[0-9]+$"), batch_number.cast(Numeric)))
            matching = self.sellable_lots(org_id, [source_output_id]).order_by(
                batch_number_sort.asc().nulls_last(),
                InventoryItem.purchase_date.asc().nulls_last(),
                InventoryItem.created_at.asc(),
            )
            if within is not None:
                matching = matching.filter(InventoryItem.id.in_(within))
            if selected_site is not None:
                matching = matching.filter(InventoryItem.site_id == selected_site)
            items = self.lock_lots(org_id, lambda: [lot_id for (lot_id,) in matching])
            # Plan 1.2: counted goods move in whole units and a unit is never split between
            # batches. A lot left holding a fraction (old data) gives up only its whole units;
            # the fraction waits for a stocktake correction.
            counted = bool(items) and all(is_count_unit(i.unit) for i in items)
            if counted:
                _require_whole_count(needed, items[0].unit, label or items[0].name)

            def _usable(item) -> Decimal:
                current = parse_stored_quantity_to_decimal(item.quantity)
                return current.to_integral_value(rounding=ROUND_FLOOR) if counted else current

            total_available = sum((_usable(i) for i in items), Decimal("0"))
            if total_available < needed:
                raise ValueError(f"Insufficient stock for {what!r}: requested {needed}, available {total_available}")

            remaining = needed
            consumed: list[dict] = []
            ew = EventWriter(self.db, org_id)
            with allow_inventory_quantity_write(InventoryQuantityWriteReason.SALES_FIFO_CONSUMPTION):
                for item in items:
                    if remaining <= 0:
                        break
                    current = parse_stored_quantity_to_decimal(item.quantity)
                    take = min(_usable(item), remaining)
                    if take <= 0:
                        continue
                    quantity_before = str(current)
                    item.quantity = coerce_stored_quantity(current - take)
                    # Flush per item while the write reason is active, same as
                    # set_inventory_item_quantity: EventWriter.emit() below flushes
                    # outside this context, where the guard would reject the change.
                    self.db.flush()
                    batch_number = (item.extra_data or {}).get("batch_number")
                    consumed.append(
                        {
                            "inventory_item_id": str(item.id),
                            "batch_number": batch_number,
                            "quantity_consumed": str(take),
                            "unit": item.unit,
                        }
                    )
                    ew.emit(
                        event_type="inventory_item.quantity_adjusted",
                        entity_type="inventory_item",
                        entity_id=item.id,
                        payload={
                            **_item_snapshot(item),
                            "quantity_before": quantity_before,
                            "quantity_after": str(item.quantity),
                            "delta": str(-take),
                            "reason": "sales_fifo_consumption",
                            "reference": reference,
                            "sale": {
                                **(sale_context or {}),
                                "batch_number": batch_number,
                                "quantity_from_batch": str(take),
                                "unit": item.unit,
                            },
                        },
                        diff={"quantity": {"before": quantity_before, "after": str(item.quantity)}},
                        correlation_id=correlation_id,
                    )
                    remaining -= take
            if commit:
                self.db.commit()
            return consumed

    def final_product_stock_by_site(self, org_id: UUID, source_output_id: UUID) -> dict[UUID, Decimal]:
        """What ``consume_final_product_fifo`` could take of a product at each site now: the same lots, and
        whole units only for counted goods. Sites with none are left out."""
        from app.core.services.lot_holds import held_lot_ids_subquery

        rows = self.db.query(InventoryItem.site_id, InventoryItem.quantity, InventoryItem.unit).filter(
            InventoryItem.org_id == org_id,
            InventoryItem.source_output_id == source_output_id,
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            producer_goods_predicate(),
            physical_stock_predicate(),
            InventoryItem.quantity > 0,
            InventoryItem.id.not_in(held_lot_ids_subquery(org_id)),
        )
        stock: dict[UUID, Decimal] = {}
        for site_id, quantity, unit in rows:
            held = parse_stored_quantity_to_decimal(quantity)
            if is_count_unit(unit):
                held = held.to_integral_value(rounding=ROUND_FLOOR)
            if site_id is not None and held > 0:
                stock[site_id] = stock.get(site_id, Decimal("0")) + held
        return stock

    def consume_final_product_lot(
        self,
        org_id: UUID,
        inventory_item_id: UUID,
        quantity: str | Decimal,
        reference: str | None = None,
        commit: bool = True,
        site_id: UUID | None = None,
    ) -> dict:
        """Take ``quantity`` from one chosen final-product lot (plan 1.1 manual matching).

        Same rules as FIFO: whole units for counted goods, never more than the lot holds.
        """
        amount = _parse_quantity(quantity)
        if amount is None or not amount.is_finite() or amount <= 0:
            raise ValueError("quantity must be a positive finite number")
        from app.core.db.site_operations import resolve_site

        selected_site = resolve_site(self.db, org_id, site_id)
        # Read again under the lock, as get_inventory_item_by_id_for_update explains.
        self.db.flush()
        item = (
            self.db.query(InventoryItem)
            .filter(
                InventoryItem.id == inventory_item_id,
                InventoryItem.org_id == org_id,
                InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
                producer_goods_predicate(),
            )
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if item is None:
            raise ValueError("That batch isn't a finished product in this organisation")
        if selected_site is not None and item.site_id != selected_site:
            raise ValueError("That batch does not belong to the shipping site")
        _require_whole_count(amount, item.unit, item.name)
        current = parse_stored_quantity_to_decimal(item.quantity)
        usable = current.to_integral_value(rounding=ROUND_FLOOR) if is_count_unit(item.unit) else current
        if amount > usable:
            raise ValueError(f"Batch {item.supplier_batch_number or item.name} only has {usable} {item.unit}")
        quantity_before = str(current)
        with allow_inventory_quantity_write(InventoryQuantityWriteReason.SALES_FIFO_CONSUMPTION):
            item.quantity = coerce_stored_quantity(current - amount)
            self.db.flush()
        EventWriter(self.db, org_id).emit(
            event_type="inventory_item.quantity_adjusted",
            entity_type="inventory_item",
            entity_id=item.id,
            payload={
                **_item_snapshot(item),
                "quantity_before": quantity_before,
                "quantity_after": str(item.quantity),
                "delta": str(-amount),
                "reason": "sales_manual_allocation",
                "reference": reference,
            },
            diff={"quantity": {"before": quantity_before, "after": str(item.quantity)}},
        )
        if commit:
            self.db.commit()
        return {"inventory_item_id": str(item.id), "quantity_consumed": str(amount), "unit": item.unit}

    def lock_lots(self, org_id: UUID, find, *, wait: bool = True) -> list[InventoryItem] | None:
        """Lock the lots whose ids ``find()`` returns and read them again, in the order it returns them. A sale may
        have changed one since it was loaded.

        Lots are locked by id everywhere, so two requests that need the same ones can't each hold what the other is
        waiting for. Which lots those are can change while this waits, so ``find`` is asked again once they are held.
        If it names others, everything taken here is let go (the savepoint) and it starts over with those as well.
        One that isn't this business's, or doesn't exist, is left out of the answer.

        The transaction must hold no other lot yet, or the order means nothing: lock everything it needs in one call.
        Tests refuse it otherwise (``tests/lock_order.py``).

        ``wait=False`` returns None when somebody else holds one: for a caller that has already written stock events,
        which hold a lock that whoever has the lot may be waiting for.
        """
        self.db.flush()
        wanted = set(find())
        while True:
            savepoint = self.db.begin_nested()
            try:
                lots = {
                    lot.id: lot
                    for lot in self.db.query(InventoryItem)
                    .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(wanted))
                    .order_by(InventoryItem.id)
                    .with_for_update(nowait=not wait)
                    .populate_existing()
                }
            except OperationalError as exc:
                if wait or getattr(exc.orig, "pgcode", None) != "55P03":  # lock_not_available
                    raise
                savepoint.rollback()
                return None
            found = find()
            if wanted.issuperset(found):
                savepoint.commit()
                return [lots[lot_id] for lot_id in found if lot_id in lots]
            savepoint.rollback()
            wanted.update(found)

    def same_batch_at(self, item, location_id, *, stocktake_return=False, stocktake_writeoff=False) -> list[UUID]:
        """The lot at a place that stock moved there from ``item`` is added to, if there is one."""
        from app.core.db.models.stock_location import StockTransfer

        if not item.supplier_batch_number:
            return []
        org_id = item.org_id
        # One batch can be short in two places, or in two deliveries. What is gone from each is held
        # together: it isn't stock, so only its product, batch and production run have to match, and
        # each move record names the lot it was missing from.
        linked_destination = (
            true()
            if stocktake_writeoff
            else InventoryItem.id.in_(linked_stock_lots(self.db, org_id, item.id))
            if stocktake_return
            else self.db.query(StockTransfer.id)
            .filter(
                StockTransfer.org_id == org_id,
                or_(
                    and_(StockTransfer.from_item_id == item.id, StockTransfer.to_item_id == InventoryItem.id),
                    and_(StockTransfer.to_item_id == item.id, StockTransfer.from_item_id == InventoryItem.id),
                ),
            )
            .exists()
        )
        found = (
            # nosemgrep: name-as-identifier-filter -- name is one of 15 equal lot-identity columns and a recorded StockTransfer must link the two rows
            self.db.query(InventoryItem.id)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.name == item.name,
                InventoryItem.supplier_batch_number == item.supplier_batch_number,
                InventoryItem.site_id == item.site_id,
                InventoryItem.unit == item.unit,
                InventoryItem.inventory_type == item.inventory_type,
                InventoryItem.supplier == item.supplier,
                or_(stocktake_writeoff, InventoryItem.purchase_date == item.purchase_date),
                or_(stocktake_writeoff, InventoryItem.expiry_date == item.expiry_date),
                InventoryItem.source_execution_id == item.source_execution_id,
                InventoryItem.source_execution_step_id == item.source_execution_step_id,
                InventoryItem.source_output_id == item.source_output_id,
                InventoryItem.source_step_name == item.source_step_name,
                InventoryItem.transfer_receipt_id.is_(None),
                producer_stock_predicate(),
                linked_destination,
                InventoryItem.location_id.is_(None)
                if location_id is None
                else InventoryItem.location_id == location_id,
                InventoryItem.id != item.id,
            )
            .order_by(InventoryItem.id)
            .first()
        )
        return [found.id] if found else []

    def move_lot(
        self,
        org_id: UUID,
        item_id: UUID,
        quantity: str | Decimal,
        to_location_id: UUID | None,
        occurred_on,
        note: str | None = None,
        user_id: UUID | None = None,
        commit: bool = True,
        *,
        may_move=None,
        stocktake_return: bool = False,
        stocktake_writeoff: bool = False,
    ):
        """Move part (or all) of a lot to another location (plan 2.1).

        The moved quantity becomes a new lot with the same name, batch and lineage at the
        destination; the source lot keeps the rest. Crossing out of the licensed area is
        recorded as direction "out" (an excise removal), crossing back in as "in".
        ``stocktake_writeoff`` is a stocktake's own record of stock that is gone, into its
        write-off place: nothing travels, so the dispatch and receipt rules don't apply to it.
        ``may_move(lot)`` is the caller's own check on the lot (None if there isn't one). It is asked once the lots
        are locked and before anything changes. A caller must not lock the lot to check it first: this then takes
        the locks out of order, and two moves can each wait for the other.
        Returns ``(new_item, transfer)``.
        """
        from app.core.db.models.organisation import Organisation
        from app.core.db.models.stock_location import StockTransfer
        from app.core.db.site_entitlement import sites_on
        from app.core.db.site_operations import resolve_site

        resolve_site(self.db, org_id)  # Hold organisation settings before stock locks.
        mode = self.db.query(Organisation.multiple_sites_enabled).filter(Organisation.id == org_id).one()
        multi_site = sites_on(self.db, org_id, mode.multiple_sites_enabled)

        amount = _parse_quantity(quantity)
        if amount is None or not amount.is_finite() or amount <= 0:
            raise ValueError("quantity must be more than 0")

        def lots_to_move() -> list[UUID]:
            """The lot, then the one of its batch already at the destination."""
            source = (
                self.db.query(InventoryItem)
                .filter(InventoryItem.id == item_id, InventoryItem.org_id == org_id)
                .populate_existing()
                .one_or_none()
            )
            if source is None:
                return []
            there = self.same_batch_at(
                source, to_location_id, stocktake_return=stocktake_return, stocktake_writeoff=stocktake_writeoff
            )
            return [source.id, *there]

        item, existing = [*self.lock_lots(org_id, lots_to_move), None, None][:2]
        if may_move is not None:
            may_move(item)
        if item is None:
            raise ValueError("Stock not found")
        if item.transfer_receipt_id and not stocktake_writeoff:
            raise ValueError("Received fragments require a recorded dispatch and receipt to move")
        if getattr(item, "contract_customer_id", None) is not None or (item.extra_data or {}).get(
            "contract_customer_id"
        ):
            raise ValueError("Customer-owned movements require a recorded ownership-aware transfer")
        _require_whole_count(amount, item.unit, item.name)
        current = parse_stored_quantity_to_decimal(item.quantity)
        if amount > current:
            raise ValueError(f"Only {current.normalize():f} {item.unit} of {item.name} to move")
        if to_location_id == item.location_id:
            raise ValueError("The stock is already there")

        def licensed(location_id, *, destination=False) -> bool:
            if destination and stocktake_writeoff and location_id is None:
                raise ValueError("A write-off goes to the stocktake's own place")
            if location_id is not None:
                loc = (
                    self.db.query(StockLocation)
                    .filter(StockLocation.id == location_id, StockLocation.org_id == org_id)
                    .one_or_none()
                )
                if loc is None:
                    raise ValueError("Location not found")
                if loc.site_id != item.site_id:
                    raise ValueError("Moving between sites requires a recorded dispatch and receipt")
                if loc.system_kind:
                    if destination and stocktake_writeoff:
                        return False
                    raise ValueError("Choose a physical stock location")
                if destination and stocktake_writeoff:
                    raise ValueError("A write-off goes to the stocktake's own place")
            # The compliance module's register decides when it has one (GL-P07 A5); otherwise
            # unplaced stock is inside the licensed area and an area says so with its flag.
            from app.features.compliant.platform.licensed_areas import licensed_place

            decided = licensed_place(self.db, org_id, item.site_id, location_id, occurred_on)
            if decided is not None:
                return decided
            return True if location_id is None else bool(loc.inside_licensed_area)

        was_in, now_in = licensed(item.location_id), licensed(to_location_id, destination=True)
        direction = "out" if was_in and not now_in else ("in" if now_in and not was_in else "internal")
        # Moving between places at one site is a single step. With sites on, crossing the
        # licensed-area boundary is a movement the compliance module rules on: it goes through
        # a recorded dispatch and receipt instead.
        if multi_site and direction != "internal" and not stocktake_writeoff:
            raise ValueError("Moving into or out of the licensed area requires a recorded dispatch and receipt")

        quantity_before = str(current)
        # Same batch already at the destination (e.g. moving stock back): add to it.
        if existing is not None:

            def identity_extra(lot):
                return {
                    key: value
                    for key, value in (lot.extra_data or {}).items()
                    if key not in {"moved_from_item_id", "original_barcode"}
                }

            if getattr(existing, "contract_customer_id", None) is not None or (
                not stocktake_writeoff and identity_extra(existing) != identity_extra(item)
            ):
                existing = None
        if existing is None and item.supplier_batch_number:
            occupied = (
                # nosemgrep: name-as-identifier-filter -- only refuses a move; it never picks a row to write to
                self.db.query(InventoryItem.id)
                .filter(
                    InventoryItem.org_id == org_id,
                    InventoryItem.site_id == item.site_id,
                    InventoryItem.name == item.name,
                    InventoryItem.supplier_batch_number == item.supplier_batch_number,
                    InventoryItem.location_id.is_(None)
                    if to_location_id is None
                    else InventoryItem.location_id == to_location_id,
                    InventoryItem.transfer_receipt_id.is_(None),
                    InventoryItem.id != item.id,
                )
                .first()
            )
            if occupied is not None:
                raise ValueError("Destination has a different lot identity; use recorded dispatch and receipt")
        with allow_inventory_quantity_write(InventoryQuantityWriteReason.STOCK_TRANSFER):
            item.quantity = coerce_stored_quantity(current - amount)
            self.db.flush()
        if existing is not None:
            with allow_inventory_quantity_write(InventoryQuantityWriteReason.STOCK_TRANSFER):
                existing.quantity = coerce_stored_quantity(parse_stored_quantity_to_decimal(existing.quantity) + amount)
                self.db.flush()
            new_item = existing
        else:
            new_item = None
        extra = dict(item.extra_data or {})
        extra["moved_from_item_id"] = str(item.id)
        extra["original_barcode"] = item.barcode or extra.get("original_barcode")
        new_item = new_item or self.create_inventory_item(
            org_id=org_id,
            name=item.name,
            quantity=amount,
            unit=item.unit,
            inventory_type=item.inventory_type,
            supplier=item.supplier,
            barcode=None,
            purchase_date=item.purchase_date,
            supplier_batch_number=item.supplier_batch_number,
            expiry_date=item.expiry_date,
            source_execution_id=item.source_execution_id,
            source_execution_step_id=item.source_execution_step_id,
            source_output_id=item.source_output_id,
            source_step_name=item.source_step_name,
            extra_data=extra,
            commit=False,
            write_reason=InventoryQuantityWriteReason.STOCK_TRANSFER,
            location_id=to_location_id,
            site_id=item.site_id,
        )
        transfer = StockTransfer(
            org_id=org_id,
            from_item_id=item.id,
            to_item_id=new_item.id,
            from_location_id=item.location_id,
            to_location_id=to_location_id,
            quantity=amount,
            unit=item.unit,
            direction=direction,
            occurred_on=occurred_on,
            note=(note or "").strip()[:500] or None,
            created_by_user_id=user_id,
        )
        self.db.add(transfer)
        self.db.flush()  # gives the transfer the id its event names
        EventWriter(self.db, org_id).emit(
            event_type="inventory_item.quantity_adjusted",
            entity_type="inventory_item",
            entity_id=item.id,
            payload={
                **_item_snapshot(item),
                "quantity_before": quantity_before,
                "quantity_after": str(item.quantity),
                "delta": str(-amount),
                "reason": "stock_transfer",
                "reference": f"moved to {new_item.id}",
                "transfer_id": str(transfer.id),
            },
            diff={"quantity": {"before": quantity_before, "after": str(item.quantity)}},
        )
        self.db.flush()
        if commit:
            self.db.commit()
        return new_item, transfer

    def reverse_final_product_fifo_consumption(
        self,
        org_id: UUID,
        inventory_item_id: UUID,
        quantity: str | Decimal,
        reference: str | None = None,
        commit: bool = True,
        sale_context: dict | None = None,
        correlation_id: UUID | None = None,
    ) -> dict:
        """Restore a previously recorded FIFO sale allocation to its original stock item.

        A voided/deleted Xero invoice must return stock to the exact labelled batch that
        supplied it; re-running generic FIFO in reverse would invent a different batch
        history. ``reference`` is kept on the emitted event for invoice-line auditability.
        """
        amount = _parse_quantity(quantity)
        if amount is None or not amount.is_finite() or amount <= 0:
            raise ValueError("quantity must be a positive finite number")

        # Read again under the lock, as get_inventory_item_by_id_for_update explains.
        self.db.flush()
        item = (
            self.db.query(InventoryItem)
            .filter(
                InventoryItem.id == inventory_item_id,
                InventoryItem.org_id == org_id,
                InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
                producer_stock_predicate(),
            )
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if item is None:
            raise ValueError(f"Final product inventory item {inventory_item_id} was not found")

        quantity_before = parse_stored_quantity_to_decimal(item.quantity)
        with allow_inventory_quantity_write(InventoryQuantityWriteReason.SALES_FIFO_REVERSAL):
            item.quantity = coerce_stored_quantity(quantity_before + amount)
            self.db.flush()
            EventWriter(self.db, org_id).emit(
                event_type="inventory_item.quantity_adjusted",
                entity_type="inventory_item",
                entity_id=item.id,
                payload={
                    **_item_snapshot(item),
                    "quantity_before": str(quantity_before),
                    "quantity_after": str(item.quantity),
                    "delta": str(amount),
                    "reason": "sales_fifo_reversal",
                    "reference": reference,
                    "sale": {
                        **(sale_context or {}),
                        "quantity_from_batch": str(amount),
                        "unit": item.unit,
                        "batch_number": (item.extra_data or {}).get("batch_number"),
                    },
                },
                diff={"quantity": {"before": str(quantity_before), "after": str(item.quantity)}},
                correlation_id=correlation_id,
            )
        if commit:
            self.db.commit()
        return {
            "inventory_item_id": str(item.id),
            "batch_number": (item.extra_data or {}).get("batch_number"),
            "quantity_restored": str(amount),
            "unit": item.unit,
        }

    def get_inventory_item_by_id(self, item_id: UUID, org_id: UUID | None = None) -> InventoryItem | None:
        """Get inventory item by ID, optionally scoped to org"""
        query = self.db.query(InventoryItem).filter(InventoryItem.id == item_id)
        if org_id:
            query = query.filter(InventoryItem.org_id == org_id)
        return query.first()

    def get_inventory_item_by_id_for_update(self, item_id: UUID, org_id: UUID) -> InventoryItem | None:
        """Get inventory item by ID with row-level lock (FOR UPDATE).

        ``populate_existing`` matters: a caller that already loaded this row (the barcode route
        does) would otherwise get the identity map's copy back, with the quantity it read before
        the lock, and two concurrent deliveries would each add to the same stale figure. The flush
        first keeps any change this session hasn't written yet (autoflush is off), since
        ``populate_existing`` reloads the row over it.
        """
        self.db.flush()
        return (
            self.db.query(InventoryItem)
            .filter(InventoryItem.id == item_id, InventoryItem.org_id == org_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    def get_untracked_items(
        self,
        org_id: UUID,
        name: str | None = None,
        unit: str | None = None,
        process_id: UUID | None = None,
        quantity_gt_zero: bool = True,
    ) -> list[InventoryItem]:
        from app.core.db.models.execution import Execution

        query = (
            self.db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id)
            .filter(InventoryItem.extra_data.isnot(None))
            .filter(InventoryItem.extra_data.contains(_UNTRACKED_EXTRA_FILTER))
        )
        if name is not None and name != "":
            query = query.filter(InventoryItem.name.ilike(name.strip()))
        if unit is not None and unit != "":
            query = query.filter(InventoryItem.unit == unit.strip())
        if process_id is not None:
            tagged_pid = InventoryItem.extra_data["producing_process_id"].astext == str(process_id)
            query = query.outerjoin(Execution, InventoryItem.source_execution_id == Execution.id).filter(
                Execution.org_id == org_id,
                or_(Execution.process_id == process_id, tagged_pid),
            )
        items = query.all()
        if quantity_gt_zero:
            items = [i for i in items if parse_stored_quantity_to_decimal(i.quantity) > 0]
        return items

    def list_inventory_items(
        self,
        org_id: UUID,
        inventory_type: str | None = None,
        process_id: UUID | None = None,
        limit: int | None = None,
        cursor: tuple | None = None,
        site_id: UUID | None = None,
        producer_owned_only: bool = False,
        non_empty_only: bool = False,
        site_ids: frozenset[UUID] | None = None,
    ) -> list[InventoryItem]:
        """List inventory items for an organisation, optionally filtered by type or process.

        ``site_ids`` keeps only lots at those sites; an empty set is no lots, not every lot.

        ``limit``/``cursor`` are opt-in keyset pagination: with no ``limit`` the full list
        is returned exactly as before. ``cursor`` is (created_at, id) of the last row a
        previous page returned; the sort is (created_at DESC, id DESC).

        ``non_empty_only`` drops lines with nothing left in the query itself, so a page
        holds ``limit`` display rows rather than ``limit`` fetched rows minus however many
        a caller then discards. It is the SQL form of the list route's display filter
        (skip ``quantity <= 0`` and ``abs(quantity) < 0.0001``).
        """
        from sqlalchemy import tuple_ as _tuple

        query = self._inventory_list_query(
            org_id, inventory_type, process_id, site_id, producer_owned_only, non_empty_only, site_ids
        )
        if cursor is not None:
            query = query.filter(_tuple(InventoryItem.created_at, InventoryItem.id) < _tuple(cursor[0], cursor[1]))
        query = query.order_by(InventoryItem.created_at.desc(), InventoryItem.id.desc())
        if limit is not None:
            query = query.limit(limit)
        return query.all()

    def _inventory_list_query(
        self,
        org_id,
        inventory_type,
        process_id,
        site_id,
        producer_owned_only=False,
        non_empty_only=False,
        site_ids=None,
    ):
        query = self.db.query(InventoryItem).filter(InventoryItem.org_id == org_id)
        if non_empty_only:
            query = query.filter(InventoryItem.quantity >= self._NONZERO_QTY)
        if producer_owned_only:
            query = query.filter(producer_stock_predicate())
        if site_id is not None:
            query = query.filter(InventoryItem.site_id == site_id)
        if site_ids is not None:
            query = query.filter(InventoryItem.site_id.in_(site_ids))
        if inventory_type:
            query = query.filter(InventoryItem.inventory_type == inventory_type)
        if process_id:
            from app.core.db.models.execution import Execution

            tagged_pid = InventoryItem.extra_data["producing_process_id"].astext == str(process_id)
            # `Execution.org_id == org_id` belongs inside the join predicate, not beside it:
            # without it the WHERE clause can match on another tenant's execution even though
            # the SELECT stays org-scoped. `get_untracked_items` above already scopes its
            # equivalent join; this one had drifted.
            query = query.outerjoin(Execution, InventoryItem.source_execution_id == Execution.id).filter(
                or_(and_(Execution.org_id == org_id, Execution.process_id == process_id), tagged_pid)
            )
        return query

    def inventory_list_totals(self, org_id, inventory_type, process_id, site_id, *, non_empty_only, site_ids=None):
        rows = (
            self._inventory_list_query(
                org_id, inventory_type, process_id, site_id, non_empty_only=non_empty_only, site_ids=site_ids
            )
            .with_entities(InventoryItem.unit, func.sum(InventoryItem.quantity), func.count(InventoryItem.id))
            .group_by(InventoryItem.unit)
            .order_by(InventoryItem.unit)
            .all()
        )
        from app.core.services import stock_availability

        return {
            "total_count": sum(count for _, _, count in rows),
            "totals": {
                "stock_rule": stock_availability.describe(stock_availability.RECORDED),
                "quantity_by_unit": [
                    {"unit": unit, "quantity": f"{quantity.normalize():f}", "lot_count": count}
                    for unit, quantity, count in rows
                ],
            },
        }

    def count_inventory_items_by_type(self, org_id: UUID) -> dict[str, int]:
        """Count inventory items per inventory_type without fetching full rows.

        A caller that only needs counts (e.g. dashboard metrics) should use this instead
        of filtering the full list_inventory_items(...) result in Python -- that fetches
        every item's columns (including extra_data) just to discard them.
        """
        rows = (
            self.db.query(InventoryItem.inventory_type, func.count(InventoryItem.id))
            .filter(InventoryItem.org_id == org_id)
            .group_by(InventoryItem.inventory_type)
            .all()
        )
        return {inventory_type: count for inventory_type, count in rows}

    # Items with quantity at/below this are "empty" and excluded from every hub count,
    # matching the frontend's `Number(quantity) > 0.0001` guard (core2.html).
    _NONZERO_QTY = Decimal("0.0001")

    def hub_overview_aggregates(self, org_id: UUID, today: date) -> dict:
        """All the scalar inventory numbers the /core hub Overview renders, in one query.

        Replaces the old path where the hub fetched every enriched inventory row via
        ``/api/core/inventory`` (all compliance checks + DAG traces per item) and bucketed
        it in JavaScript. Every count here is over non-empty items only. ``low_stock`` is
        reported as 0: there is no per-item reorder threshold in the schema, and the
        frontend's ratio check was already inert (it needs an ``initial_quantity`` the API
        never sent) -- wired here as a named field so a real implementation has a home.
        """
        nz = InventoryItem.quantity > self._NONZERO_QTY
        linked_expr = or_(
            InventoryItem.source_execution_id.isnot(None),
            InventoryItem.supplier_batch_number.isnot(None),
        )
        exp = InventoryItem.expiry_date
        row = (
            self.db.query(
                func.count(InventoryItem.id).filter(nz).label("nonzero_lines"),
                func.count(InventoryItem.id)
                .filter(nz, InventoryItem.source_execution_id.isnot(None))
                .label("allocated"),
                func.count(InventoryItem.id).filter(nz, linked_expr).label("linked"),
                func.count(InventoryItem.id).filter(nz, exp.isnot(None), exp < today).label("expired"),
                func.count(InventoryItem.id).filter(nz, exp >= today, exp <= today + timedelta(days=7)).label("d0_7"),
                func.count(InventoryItem.id)
                .filter(nz, exp > today + timedelta(days=7), exp <= today + timedelta(days=30))
                .label("d8_30"),
                func.count(InventoryItem.id)
                .filter(nz, exp > today + timedelta(days=30), exp <= today + timedelta(days=90))
                .label("d31_90"),
            )
            .filter(InventoryItem.org_id == org_id)
            .one()
        )
        return {
            "nonzero_lines": row.nonzero_lines or 0,
            "allocated": row.allocated or 0,
            "linked": row.linked or 0,
            "low_stock": 0,
            "expiry": {
                "expired": row.expired or 0,
                "d0_7": row.d0_7 or 0,
                "d8_30": row.d8_30 or 0,
                "d31_90": row.d31_90 or 0,
            },
        }

    def list_traceability_gap_items(self, org_id: UUID, limit: int = 6) -> list[InventoryItem]:
        """Non-empty items with no execution link and no supplier batch number (most recent
        first). Feeds the hub's short "traceability gaps" list -- bounded by ``limit``.
        """
        safe_limit = max(1, min(int(limit or 6), 50))
        return (
            self.db.query(InventoryItem)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.quantity > self._NONZERO_QTY,
                InventoryItem.source_execution_id.is_(None),
                InventoryItem.supplier_batch_number.is_(None),
                # Opening stock has no history by design (plan 1.3); it isn't a gap.
                ~InventoryItem.extra_data.contains({"opening_stock": True}),
            )
            .order_by(InventoryItem.created_at.desc())
            .limit(safe_limit)
            .all()
        )

    def movement_totals_since(self, org_id: UUID, since) -> dict:
        """Signed net, absolute total and event count of inventory movements since
        ``since`` (a tz-aware datetime). One aggregate query for the hub's 24h movement
        widget instead of walking per-item audit logs client-side.
        """
        from app.core.db.models.inventory_movement import InventoryMovement

        row = (
            self.db.query(
                func.coalesce(func.sum(InventoryMovement.quantity), 0).label("net"),
                func.coalesce(func.sum(func.abs(InventoryMovement.quantity)), 0).label("abs_total"),
                func.count(InventoryMovement.id).label("events"),
            )
            .filter(InventoryMovement.org_id == org_id, InventoryMovement.created_at >= since)
            .one()
        )
        return {"net": float(row.net or 0), "abs": float(row.abs_total or 0), "events": row.events or 0}

    def update_inventory_item(
        self,
        item_id: UUID,
        org_id: UUID,
        name: str | None = None,
        quantity: str | Decimal | None = None,
        unit: str | None = None,
        extra_data: dict | None = None,
        commit: bool = True,
    ) -> InventoryItem | None:
        """Update inventory item (must belong to org)."""
        with start_span(
            "inventory.update",
            attributes={"org_id": str(org_id), "inventory_item_id": str(item_id)},
        ):
            item = self.get_inventory_item_by_id(item_id, org_id)
            if not item:
                return None
            if quantity is not None or unit is not None:
                _require_whole_count(
                    quantity if quantity is not None else item.quantity, unit or item.unit, name or item.name
                )

            diff: dict = {}
            if name is not None and name != item.name:
                diff["name"] = {"before": item.name, "after": name}
                item.name = name
            if unit is not None and unit != item.unit:
                diff["unit"] = {"before": item.unit, "after": unit}
                item.unit = unit
            if extra_data is not None:
                item.extra_data = extra_data

            if quantity is not None:
                qty_before = str(item.quantity)
                with allow_inventory_quantity_write(InventoryQuantityWriteReason.REPOSITORY_UPDATE):
                    item.quantity = coerce_stored_quantity(quantity)
                    if str(item.quantity) != qty_before:
                        diff["quantity"] = {"before": qty_before, "after": str(item.quantity)}

                    ew = EventWriter(self.db, org_id)
                    ew.emit(
                        event_type="inventory_item.updated",
                        entity_type="inventory_item",
                        entity_id=item.id,
                        payload=_item_snapshot(item),
                        diff=diff or None,
                    )
                    if commit:
                        self.db.commit()
            else:
                ew = EventWriter(self.db, org_id)
                ew.emit(
                    event_type="inventory_item.updated",
                    entity_type="inventory_item",
                    entity_id=item.id,
                    payload=_item_snapshot(item),
                    diff=diff or None,
                )
                if commit:
                    self.db.commit()

            self.db.expire(item, ["updated_at"])
            _ = item.updated_at
            return item

    def delete_inventory_item(self, item_id: UUID, org_id: UUID) -> bool:
        """Delete inventory item — emits tombstone event before deletion."""
        with start_span(
            "inventory.delete",
            attributes={"org_id": str(org_id), "inventory_item_id": str(item_id)},
        ):
            item = self.get_inventory_item_by_id(item_id, org_id)
            if not item:
                return False

            snapshot = _item_snapshot(item)
            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="inventory_item.deleted",
                entity_type="inventory_item",
                entity_id=item.id,
                payload=snapshot,
            )
            self.db.delete(item)
            self.db.commit()
            return True
