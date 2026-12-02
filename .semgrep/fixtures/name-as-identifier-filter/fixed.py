# Fixture: the code the rule name-as-identifier-filter must stay SILENT on.
#
# The fix: find rows by the key that identifies them (the workflow output's id, the lot's id).
# Also what the rule deliberately leaves alone: matching a person's search text with ilike,
# sorting by name, and a dialect's or table object's `.name`.

from sqlalchemy import func

from app.core.db.models.inventory_item import InventoryItem


def lots_for_sale(session, org_id, source_output_id):
    return (
        session.query(InventoryItem)
        .filter(InventoryItem.org_id == org_id, InventoryItem.source_output_id == source_output_id)
        .all()
    )


def search(session, org_id, typed):
    return (
        session.query(InventoryItem)
        .filter(InventoryItem.org_id == org_id, InventoryItem.name.ilike(f"%{typed}%"))
        .order_by(func.lower(InventoryItem.name))
        .all()
    )


def is_postgres(conn, table, org_table):
    return conn.dialect.name == "postgresql" and table.name == org_table
