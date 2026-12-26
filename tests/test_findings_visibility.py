"""FINDINGS-SALE-INVOICE-NUMBER-BY-ROLE: notifications say what needs doing without sales details.

`/api/core/system-findings` feeds the bell, the Notifications page and the Production overview. It is open to
every role and part of it is cached for the whole business, so a Production user read the invoice number of
each sale waiting for a batch match and the title and notes of every Sales task.
"""

import json
from datetime import date, timedelta
from uuid import uuid4

import pytest

from app.core.db.models.core_task import CoreTask
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import UserRole
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.features.activity_log.services.event_visibility import Viewer
from app.features.compliance_checks.finding_visibility import for_viewer
from app.features.crm.models.crm_task import CRMTask
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory
from tests.sales_xero_helpers import ScriptedXero, remote_contact, remote_invoice, remote_line, sync

CUSTOMER = "Harbour Bottle Store"
INVOICES = ("INV-0042", "INV-0043")
SALES_TASK = f"Call {CUSTOMER} about INV-0042"
SALES_NOTES = "Mere wants 10% off the next pallet"
CORE_TASK = "Clean the still"

ROLES = (UserRole.ADMIN, UserRole.MEMBER, UserRole.PRODUCTION, UserRole.COMPLIANCE, UserRole.AUDITOR, UserRole.SALES)
NO_SALES = (UserRole.PRODUCTION, UserRole.COMPLIANCE)
SEES_SALES = tuple(role for role in ROLES if role not in NO_SALES)


@pytest.fixture
def world(db, monkeypatch):
    """One org with a user per role, two synced sales nothing matches, and overdue and due-soon tasks."""
    org_id = OrganisationFactory().id
    db.commit()
    repo = UserRepository(db)
    emails = {}
    for role in ROLES:
        emails[role] = f"find-{role.value}-{uuid4().hex[:8]}@example.test"
        repo.create_user(
            org_id=org_id,
            email=emails[role],
            password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
            role=role,
        )
    db.get(Organisation, org_id).go_live_date = date.today() - timedelta(days=30)
    today = date.today()
    db.add_all(
        [
            CRMTask(org_id=org_id, title=SALES_TASK, description=SALES_NOTES, due_date=today - timedelta(days=3)),
            CRMTask(org_id=org_id, title=SALES_TASK, description=SALES_NOTES, due_date=today + timedelta(days=1)),
            CoreTask(org_id=org_id, title=CORE_TASK, due_date=today - timedelta(days=3)),
        ]
    )
    db.commit()

    xero = ScriptedXero().install(monkeypatch).connect(db, org_id)
    contact = remote_contact(CUSTOMER)
    invoices = [remote_invoice(contact, [remote_line("Dry gin", 3)], invoice_number=number) for number in INVOICES]
    xero.contacts, xero.invoices = [contact], invoices
    sync(db, org_id)

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    def client_for(role):
        client = flask_app.test_client()
        client.environ_base["wsgi.url_scheme"] = "https"
        client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        response = client.post("/auth/login", json={"email": emails[role], "password": DEFAULT_TEST_PASSWORD})
        assert response.status_code == 200, response.get_json()
        return client

    with flask_app.app_context():
        yield {
            "clients": {role: client_for(role) for role in ROLES},
            "secrets": (CUSTOMER, SALES_NOTES, *INVOICES, *(str(i.invoice_id) for i in invoices)),
        }


def _findings(world, role) -> dict:
    response = world["clients"][role].get("/api/core/system-findings")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _data(payload, check_id) -> dict:
    return next(f["data"] for f in payload["findings"] if f["check_id"] == check_id)


def _sales_alerts(payload) -> list[dict]:
    return [a for a in _data(payload, "inventory.stock_integrity")["system_alerts"] if a["area"] == "Sales"]


@pytest.mark.parametrize("role", NO_SALES, ids=lambda r: r.value)
@pytest.mark.parametrize("first_reader", [UserRole.ADMIN, None], ids=["cached-by-admin", "computed-by-them"])
def test_without_sales_access_no_reply_names_a_sale(world, role, first_reader):
    if first_reader:
        _findings(world, first_reader)
    client = world["clients"][role]
    replies = {"findings": json.dumps(_findings(world, role))}
    for name, path in (
        ("home", "/api/core/dashboard/summary"),
        ("needs attention", "/api/core/attention"),
        ("inventory", "/api/core/inventory"),
    ):
        response = client.get(path)
        assert response.status_code == 200, (name, response.get_data(as_text=True))
        replies[name] = response.get_data(as_text=True)
    leaks = [(name, secret) for name, text in replies.items() for secret in world["secrets"] if secret in text]
    assert leaks == []


@pytest.mark.parametrize("role", NO_SALES, ids=lambda r: r.value)
def test_without_sales_access_you_still_learn_that_sales_work_is_waiting(world, role):
    payload = _findings(world, role)
    (alert,) = _sales_alerts(payload)
    assert alert["title"] == "2 sales need a batch match"
    assert alert["description"] == "Unmapped item. Someone with sales access can match or correct them."
    assert "href" not in alert

    tasks = _data(payload, "tasks_due")
    late_sales = [t for t in tasks["overdue_tasks"] if t["source"] == "crm"]
    assert [(t["title"], t["href"], t["due_date"]) for t in late_sales] == [
        ("A sales task", None, (date.today() - timedelta(days=3)).isoformat())
    ]
    assert [t["title"] for t in tasks["due_soon_tasks"]] == ["A sales task"]
    assert [t["title"] for t in tasks["overdue_tasks"] if t["source"] == "core"] == [CORE_TASK]


@pytest.mark.parametrize("role", SEES_SALES, ids=lambda r: r.value)
def test_with_sales_access_nothing_changes(world, role):
    _findings(world, UserRole.PRODUCTION)  # a restricted reader first must not change what others get
    payload = _findings(world, role)
    alerts = _sales_alerts(payload)
    assert {a["title"] for a in alerts} == {f"Sale {number} needs a batch match" for number in INVOICES}
    assert {a["href"] for a in alerts} == {"/crm/matching"}
    overdue = _data(payload, "tasks_due")["overdue_tasks"]
    assert {t["title"] for t in overdue} == {SALES_TASK, CORE_TASK}


def test_the_bell_and_health_are_the_same_for_every_role(world):
    """The bell counts findings and the health line counts issues: neither drops for a restricted reader."""
    seen = {}
    for role in ROLES:
        payload = _findings(world, role)
        assert "restricted" not in json.dumps(payload)
        seen[role] = ([(f["check_id"], f["text"]) for f in payload["findings"]], payload["system_status"])
    assert all(value == seen[UserRole.ADMIN] for value in seen.values())


def test_a_marked_entry_is_replaced_whole_and_the_original_is_kept():
    show = {"id": "group", "title": "2 sales"}
    entries = [
        {"id": n, "title": f"INV-{n}", "new_field": "INV", "restricted": {"needs": "sales", "show": show}}
        for n in (1, 2)
    ]
    source = {"system_alerts": [*entries, {"id": 3, "title": "Stock"}]}
    before = json.dumps(source)
    assert for_viewer(source, Viewer()) == {"system_alerts": [show, {"id": 3, "title": "Stock"}]}
    assert for_viewer(source, Viewer(sales=True)) == {
        "system_alerts": [
            {"id": 1, "title": "INV-1", "new_field": "INV"},
            {"id": 2, "title": "INV-2", "new_field": "INV"},
            {"id": 3, "title": "Stock"},
        ]
    }
    assert json.dumps(source) == before
