# Fixture: the code the rule sqlalchemy-all-without-limit must FIRE on.
#
# The rule only runs on backend files, so this fixture lives under a `backend/` directory.
# An org-wide list with no bound: its size grows with the tenant's history.

from app.core.db.models.inventory_item import InventoryItem


def list_all_items(db, org_id):
    items = db.query(InventoryItem).filter(InventoryItem.org_id == org_id).all()
    return [item.id for item in items]
