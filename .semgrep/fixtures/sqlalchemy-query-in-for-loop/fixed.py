# Fixture: the code the rule sqlalchemy-query-in-for-loop must stay SILENT on.
#
# The fix the rule's message recommends: one batched `.in_()` query before the loop, a dict
# lookup inside it. Also the two loop shapes the rule deliberately excludes: a query that IS
# the loop's iterable runs once, not per iteration.

from app.core.db.models.execution import Execution


def source_process_names(session, org_id, items):
    ids = {item.source_execution_id for item in items if item.source_execution_id}
    executions = {
        execution.id: execution
        for execution in session.query(Execution).filter(Execution.org_id == org_id, Execution.id.in_(ids)).all()
    }
    names = {}
    for item in items:
        execution = executions.get(item.source_execution_id)
        names[item.id] = execution.process_id if execution else None
    return names


def every_execution(session, org_id):
    out = []
    for execution in session.query(Execution).filter(Execution.org_id == org_id).all():
        out.append(execution.id)
    for row in session.execute(Execution.__table__.select()):
        out.append(row.id)
    return out
