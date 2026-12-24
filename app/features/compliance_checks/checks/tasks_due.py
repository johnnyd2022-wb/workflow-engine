"""Surface due Core and CRM work in notifications and overdue system findings."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.backend.tasks import task_due_summary
from app.features.compliance_checks.routes.corechecks import CheckResult

CHECK_ID = "tasks_due"

# What someone without sales access reads of a Sales task: that it is due, when, and whose it is.
_SALES_TASK_FIELDS = ("id", "source", "due_date", "status", "priority", "assigned_to_name")


def _marked(task: dict) -> dict:
    if task["source"] != "crm":
        return task
    show = {key: task[key] for key in _SALES_TASK_FIELDS}
    # href None: the Sales task board is a page they can't open.
    return {**task, "restricted": {"needs": "sales", "show": {**show, "title": "A sales task", "href": None}}}


def run_tasks_due_check(org_id: UUID, session: Session) -> CheckResult:
    summary = task_due_summary(session, org_id)
    overdue = summary["overdue_tasks"]
    due_soon = summary["due_soon_tasks"]
    message = None
    if overdue:
        message = f"{len(overdue)} task(s) are overdue."
    elif due_soon:
        message = f"{len(due_soon)} task(s) are due soon."
    return CheckResult(
        check_id=CHECK_ID,
        # Due-soon work is a notification. Only overdue work changes system health.
        flagged=bool(overdue),
        message=message,
        data={
            **summary,
            "overdue_tasks": [_marked(t) for t in overdue],
            "due_soon_tasks": [_marked(t) for t in due_soon],
        },
    )
