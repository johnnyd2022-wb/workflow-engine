# Fixture: the code the rule sqlalchemy-query-in-for-loop must FIRE on.
#
# One SELECT per inventory item: the classic N+1. With 4,670 lots the sweep's 10x dataset
# shows this shape as `max_per_scope` in the hundreds for one request.

from app.core.db.models.execution import Execution


def source_process_names(session, org_id, items):
    names = {}
    for item in items:
        execution = (
            session.query(Execution)
            .filter(Execution.org_id == org_id, Execution.id == item.source_execution_id)
            .one_or_none()
        )
        names[item.id] = execution.process.name if execution else None
    return names
