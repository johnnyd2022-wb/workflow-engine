# Fixture: the code the rule orm-relationship-access-in-loop must stay SILENT on.
#
# Count the related rows in one grouped query instead of touching the relationship per row.

from sqlalchemy import func

from app.core.db.models.step import Step


def step_counts(session, org_id):
    rows = session.query(Step.process_id, func.count(Step.id)).filter(Step.org_id == org_id).group_by(Step.process_id)
    counts = {}
    for process_id, count in rows:
        counts[process_id] = count
    return counts
