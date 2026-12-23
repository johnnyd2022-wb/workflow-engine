"""Explicit, revocable links to plan against a legacy lot without rewriting its provenance."""

from sqlalchemy import or_

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.repositories.inventory_repo import producer_goods_predicate
from app.core.services.stock_availability import at_site
from app.core.utils.unit_conversion import are_units_compatible
from app.features.planning import batch_service
from app.features.planning.models import PlanningLotLink


def _lots(db, org_id, site):
    return db.query(InventoryItem).filter(
        InventoryItem.org_id == org_id,
        at_site(InventoryItem.site_id, site),
        InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
        producer_goods_predicate(),
    )


def _eligible(lot):
    extra = lot.extra_data
    return extra is None or (
        isinstance(extra, dict) and "contract_customer_id" not in extra and not extra.get("library_stock")
    )


def _outputs(db, org_id):
    # Use the same set of unambiguous, published workflow outputs as the production board.
    return [
        {key: output[key] for key in ("id", "name", "unit", "process_name")}
        for output in batch_service.workflow_catalog(db, org_id)
    ]


def review(db, org_id, site):
    rows = (
        _lots(db, org_id, site)
        .add_columns(PlanningLotLink.source_output_id)
        .outerjoin(PlanningLotLink, (PlanningLotLink.org_id == org_id) & (PlanningLotLink.lot_id == InventoryItem.id))
        # Keep existing links removable even after depletion or a later inventory classification.
        .filter(
            or_(
                PlanningLotLink.lot_id.isnot(None),
                InventoryItem.source_output_id.is_(None) & (InventoryItem.quantity > 0),
            )
        )
        .order_by(InventoryItem.name, InventoryItem.created_at, InventoryItem.id)
    )
    lots = [
        {
            "id": str(lot.id),
            "name": lot.name,
            "batch": lot.supplier_batch_number,
            "received": lot.created_at.date().isoformat(),
            "quantity": str(lot.quantity),
            "unit": lot.unit,
            "source_output_id": str(linked) if linked else None,
            "unlink_only": lot.quantity <= 0 or lot.source_output_id is not None,
        }
        for lot, linked in rows
        if _eligible(lot)
    ]
    return {"lots": lots, "outputs": _outputs(db, org_id) if lots else []}


def set_link(db, org_id, lot_id, data):
    org = batch_service._lock_org(db, org_id)
    site = batch_service.resolve_planning_site(db, org, data.site_id)
    lot = _lots(db, org_id, site).filter(InventoryItem.id == lot_id).with_for_update().populate_existing().first()
    if lot is None or not _eligible(lot):
        return False
    if data.source_output_id is not None and (lot.quantity <= 0 or lot.source_output_id is not None):
        return False
    link = db.query(PlanningLotLink).filter_by(org_id=org_id, lot_id=lot_id).populate_existing().first()
    current = link.source_output_id if link else None
    if data.expected_output_id != current:
        raise batch_service.PlanningConflictError("This lot's link changed. Reload before editing it.")
    if data.source_output_id is None:
        if not link:
            raise ValueError("This lot has no planning link to remove")
        db.delete(link)
    else:
        output = next((row for row in _outputs(db, org_id) if row["id"] == str(data.source_output_id)), None)
        if not output or not are_units_compatible(lot.unit, output["unit"]):
            raise ValueError("Choose a workflow output in this business with compatible units")
        if link is None:
            link = PlanningLotLink(org_id=org_id, lot_id=lot_id)
            db.add(link)
        link.source_output_id = data.source_output_id
    db.flush()
    return True
