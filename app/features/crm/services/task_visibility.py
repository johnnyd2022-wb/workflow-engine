"""What someone without sales access reads of a Sales task.

The Tasks page and the due-task notifications are open to people who can't open Sales. They see that a sales
task exists, who has it and when it is due. The person it is assigned to also reads its title and
description, because they have to do it. Neither gets a link: the Sales task board is a page they can't open.

Allowlists: a field added to a task later stays hidden until it is added here.
"""

from __future__ import annotations

from typing import Any

HIDDEN_TITLE = "A sales task"
_SHOWN = (
    "id",
    "source",
    "source_label",
    "due_date",
    "status",
    "priority",
    "assigned_to_user_id",
    "assigned_to_name",
    "editable",
    "archived",
)
_SHOWN_TO_ASSIGNEE = (*_SHOWN, "title", "description")


def marked(task: dict[str, Any]) -> dict[str, Any]:
    """``task`` with the marker ``finding_visibility.for_viewer`` reads. Production's own tasks are open."""
    if task["source"] != "crm":
        return task
    marker = {
        "needs": "sales",
        "show": {**{key: task[key] for key in _SHOWN}, "title": HIDDEN_TITLE, "description": None, "href": None},
    }
    if task["assigned_to_user_id"]:
        own = {**{key: task[key] for key in _SHOWN_TO_ASSIGNEE}, "href": None}
        marker["own"] = {"user_id": task["assigned_to_user_id"], "show": own}
    return {**task, "restricted": marker}
