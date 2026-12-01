# Fixture: the code the rule sqlalchemy-query-in-comprehension must FIRE on.
#
# The same N+1 as sqlalchemy-query-in-for-loop, written as a comprehension, which the
# for-loop rule cannot see.

from app.core.db.models.execution import Execution


def executions_for(session, org_id, ids):
    return [session.query(Execution).filter(Execution.org_id == org_id, Execution.id == i).one() for i in ids]


def names_by_item(inventory_repo, org_id, item_ids):
    return {i: inventory_repo.get_inventory_item_by_id(i, org_id).name for i in item_ids}
