"""SCOUT-20261224: activity history shows each person only what their role may read.

Production and Compliance roles promise "No sales or revenue", and nobody but an Admin manages people, yet
every read of ``entity_events`` handed all of them the customer and invoice on each sale and every
colleague's sign-in email and IP address. The reads under test: the activity feed, a stock item's story and
summary, the historical (``as_of``) trace and Home's recent activity.

The sale is made by the real Xero sync and the sign-ins by the real login route, so the events have the
shapes the app writes.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core.backend.event_writer import EventWriter
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.user import UserRole
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.features.activity_log.services.event_visibility import Viewer, redacted, visible_to
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.services import sales_returns
from app.features.dashboard.services.home_activity import home_activity
from tests.cache_support import be_cache, valkey_uri  # noqa: F401  (fixtures)
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory
from tests.sales_xero_helpers import ScriptedXero, remote_contact, remote_invoice, remote_line, sync
from tests.test_xero_void_after_return import _batches

CUSTOMER = "Harbour Bottle Store"
INVOICE = "INV-0042"
ADMIN_IP = "203.0.113.77"

ROLES = (UserRole.ADMIN, UserRole.MEMBER, UserRole.PRODUCTION, UserRole.COMPLIANCE, UserRole.AUDITOR, UserRole.SALES)
# Sales has no production.view, so the access policy already refuses it the three activity-log routes.
ACTIVITY_ROLES = tuple(r for r in ROLES if r != UserRole.SALES)
NO_SALES = (UserRole.PRODUCTION, UserRole.COMPLIANCE)


@pytest.fixture
def world(db, monkeypatch):
    """One org with a user per role, one synced sale of 3 from one batch, and a return of 1 of them."""
    org_id = OrganisationFactory().id
    db.commit()
    repo = UserRepository(db)
    users = {}
    for number, role in enumerate(ROLES, start=1):
        user = repo.create_user(
            org_id=org_id,
            email=f"vis-{role.value}-{uuid4().hex[:8]}@example.test",
            password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
            role=role,
        )
        db.commit()
        ip = ADMIN_IP if role == UserRole.ADMIN else f"198.51.100.{number}"
        users[role] = {"id": user.id, "email": user.email, "ip": ip}

    (lot_id,) = _batches(db, org_id, 10)
    xero = ScriptedXero().install(monkeypatch).connect(db, org_id)
    contact = remote_contact(CUSTOMER)
    invoice = remote_invoice(contact, [remote_line("Dry gin", 3)], invoice_number=INVOICE)
    xero.contacts, xero.invoices = [contact], [invoice]
    sync(db, org_id)

    allocation = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org_id).one()
    sales_returns.record_return(
        db,
        org_id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=date.today(),
        allocation_id=allocation.id,
    )
    db.commit()

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    def client_for(role):
        client = flask_app.test_client()
        client.environ_base["wsgi.url_scheme"] = "https"
        client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        client.environ_base["REMOTE_ADDR"] = users[role]["ip"]
        response = client.post("/auth/login", json={"email": users[role]["email"], "password": DEFAULT_TEST_PASSWORD})
        assert response.status_code == 200, response.get_json()
        return client

    with flask_app.app_context():
        clients = {role: client_for(role) for role in ROLES}  # the admin signs in first
        yield {
            "org_id": org_id,
            "users": users,
            "clients": clients,
            "lot_id": lot_id,
            "invoice_id": invoice.invoice_id,
        }


def _ok(response) -> str:
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_data(as_text=True)


def _as_of() -> str:
    return (datetime.now(UTC) + timedelta(minutes=1)).isoformat()


def _trace(client, root_id) -> str:
    return _ok(client.post("/api/core/sourcemap/trace", json={"root_id": str(root_id), "as_of": _as_of()}))


def _reads(world, role) -> dict[str, str]:
    client, lot_id = world["clients"][role], world["lot_id"]
    return {
        "feed": _ok(client.get("/api/core/entities/activity?limit=500")),
        "story": _ok(client.get(f"/api/core/entities/inventory_item/{lot_id}/story")),
        "summary": _ok(client.get(f"/api/core/entities/inventory_item/{lot_id}/summary")),
        "trace": _trace(client, lot_id),
        "home": _ok(client.get("/api/core/dashboard/summary")),
    }


@pytest.mark.parametrize("role", NO_SALES, ids=lambda r: r.value)
def test_roles_without_sales_see_the_stock_movement_but_no_customer_or_invoice(world, role):
    for name, body in _reads(world, role).items():
        for secret in (CUSTOMER, INVOICE, world["invoice_id"], ADMIN_IP, world["users"][UserRole.ADMIN]["email"]):
            assert secret not in body, f"{role.value} read {secret!r} from {name}"
    story = world["clients"][role].get(f"/api/core/entities/inventory_item/{world['lot_id']}/story").get_json()
    summaries = [e["summary"] for e in story["events"]]
    assert any(s.startswith("Sold 3 × Dry gin") for s in summaries), summaries
    assert any(s.startswith("Sale reversed: 1 × ") for s in summaries), summaries


@pytest.mark.parametrize("role", (UserRole.ADMIN, UserRole.MEMBER, UserRole.AUDITOR), ids=lambda r: r.value)
def test_roles_with_sales_still_see_the_customer_and_invoice(world, role):
    for name, body in _reads(world, role).items():
        if name == "summary":  # recent_events carry the sale; the pre-computed summary never did
            assert CUSTOMER in body
            continue
        assert CUSTOMER in body and INVOICE in body, f"{role.value} lost the sale in {name}"


def test_sales_role_still_sees_its_sales_on_home(world):
    home = _ok(world["clients"][UserRole.SALES].get("/api/core/dashboard/summary"))
    assert CUSTOMER in home and INVOICE in home


@pytest.mark.parametrize("role", ACTIVITY_ROLES, ids=lambda r: r.value)
def test_other_peoples_sign_ins_need_users_manage(world, role):
    feed = world["clients"][role].get("/api/core/entities/activity?limit=500").get_json()
    signed_in = {e["entity_id"] for e in feed["events"] if e["event_type"] == "user.login"}
    if role == UserRole.ADMIN:
        assert signed_in == {str(u["id"]) for u in world["users"].values()}
    else:
        assert signed_in == {str(world["users"][role]["id"])}, "own sign-in only"
    assert feed["total"] == len(feed["events"]), "the total counts what was left out"


@pytest.mark.parametrize("role", (UserRole.PRODUCTION, UserRole.COMPLIANCE, UserRole.AUDITOR), ids=lambda r: r.value)
def test_another_persons_account_cannot_be_read_by_its_id(world, role):
    """Ids of colleagues are public to any signed-in user (assignee pickers), so each read by id must refuse."""
    client, admin = world["clients"][role], world["users"][UserRole.ADMIN]
    story = client.get(f"/api/core/entities/user/{admin['id']}/story").get_json()
    assert (story["events"], story["total"]) == ([], 0)
    # The route filters by id only, so naming another entity type must not get round it.
    assert client.get(f"/api/core/entities/inventory_item/{admin['id']}/story").get_json()["events"] == []
    summary = client.get(f"/api/core/entities/user/{admin['id']}/summary").get_json()
    assert (summary["summary"], summary["recent_events"]) == ({}, [])
    trace = _trace(client, admin["id"])
    assert ADMIN_IP not in trace and admin["email"] not in trace


def test_an_admin_still_reads_an_account(world):
    client, admin = world["clients"][UserRole.ADMIN], world["users"][UserRole.ADMIN]
    summary = client.get(f"/api/core/entities/user/{admin['id']}/summary").get_json()
    assert summary["summary"]["login_count"] == 1
    assert ADMIN_IP in _trace(client, admin["id"])


def test_sales_records_are_left_out_without_sales_view(world):
    def types(role):
        feed = world["clients"][role].get("/api/core/entities/activity?limit=500").get_json()
        return {e["event_type"] for e in feed["events"]}

    assert any(t.startswith("crm_") for t in types(UserRole.ADMIN)), "the sync wrote no sales record to hide"
    assert not any(t.startswith("crm_") for t in types(UserRole.PRODUCTION))
    assert "inventory_item.quantity_adjusted" in types(UserRole.PRODUCTION)


def test_recall_steps_name_no_customer_without_sales_view(db, world):
    """The payload shape ``recalls.service._log`` writes."""
    EventWriter(db, world["org_id"]).emit(
        "recall.acknowledged",
        "operational_case",
        uuid4(),
        {"recall_id": str(uuid4()), "contact_id": str(uuid4()), "customer": CUSTOMER, "by": "Robin at the till"},
    )
    db.commit()
    feed = _ok(world["clients"][UserRole.PRODUCTION].get("/api/core/entities/activity?entity_types=operational_case"))
    assert "recall.acknowledged" in feed
    assert CUSTOMER not in feed and "Robin at the till" not in feed
    stored = db.query(EntityEvent).filter(
        EntityEvent.org_id == world["org_id"], EntityEvent.event_type == "recall.acknowledged"
    )
    assert stored.one().payload["customer"] == CUSTOMER, "reading must not rewrite the record"


def test_a_manual_allocation_reference_is_removed():
    """``consume_final_product_lot`` puts the invoice line in ``reference`` and has no ``sale`` block."""
    event = EntityEvent(
        id=uuid4(),
        event_type="inventory_item.quantity_adjusted",
        entity_type="inventory_item",
        payload={"reason": "sales_manual_allocation", "reference": "xero:abc:line-1", "quantity_after": "7"},
    )
    assert redacted(event, Viewer()).payload == {"reason": "sales_manual_allocation", "quantity_after": "7"}
    assert redacted(event, Viewer(sales=True)) is event


def test_home_keeps_account_changes_to_people_managers(db, world):
    admin = world["users"][UserRole.ADMIN]
    EventWriter(db, world["org_id"]).emit(
        "user.2fa_disabled", "user", admin["id"], {}, actor_id=admin["id"], actor_label=admin["email"]
    )
    db.commit()

    def home_types(role):
        body = world["clients"][role].get("/api/core/dashboard/summary").get_json()
        return {e["event_type"] for e in body["audit_log"]["week"]["items"]}

    assert "user.2fa_disabled" in home_types(UserRole.ADMIN)
    assert "user.2fa_disabled" not in home_types(UserRole.MEMBER)


def test_home_cache_never_serves_one_readers_log_to_another(db, world, be_cache):  # noqa: F811
    today = datetime.now(ZoneInfo("Pacific/Auckland")).date()
    org_id = world["org_id"]
    stock = {"production": True, "inventory": True}
    everything = str(home_activity(db, org_id, today=today, sales=True, people=True, **stock))
    restricted = str(home_activity(db, org_id, today=today, **stock))
    assert CUSTOMER in everything
    assert CUSTOMER not in restricted and INVOICE not in restricted
    assert "Dry gin" in restricted and "Dry gin" not in str(home_activity(db, org_id, today=today))
    assert str(home_activity(db, org_id, today=today, **stock)) == restricted
    assert str(home_activity(db, org_id, today=today, sales=True, people=True, **stock)) == everything


def _emit(db, world, event_type, entity_type, payload):
    EventWriter(db, world["org_id"]).emit(event_type, entity_type, uuid4(), payload)


def _home_items(client):
    return client.get("/api/core/dashboard/summary").get_json()["audit_log"]["week"]["items"]


@pytest.mark.parametrize("role", ROLES, ids=lambda r: r.value)
def test_home_still_shows_everyone_what_was_sold(world, role):
    summaries = [item["summary"] for item in _home_items(world["clients"][role])]
    (sold,) = [text for text in summaries if text.startswith("Sold 3 × Dry gin")]
    named = role not in NO_SALES
    assert (CUSTOMER in sold, INVOICE in sold) == (named, named)


def test_a_sale_grouped_under_its_sync_is_listed_on_its_own_without_sales_view(db, world):
    """Home folds a sync's sales into the sync's entry, a sales record. The stock must not vanish with it."""
    job, context = str(uuid4()), {"product_name": "Split gin", "quantity_sold": "5", "customer_name": CUSTOMER}
    for batch, taken in ((1, "2"), (2, "3")):
        sale = {**context, "batch_number": batch, "quantity_from_batch": taken, "action": "sale"}
        payload = {"reason": "sales_fifo_consumption", "reference": "xero:a:1", "sync_job_id": job, "sale": sale}
        _emit(db, world, "inventory_item.quantity_adjusted", "inventory_item", payload)
    _emit(db, world, "crm_xero.sync_completed", "xero_sync_job", {"sync_job_id": job})
    db.commit()

    def lines(role):
        items = _home_items(world["clients"][role])
        return sorted(t for item in items for t in item.get("details", [item["summary"]]) if "Split gin" in t)

    assert lines(UserRole.PRODUCTION) == [
        "Sold 2 × Split gin (batch 1) · 5 total",
        "Sold 3 × Split gin (batch 2) · 5 total",
    ]
    assert lines(UserRole.ADMIN) == [f"Sold 5 × Split gin (batch 1 (2), batch 2 (3)), {CUSTOMER}"]


RECIPE = "Secret botanical"


def test_sales_reads_no_recipe_or_batch_step_on_home(db, world):
    """Sales' role promises "No recipes or production", and Home is the one activity screen it can open."""
    _emit(db, world, "process.step_added", "process", {"step": {"name": RECIPE}})
    _emit(db, world, "execution.created", "execution", {"process_name": RECIPE})
    _emit(db, world, "core_task.created", "core_task", {"title": RECIPE})
    consumed = {"name": RECIPE, "quantity_consumed": "2", "unit": "kg", "step_name": RECIPE}
    _emit(db, world, "inventory_item.consumed", "inventory_item", consumed)
    _emit(db, world, "inventory_item.created", "inventory_item", {"name": "Bought bottles", "quantity": "5"})
    db.commit()
    for role in ROLES:
        types = {item["event_type"] for item in _home_items(world["clients"][role])}
        hidden = {"process.step_added", "execution.created", "core_task.created", "inventory_item.consumed"}
        assert types & hidden == (set() if role == UserRole.SALES else hidden), role
        assert "inventory_item.created" in types, role


@pytest.mark.parametrize(
    ("answers", "readable"),
    [
        ({}, set()),
        ({"inventory": True}, {"inventory_item.created", "supplier.updated", "site_transfer.received"}),
        ({"sales": True}, {"crm_contact.created", "tasting.planned", "contract.order_created"}),
        (
            {"production": True},
            {
                *("process.updated", "process_templates.catalog_viewed", "execution.created", "core_task.created"),
                *("operational_case.created", "contract.order_created"),
            },
        ),
        ({"production": True, "inventory": True}, None),  # and what a batch used and made, which needs both
        ({"people": True}, {"user.role_changed"}),
    ],
    ids=("nothing", "inventory", "sales", "production", "production+inventory", "people"),
)
def test_each_kind_of_event_needs_its_own_pages_permission(db, answers, readable):
    """Custom roles can hold any mix, so each answer is checked on its own."""
    kinds = [
        *("crm_contact.created", "tasting.planned", "contract.order_created", "supplier.updated"),
        *("site_transfer.received", "inventory_item.created", "inventory_item.consumed", "inventory_item.produced"),
        *("process.updated", "process_templates.catalog_viewed", "execution.created", "core_task.created"),
        *("operational_case.created", "user.role_changed"),
    ]
    org_id = OrganisationFactory().id
    for kind in kinds:
        EventWriter(db, org_id).emit(kind, kind.split(".")[0], uuid4(), {})
    db.commit()
    query = db.query(EntityEvent.event_type).filter(EntityEvent.org_id == org_id, *visible_to(Viewer(**answers)))
    if readable is None:
        readable = {k for k in kinds if not k.startswith(("crm_", "tasting.", "user."))}
    assert {row[0] for row in query} == readable


def test_a_custom_role_reads_stock_history_only_with_stock_permission(db, world):
    """A Production-based custom role without inventory.view keeps the feed and loses the stock in it."""
    from app.core.db.models.org_role import OrgRole
    from app.core.db.models.user import User

    user_id = world["users"][UserRole.PRODUCTION]["id"]
    role = OrgRole(org_id=world["org_id"], name="Floor", base_role="production", permissions=["production.view"])
    db.add(role)
    db.flush()
    db.get(User, user_id).custom_role_id = role.id
    db.commit()
    client, lot = world["clients"][UserRole.PRODUCTION], world["lot_id"]
    entry = {"timestamp_utc": "2025-01-01T00:00:00+00:00", "operator_name": "Ana", "quantity_added": "4"}
    item = db.get(InventoryItem, lot)
    item.extra_data = {**(item.extra_data or {}), "inventory_audit_history": [entry]}  # history from before events
    db.commit()
    assert "Ana" in _ok(world["clients"][UserRole.ADMIN].get(f"/api/core/entities/inventory_item/{lot}/story"))
    assert client.get(f"/api/core/entities/inventory_item/{lot}/story").get_json()["events"] == []
    summary = client.get(f"/api/core/entities/inventory_item/{lot}/summary").get_json()
    assert (summary["summary"], summary["recent_events"]) == ({}, [])


def test_the_historical_trace_still_shows_sales_the_batches_behind_a_lot(world):
    """The sourcemap is open to Sales and shows production steps; only what Home shows changes for them."""
    body = _trace(world["clients"][UserRole.SALES], world["lot_id"])
    assert CUSTOMER in body and "inventory_item.quantity_adjusted" in body
