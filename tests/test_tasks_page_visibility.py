"""TASKS-PAGE-SALES-TASKS-BY-ROLE: the Tasks page lists Sales tasks without their details.

``GET /api/core/tasks`` is open to everyone who can see production and used to send the title and notes of
every Sales task. The page searches, filters and counts what this reply holds, so what is left out here can't
be found there.
"""

import json
from datetime import date, timedelta
from uuid import uuid4

import pytest

from app.core.db.models.core_task import CoreTask
from app.core.db.models.org_role import OrgRole
from app.core.db.models.user import User, UserRole
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.core.utils.time import utc_now
from app.features.activity_log.services.event_visibility import Viewer
from app.features.crm.models.crm_task import CRMTask
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.services.task_visibility import marked
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory

CUSTOMER = "Harbour Bottle Store"
TITLE = f"Call {CUSTOMER} about INV-0042"
NOTES = "Mere wants 10% off the next pallet"
SECRETS = (CUSTOMER, "INV-0042", NOTES, "/crm/")
CORE_TASK = "Clean the still"

SEES_SALES = ("admin", "member", "auditor", "custom_with_sales")
NO_SALES = ("production", "compliance", "custom_without_sales")
CUSTOM = {
    "custom_with_sales": ["production.view", "sales.view"],
    "custom_without_sales": ["production.view", "inventory.view"],
}


@pytest.fixture
def world(db):
    """One org with a person per role, and Sales tasks: unassigned, archived and one of production's own."""
    org_id = OrganisationFactory().id
    db.commit()
    repo, people = UserRepository(db), {}
    for name in ("admin", "member", "auditor", "production", "compliance", "sales", *CUSTOM):
        user = repo.create_user(
            org_id=org_id,
            email=f"tasks-{name}-{uuid4().hex[:8]}@example.test",
            password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
            role=UserRole.MEMBER if name in CUSTOM else UserRole(name),
        )
        if name in CUSTOM:
            role = OrgRole(org_id=org_id, name=name, base_role="member", permissions=CUSTOM[name])
            db.add(role)
            db.flush()
            user.custom_role_id = role.id
        people[name] = (user.id, user.email)
    contact = XeroContact(org_id=org_id, xero_contact_id=uuid4().hex, name=CUSTOMER)
    db.add(contact)
    db.flush()
    late = date.today() - timedelta(days=3)
    details = {"org_id": org_id, "title": TITLE, "description": NOTES, "contact_id": contact.id, "due_date": late}
    long_ago = utc_now() - timedelta(days=400)
    sales = CRMTask(**details, priority="high", task_type="call", assigned_to_user_id=people["sales"][0])
    archived = CRMTask(**details, status="completed", completed_at=long_ago)
    core = CoreTask(org_id=org_id, title=CORE_TASK, description="With citric acid", due_date=late)
    db.add_all([sales, archived, core])
    db.commit()

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    def client_for(name):
        client = flask_app.test_client()
        client.environ_base["wsgi.url_scheme"] = "https"
        client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        response = client.post("/auth/login", json={"email": people[name][1], "password": DEFAULT_TEST_PASSWORD})
        assert response.status_code == 200, response.get_json()
        return client

    with flask_app.app_context():
        yield {"client": client_for, "people": people, "org_id": org_id, "sales": sales.id, "late": late}


def _tasks(client, query="") -> list[dict]:
    response = client.get("/api/core/tasks" + query)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["tasks"]


@pytest.mark.parametrize("name", NO_SALES)
@pytest.mark.parametrize("query", ["", "?source=crm", "?status=pending", "?archive=archived"])
def test_without_sales_access_no_reply_holds_a_sales_task_detail(world, name, query):
    rows = _tasks(world["client"](name), query)
    assert [row["title"] for row in rows if row["source"] == "crm"] == ["A sales task"]
    assert [secret for secret in SECRETS if secret in json.dumps(rows)] == []


@pytest.mark.parametrize("name", NO_SALES)
def test_without_sales_access_you_see_that_it_exists_whose_it_is_and_when_it_is_due(world, name):
    rows = {row["source"]: row for row in _tasks(world["client"](name))}
    task = rows["crm"]
    assert task["due_date"] == world["late"].isoformat()
    assert task["assigned_to_user_id"] == str(world["people"]["sales"][0])
    assert task["assigned_to_name"]
    assert (task["status"], task["priority"], task["editable"]) == ("pending", "high", False)
    assert (task["description"], task["href"]) == (None, None)
    assert "restricted" not in task and "task_type" not in task
    # Production's own tasks are as before.
    assert (rows["core"]["title"], rows["core"]["description"]) == (CORE_TASK, "With citric acid")


@pytest.mark.parametrize("name", SEES_SALES)
def test_with_sales_access_nothing_changes(world, name):
    (task,) = _tasks(world["client"](name), "?source=crm")
    assert (task["title"], task["description"]) == (TITLE, NOTES)
    assert task["href"] == f"/crm/tasks?task_id={world['sales']}"
    assert task["task_type"] == "call"
    assert "restricted" not in task


def test_the_sales_role_still_has_no_tasks_page(world):
    assert world["client"]("sales").get("/api/core/tasks").status_code == 403


def _assign(world, name):
    """As Sales does it: the assignee can be anyone active in the business."""
    response = world["client"]("admin").put(
        f"/api/crm/tasks/{world['sales']}", json={"assigned_to_user_id": str(world["people"][name][0])}
    )
    assert response.status_code == 200, response.get_json()


@pytest.mark.parametrize("name", ["production", "compliance"])
def test_the_person_a_sales_task_is_assigned_to_can_read_it(world, name):
    _assign(world, name)
    client = world["client"](name)
    (task,) = _tasks(client, "?source=crm")
    assert (task["title"], task["description"], task["href"]) == (TITLE, NOTES, None)
    # Only that person: the other restricted role still reads that it exists.
    other = "compliance" if name == "production" else "production"
    assert [row["title"] for row in _tasks(world["client"](other), "?source=crm")] == ["A sales task"]
    # Their notification names it too, though the findings are cached for the whole business.
    for who, title in ((other, "A sales task"), (name, TITLE)):
        findings = world["client"](who).get("/api/core/system-findings").get_json()["findings"]
        overdue = next(f["data"] for f in findings if f["check_id"] == "tasks_due")["overdue_tasks"]
        assert [(t["title"], t["href"]) for t in overdue if t["source"] == "crm"] == [(title, None)]


def test_losing_the_assignment_or_sales_access_hides_it_again(world, db):
    _assign(world, "production")
    client, admin = world["client"]("production"), world["client"]("member")
    assert _tasks(client, "?source=crm")[0]["title"] == TITLE
    _assign(world, "sales")
    assert _tasks(client, "?source=crm")[0]["title"] == "A sales task"

    assert _tasks(admin, "?source=crm")[0]["title"] == TITLE
    db.get(User, world["people"]["member"][0]).role = UserRole.PRODUCTION
    db.commit()
    assert _tasks(admin, "?source=crm")[0]["title"] == "A sales task"


@pytest.mark.parametrize("assigned", [False, True], ids=["not-theirs", "theirs"])
def test_no_other_task_route_reads_or_changes_a_sales_task_without_sales_access(world, db, assigned):
    if assigned:
        _assign(world, "production")
    client, task = world["client"]("production"), world["sales"]
    replies = {
        "core edit": client.put(f"/api/core/tasks/{task}", json={"status": "completed"}),
        "core delete": client.delete(f"/api/core/tasks/{task}"),
        "core move": client.put(f"/api/core/tasks/{task}/lane", json={"lane_id": None}),
        "sales list": client.get("/api/crm/tasks"),
        "sales read": client.get(f"/api/crm/tasks/{task}"),
        "sales edit": client.put(f"/api/crm/tasks/{task}", json={"status": "completed"}),
        "sales delete": client.delete(f"/api/crm/tasks/{task}"),
    }
    codes = {name: reply.status_code for name, reply in replies.items()}
    assert codes == {name: 404 if name.startswith("core") else 403 for name in replies}
    assert not [n for n, r in replies.items() for secret in SECRETS[:3] if secret in r.get_data(as_text=True)]
    db.expire_all()
    assert db.get(CRMTask, task).status == "pending"


def test_a_field_added_to_a_task_later_stays_hidden():
    from app.core.backend.tasks import tasks_for_viewer

    me = uuid4()
    row = {
        "id": "1", "source": "crm", "source_label": "CRM", "title": TITLE, "description": NOTES, "due_date": None,
        "status": "pending", "priority": "low", "assigned_to_user_id": str(me), "assigned_to_name": "Sam",
        "editable": False, "archived": False, "href": "/crm/tasks?task_id=1", "contact_name": CUSTOMER,
    }  # fmt: skip
    assert "contact_name" in tasks_for_viewer([row], Viewer(sales=True))[0]
    for viewer in (Viewer(), Viewer(user_id=uuid4()), Viewer(user_id=me)):
        assert "contact_name" not in tasks_for_viewer([row], viewer)[0]
    # Nobody assigned and no known reader is not a match.
    unassigned = {**row, "assigned_to_user_id": None}
    assert tasks_for_viewer([unassigned], Viewer())[0]["title"] == "A sales task"
    assert marked({"source": "core", "title": CORE_TASK}) == {"source": "core", "title": CORE_TASK}
