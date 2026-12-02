# Fixture: the code the rule name-as-identifier-filter must FIRE on.
#
# Shapes taken from the AUDIT-NAME-AS-ID sweep: finished stock drained by product name, a product
# profile found by its name, a stock place found by its label. Each picks the wrong rows the day
# two of them share a name or one is renamed.

from sqlalchemy import func

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.stock_location import StockLocation
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile


def lots_for_sale(session, org_id, name):
    return session.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.name == name).all()


def lots_for_products(session, org_id, names):
    return session.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.name.in_(names)).all()


def profile_for(session, org_id, item):
    return (
        session.query(AlcoholProductProfile)
        .filter(AlcoholProductProfile.org_id == org_id, func.lower(AlcoholProductProfile.inventory_name) == item.name)
        .one_or_none()
    )


def place_named(session, org_id, label):
    return session.query(StockLocation).filter_by(org_id=org_id, name=label).one_or_none()
