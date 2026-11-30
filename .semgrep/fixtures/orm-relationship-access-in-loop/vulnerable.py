# Fixture: the code the rule orm-relationship-access-in-loop must FIRE on.
#
# `process.steps` is a lazy relationship: reading it on each loop variable issues one SELECT
# per process.

from app.core.db.models.process import Process


def step_counts(session, org_id):
    counts = {}
    for process in session.query(Process).filter(Process.org_id == org_id).all():
        counts[process.id] = len(process.steps)
    return counts
