"""What someone limited to some sites can see and do (S2S-SITES-STAFF): the stock at their own sites.

Their own sign-in settings are in test_staff_site_account.py.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from itertools import combinations
from uuid import UUID, uuid4

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.stock_location import StockLocation
from app.core.db.models.user import User
from app.core.security import staff_site_policy, staff_site_roles
from app.core.security.staff_site_endpoint_registry import ENDPOINT_COVERAGE
from app.core.security.staff_site_scope import ACCOUNT_PAGE, LIMITED_ACCESS, RECORD_PAGE, STOCK_PAGE
from app.core.services.lot_holds import place_hold
from tests.factories import InventoryItemFactory, grant_multi_site
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_staff_site_roles import _person, _role, _sites

PAGE = {"Accept": "text/html"}
OWN_SIGN_IN = ("auth.", "passkeys.", "core.settings")


@pytest.fixture
def switched_on(monkeypatch):
    for module in (staff_site_policy, staff_site_roles):
        monkeypatch.setattr(module, "SELECTED_SITE_ROLES_ACTIVE", True)


@pytest.fixture
def two_sites(org, db):
    """Stock at two sites; the bond store's lots name things only the bond store should know."""
    o, admin = org
    shed, bond = _sites(db, o.id)
    grant_multi_site(db, o.id)
    o.multiple_sites_enabled = True
    db.commit()
    area = StockLocation(org_id=o.id, name="Cool room", site_id=shed.id)
    db.add(area)
    db.flush()
    mine = InventoryItemFactory(
        org_id=o.id,
        site_id=shed.id,
        location_id=area.id,
        name="Juniper",
        supplier="Hill Farm",
        extra_data={"variable_inputs": [{"name": "Secret bond gin"}], "producing_process_name": "Secret recipe"},
    )
    theirs = InventoryItemFactory(org_id=o.id, site_id=bond.id, name="Secret bond gin")
    db.commit()
    yield o, admin, shed, bond, mine, theirs
    db.rollback()
    db.query(LotHold).filter(LotHold.org_id == o.id).delete(synchronize_session=False)
    db.commit()


def _staff(flask_app, admin, *sites, **role):
    made = _role(admin, site_access_mode="selected", site_ids=[str(site.id) for site in sites], **role)
    person, email = _person(admin, made["value"])
    return _login(flask_app, email), person, made


def test_the_release_gate_is_off():
    """Off unless the test site's deploy sets it (tests/test_staff_site_switch.py)."""
    from app.core.security.staff_site_roles import SELECTED_SITE_ROLES_ACTIVE

    assert SELECTED_SITE_ROLES_ACTIVE is False


def test_they_see_the_stock_at_their_site_and_nothing_of_another(two_sites, db, flask_app, switched_on):
    o, admin, shed, bond, mine, theirs = two_sites
    place_hold(db, o.id, mine.id, "Broken seal", None)
    db.commit()
    staff, _, _ = _staff(flask_app, admin, shed)
    body = staff.get("/api/core/inventory").get_json()
    assert [line["id"] for line in body["inventory_items"]] == [str(mine.id)]
    line = body["inventory_items"][0]
    assert line["location_name"] == "Cool room" and line["supplier"] == "Hill Farm"
    assert line["quality_hold"]["reason"] == "Broken seal"
    assert body["total_count"] == 1
    assert "Secret" not in staff.get("/api/core/inventory").get_data(as_text=True)
    # The full list, for someone at every site, has both: the lot really does carry what was left out.
    everything = admin.get("/api/core/inventory").get_data(as_text=True)
    assert str(theirs.id) in everything and "Secret recipe" in everything


@pytest.mark.parametrize("query", ["", "?view=compact", "?limit=1", "?type=raw_material"])
def test_no_form_of_the_list_reaches_another_site(two_sites, flask_app, switched_on, query):
    _o, admin, shed, _bond, mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    body = staff.get("/api/core/inventory" + query).get_json()
    assert [line["id"] for line in body["inventory_items"]] == [str(mine.id)] and body["total_count"] == 1
    assert not body.get("has_more")


def test_asking_for_another_site_returns_nothing(two_sites, flask_app, switched_on):
    _o, admin, shed, bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    for site_id in (bond.id, uuid4()):
        body = staff.get(f"/api/core/inventory?site_id={site_id}").get_json()
        assert body["inventory_items"] == [] and body["total_count"] == 0
    assert staff.get(f"/api/core/inventory?process_id={uuid4()}").status_code == 400


def test_pages_through_only_their_own_lots(two_sites, db, flask_app, switched_on):
    o, admin, shed, bond, mine, _theirs = two_sites
    for site in (bond, shed, bond, shed):
        InventoryItemFactory(org_id=o.id, site_id=site.id, name="Later")
    db.commit()
    staff, _, _ = _staff(flask_app, admin, shed)
    seen, cursor = [], ""
    for _ in range(5):
        body = staff.get("/api/core/inventory?limit=1" + cursor).get_json()
        seen += [line["site_id"] for line in body["inventory_items"]]
        if not body["has_more"]:
            break
        cursor = "&cursor=" + body["next_cursor"]
    assert seen == [str(shed.id)] * 3


def test_a_lot_with_no_site_is_at_nobodys_site(two_sites, db, flask_app, switched_on):
    _o, admin, shed, _bond, mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    db.query(InventoryItem).filter(InventoryItem.id == mine.id).update({"site_id": None}, synchronize_session=False)
    db.commit()
    assert db.query(InventoryItem.site_id).filter(InventoryItem.id == mine.id).scalar() is None
    assert staff.get("/api/core/inventory").get_json()["inventory_items"] == []


def test_the_site_picker_names_only_their_sites(two_sites, flask_app, switched_on):
    _o, admin, shed, bond, _mine, _theirs = two_sites
    everyone = admin.get("/api/core/sites/choices").get_json()
    assert {str(shed.id), str(bond.id)} <= {site["id"] for site in everyone["sites"]}
    staff, _, _ = _staff(flask_app, admin, shed)
    mine = staff.get("/api/core/sites/choices").get_json()
    assert [site["id"] for site in mine["sites"]] == [str(shed.id)]
    assert mine["default_id"] is None and bond.name not in str(mine)


def test_every_page_leads_to_their_stock_and_the_page_offers_nothing_else(two_sites, flask_app, switched_on):
    _o, admin, shed, bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    for path in ("/core/dashboard", "/core", "/core/people", "/core/integrations"):
        assert staff.get(path, headers=PAGE).location == "/core/inventory/view", path
    # A link followed inside the app says where to go in a header instead; a refused request elsewhere doesn't.
    link = staff.get("/core/dashboard", headers={"Accept": "*/*", "HX-Boosted": "true"})
    assert (link.status_code, link.headers.get("HX-Redirect")) == (403, "/core/inventory/view")
    assert "HX-Redirect" not in staff.get("/api/core/executions", headers={"HX-Boosted": "true"}).headers
    # Anything that isn't a page being opened is refused, not answered with a page.
    assert staff.get("/core/people", headers={"Accept": "*/*"}).status_code == 403
    assert staff.get("/api/core/executions", headers=PAGE).status_code == 403
    page = staff.get("/core/inventory/view", headers=PAGE).get_data(as_text=True)
    assert "What is on hand at your sites." in page and bond.name not in page
    for path in ("/core/inventory/live", "/core/notifications", "/core/dashboard"):
        assert f'href="{path}"' not in page, path
        assert f'href="{path}"' in admin.get("/core/inventory/view", headers=PAGE).get_data(as_text=True), path
    assert 'data-can-adjust="true"' in page and 'href="/core/inventory/add/manual"' in page
    assert "live-sync.js" not in page
    looking, _, _ = _staff(flask_app, admin, shed, permissions=["inventory.view"])
    page = looking.get("/core/inventory/view", headers=PAGE).get_data(as_text=True)
    assert 'data-can-adjust="false"' in page and 'href="/core/inventory/add' not in page


def test_the_role_does_nothing_else_whatever_it_grants(two_sites, db, flask_app, switched_on):
    _o, admin, shed, _bond, mine, _theirs = two_sites
    staff, _, role = _staff(flask_app, admin, shed)
    assert "inventory.adjust" in role["permissions"]
    assert "production.design" in role["permissions"]
    assert staff.get("/auth/me").get_json()["user"]["permissions"] == [
        "inventory.adjust",
        "inventory.view",
        "production.record",
        "production.view",
    ]
    before = mine.quantity
    for method, path in (
        ("put", f"/api/core/inventory/{mine.id}"),
        ("get", "/api/core/stock-locations"),
        ("post", "/api/core/stock-locations"),
        ("delete", f"/api/core/inventory/{mine.id}"),
        ("post", "/api/core/inventory/consume-fifo"),
        ("get", "/core/inventory/add"),
        ("get", "/core/inventory/add/csv"),
        ("get", "/core/inventory/add/barcode"),
        ("get", "/api/core/inventory/out-of-stock"),
        ("get", f"/api/core/entities/inventory_item/{mine.id}/story"),
        ("get", "/api/core/executions"),
        ("get", "/api/core/processes"),
        ("post", "/api/core/processes"),
        ("get", "/api/core/inventory/untracked-items"),
        ("get", "/api/core/inventory/expired-materials"),
        ("get", "/api/core/changes"),
        ("put", "/api/core/stocktake-settings"),
        ("get", f"/api/core/stocktakes/{uuid4()}/reconciliation"),
    ):
        response = getattr(staff, method)(path)
        assert response.status_code == 403 and response.get_json()["code"] == "site_scope_not_available", path
    db.expire_all()
    assert db.get(InventoryItem, mine.id).quantity == before


def test_a_role_without_stock_has_its_account_page_and_no_stock(two_sites, flask_app, switched_on):
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed, base_role="sales", permissions=["sales.view"])
    for path in ("/core/dashboard", "/core/inventory/view", "/core/people"):
        followed = staff.get(path, headers=PAGE, follow_redirects=True)  # raises on a loop
        assert followed.status_code == 200 and followed.request.path == "/core/settings", path
    assert staff.get("/api/core/inventory").status_code == 403


def test_with_the_gate_off_even_a_role_set_in_the_database_opens_nothing(two_sites, db, flask_app):
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    role = _role(admin, site_access_mode="selected", site_ids=[str(shed.id)])
    person, email = _person(admin, "member")
    db.query(User).filter(User.id == UUID(person["id"])).update(
        {User.custom_role_id: UUID(role["id"])}, synchronize_session=False
    )
    db.commit()
    staff = _login(flask_app, email)
    for path, value in ENDPOINT_COVERAGE.items():
        # What test_staff_site_account.py opens is tried there, with the methods and bodies it takes.
        if value == "scoped" and (path[0] == "auth.get_current_user" or not path[0].startswith(OWN_SIGN_IN)):
            url = {
                "auth.get_current_user": "/auth/me",
                "compliant.compliant_api.capture_context": "/api/compliant/capture-context",
                "core.adjust_inventory_item_quantity": f"/api/core/inventory/{uuid4()}/adjust",
                "core.complete_step": f"/api/core/executions/{uuid4()}/steps/{uuid4()}/complete",
                "core.create_execution": "/api/core/executions",
                "core.create_inventory_item": "/api/core/inventory",
                "core.evidence_config": "/api/core/evidence/config",
                "core.evidence_delete": f"/api/core/evidence/{uuid4()}",
                "core.evidence_download": f"/api/core/evidence/{uuid4()}/download",
                "core.evidence_list": f"/api/core/evidence/list?execution_id={uuid4()}",
                "core.evidence_upload": "/api/core/evidence/upload",
                "core.flows_batches_start": f"/core/flows/batches/start?id={uuid4()}",
                "core.get_execution": f"/api/core/executions/{uuid4()}",
                "core.get_execution_with_process": f"/api/core/executions/{uuid4()}/with-process",
                "core.get_process": f"/api/core/processes/{uuid4()}",
                "core.inventory_add_manual": "/core/inventory/add/manual",
                "core.inventory_view": "/core/inventory/view",
                "core.list_inventory": "/api/core/inventory",
                "core.process_docs_download": f"/api/core/process-docs/{uuid4()}/download",
                "core.process_docs_list": f"/api/core/process-docs/{uuid4()}",
                "record_step.get_record_options": "/api/core/record-options",
                "record_step.get_site_lots": "/api/core/record-options/lots",
                "record_step.record_page": "/core/record",
                "serve_ui_shared": "/ui/shared/page-init.js",
                "site_transfers.detail": f"/api/core/site-transfers/{uuid4()}",
                "site_transfers.dispatch": "/api/core/site-transfers",
                "site_transfers.docket": f"/core/site-transfers/{uuid4()}/docket",
                "site_transfers.list_transfers": "/api/core/site-transfers",
                "site_transfers.options": "/api/core/site-transfers/options",
                "site_transfers.page": "/core/site-transfers",
                "site_transfers.receive": f"/api/core/site-transfers/{uuid4()}/receipts",
                "sites.site_choices": "/api/core/sites/choices",
                "stocktake.complete_stocktake": f"/api/core/stocktakes/{uuid4()}/complete",
                "stocktake.count_stocktake_line": f"/api/core/stocktakes/{uuid4()}/lines/{uuid4()}",
                "stocktake.create_stocktake": "/api/core/stocktakes",
                "stocktake.get_stock_position": "/api/core/stock-position",
                "stocktake.get_stocktake": f"/api/core/stocktakes/{uuid4()}",
                "stocktake.list_stocktakes": "/api/core/stocktakes",
                "stocktake.resolve_stocktake_line": f"/api/core/stocktakes/{uuid4()}/lines/{uuid4()}/resolve",
                "stocktake.stocktake_page": "/core/stocktake",
                "stock_locations.move_stock": f"/api/core/inventory/{uuid4()}/move",
            }[path[0]]
            assert staff.open(url, method=path[1], json={}).status_code == 403, url


def test_switching_it_on_lets_an_admin_give_someone_the_role(two_sites, flask_app, switched_on):
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    role = _role(admin, site_access_mode="selected", site_ids=[str(shed.id)])
    assert role["assignable"] is True
    assert _person(admin, role["value"])[0]["id"]


def test_everyone_else_keeps_their_permissions(two_sites, flask_app, switched_on):
    _o, admin, _shed, _bond, _mine, _theirs = two_sites
    _person_, email = _person(admin, "member")
    staff = _login(flask_app, email)
    assert "inventory.adjust" in staff.get("/auth/me").get_json()["user"]["permissions"]
    assert staff.get("/core/dashboard", headers=PAGE).status_code == 200


@pytest.mark.parametrize(
    "held", [c for n in range(1, 5) for c in combinations(sorted(LIMITED_ACCESS), n)], ids=", ".join
)
def test_a_limited_role_opens_what_the_role_editor_says(two_sites, flask_app, switched_on, held):
    """Codex on !1099: with "adjust stock" but not "see stock", the editor promised counts and transfers."""
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed, base_role="member", permissions=list(held))
    works = {key for key in held if LIMITED_ACCESS[key]["opens"] and LIMITED_ACCESS[key]["needs"] in (None, *held)}
    landed = staff.get("/core/dashboard", headers=PAGE, follow_redirects=True).request.path
    stock, record = "inventory.view" in works, "production.record" in works
    assert landed == (STOCK_PAGE if stock else RECORD_PAGE if record else ACCOUNT_PAGE)
    for path in (STOCK_PAGE, "/core/stocktake", "/core/site-transfers"):
        assert (staff.get(path, headers=PAGE).status_code == 200) is stock, path
    if record:
        assert staff.get(RECORD_PAGE, headers=PAGE).status_code == 200
    if "inventory.adjust" in works:
        assert staff.get("/core/inventory/add/manual", headers=PAGE).status_code == 200
