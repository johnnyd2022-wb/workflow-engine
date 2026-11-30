# Fixture: the code the rule sqlalchemy-all-without-limit must stay SILENT on.
#
# A bounded page, and the bounded batch-by-id lookup the N+1 rules recommend.

from app.core.db.models.inventory_item import InventoryItem


def list_items_page(db, org_id, limit, offset):
    return (
        db.query(InventoryItem)
        .filter(InventoryItem.org_id == org_id)
        .order_by(InventoryItem.created_at)
        .limit(limit)
        .all()
    )


def items_by_id(db, org_id, ids):
    rows = db.query(InventoryItem).filter(InventoryItem.id.in_(ids), InventoryItem.org_id == org_id).all()
    return {row.id: row for row in rows}
