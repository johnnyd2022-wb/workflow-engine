# Fixture: the code the rule sqlalchemy-query-in-comprehension must stay SILENT on.
#
# One batched query; the comprehension only reads rows. A query in the comprehension's
# iterable runs once. A literal tuple of three models is a fixed, bounded fan-out (the shape
# of app/features/sites/service.py's "is anything stored yet?" check), not an N+1.

from app.core.db.models.execution import Execution
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.stock_location import StockLocation


def executions_for(session, org_id, ids):
    rows = session.query(Execution).filter(Execution.org_id == org_id, Execution.id.in_(ids)).all()
    return [row for row in rows]


def execution_ids(session, org_id):
    return [row.id for row in session.query(Execution).filter(Execution.org_id == org_id).all()]


def anything_stored(session, org_id):
    return any(
        session.query(model.id).filter(model.org_id == org_id).first() is not None
        for model in (StockLocation, Execution, InventoryItem)
    )
