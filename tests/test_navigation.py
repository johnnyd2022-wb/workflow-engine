"""The four-tab sidebar and the shared section sub-nav (docs/ux-overhaul-plan.md 2.1, 2.2)."""

import re
from uuid import uuid4

import pytest

from app.core.db.models.organisation import Organisation
from app.core.db.models.user import UserRole
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.ui.navigation import resolve
from app.ui.page_registry import PAGES, SECTION_LABELS, SECTION_TABS
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/core/dashboard", ("dashboard", None)),
        ("/core", ("production", "overview")),
        ("/core/planner/board", ("production", "planner")),
        ("/core/contracts/4b1d0000-0000-0000-0000-000000000000", ("production", "contracts")),
        ("/core/contracts/4b1d0000-0000-0000-0000-000000000000/portal-sharing", ("production", "contracts")),
        ("/core/cases/abc", ("production", "overview")),
        ("/core/flows/batches/start", ("production", "workflows")),
        ("/crm/customers/123", ("sales", "customers")),
        ("/compliant/nz-alcohol/np3-audit/check/recall-policy", ("compliance", "np3")),
        ("/compliant/nz-alcohol/food-safety", ("compliance", "np3")),
        ("/compliant/nz-alcohol/evidence", ("compliance", "customs")),
        ("/core/people", ("settings", "people")),
        ("/elsewhere", (None, None)),
    ],
)
def test_resolve_finds_the_page_or_its_nearest_registered_ancestor(path, expected):
    assert resolve(path) == expected


def test_every_registered_tab_belongs_to_a_registered_page_in_its_section():
    by_path = {page.path: page for page in PAGES}
    for section, tabs in SECTION_TABS.items():
        for tab in tabs:
            page = by_path.get(tab.path)
            assert page is not None, f"{section}/{tab.key}: {tab.path} is not in the registry"
            assert (page.section, page.tab) == (section, tab.key), f"{tab.path} is filed under another tab"


def _client(flask_app, db, role, subscribed=True):  # noqa: F811
    org = OrganisationFactory()
    email = f"nav-{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org.id,
        email=email,
        password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
        role=role,
        is_active=True,
    )
    if subscribed:
        FeatureSubscriptionRepository(db).grant(org.id, "compliant")
    db.commit()
    client = flask_app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    assert client.post("/auth/login", json={"email": email, "password": DEFAULT_TEST_PASSWORD}).status_code == 200
    return org, client


def _sidebar_labels(html: str) -> list[str]:
    return re.findall(r'<span class="nav-link-text">([^<]+)</span>', html)


def _tabs(html: str) -> list[tuple[str, bool]]:
    return [
        (key, 'aria-selected="true"' in attrs)
        for key, attrs in re.findall(r'data-section-tab="([a-z0-9-]+)"([^>]*)>', html)
        if " hidden" not in attrs
    ]


def test_admin_sees_exactly_four_main_tabs_and_the_production_sub_nav(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.ADMIN)
    try:
        html = client.get("/core/planner").get_data(as_text=True)
        assert _sidebar_labels(html) == ["Home", "Compliance", "Sales", "Settings"]
        assert 'href="/core/planner"' in html  # a sub-nav tab, not a sidebar item
        assert 'class="nav-link active" data-nav-section="dashboard"' in html
        tabs = _tabs(html)
        assert [key for key, _ in tabs] == ["home", "overview", "inventory"]
        assert [key for key, active in tabs if active] == ["overview"]
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_sub_nav_shows_only_the_tabs_a_role_may_open(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.SALES)
    try:
        html = client.get("/core/contracts").get_data(as_text=True)
        dashboard = client.get("/core/dashboard").get_data(as_text=True)
        assert "data-home-running" not in dashboard
        assert 'href="/core/record"' not in dashboard
        assert 'href="/core/flows/create/start"' not in dashboard
        assert "Home" in _sidebar_labels(html) and "Production" not in _sidebar_labels(html)
        keys = [key for key, _ in _tabs(html)]
        assert keys == ["home", "overview", "inventory"]
        assert 'href="/core/contracts"' in html
        assert 'href="/core/planner"' not in html and 'href="/core/processes"' not in html
        assert not {"planner", "batches", "workflows"} & set(keys)  # need production.view
        assert [key for key, _ in _tabs(client.get("/crm").get_data(as_text=True))] == [
            "overview",
            "customers",
            "tasks",
            "analytics",
        ]
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_section_home_falls_back_to_the_first_tab_the_user_may_open(monkeypatch):
    from app.ui import navigation

    monkeypatch.setattr(navigation, "has_permission", lambda user, *perms: "sales.view" in perms)
    assert navigation.section_home("production", object()) == "/core/contracts"
    assert navigation.section_home("sales", object()) == "/crm"
    assert navigation.section_home("settings", object()) == "/core/settings"


def test_sub_nav_follows_the_organisation_setup_and_hides_unconfigured_tabs(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.ADMIN)
    try:
        client.put(
            "/api/compliant/profile",
            json={"enabled": True, "settings": {"food_control_programme": "none", "liquor_licence_types": []}},
        )
        html = client.get("/compliant/nz-alcohol/customs").get_data(as_text=True)
        keys = [key for key, _ in _tabs(html)]
        assert "np3" not in keys and "licensing" not in keys and "customs" in keys
        assert re.search(r"data-food-safety-tab hidden", html)  # present but hidden, for the configuration page

        saved = client.put(
            "/api/compliant/profile",
            json={"enabled": True, "settings": {"food_control_programme": "np2", "liquor_licence_types": ["on"]}},
        )
        assert saved.status_code == 200, saved.get_json()
        html = client.get("/compliant/nz-alcohol/customs").get_data(as_text=True)
        assert [key for key, _ in _tabs(html)][:4] == ["overview", "np3", "customs", "licensing"]
        assert ">NP2<" in html
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_dashboard_opens_on_today_and_focused_flows_have_no_sub_nav(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.ADMIN)
    try:
        html = client.get("/core/dashboard").get_data(as_text=True)
        assert _tabs(html)[:2] == [("home", True), ("overview", False)]
        assert 'href="/core/record"' in html and 'href="/core/inventory/add"' in html
        assert _tabs(client.get("/core/flows/create/start").get_data(as_text=True)) != []
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


# --- breadcrumbs and the back arrow (plan 2.3) ---------------------------------------------------

from app.ui.navigation import breadcrumbs  # noqa: E402


def _trail(path, **kw):
    return [(c["label"], c["href"]) for c in breadcrumbs(path, **kw)]


def test_a_tab_page_has_no_trail_and_so_no_back_arrow():
    assert breadcrumbs("/core") == []
    assert breadcrumbs("/core/planner") == []
    assert breadcrumbs("/core/dashboard") == []
    assert breadcrumbs("/compliant") == []
    assert breadcrumbs("/compliant/nz-alcohol/customs") == []
    # Settings shows all its tabs in one row (plan 2.5), so each is a tab page.
    assert breadcrumbs("/core/people") == []
    assert breadcrumbs("/core/tasks/configuration") == []


def test_registered_child_pages_list_their_tab_and_parents():
    assert _trail("/core/planner/board") == [
        ("Production", "/core"),
        ("Planner", "/core/planner"),
        ("Production board", None),
    ]
    assert _trail("/core/inventory/add/manual") == [
        ("Production", "/core"),
        ("Inventory", "/core/inventory/view"),
        ("Add to inventory", "/core/inventory/add"),
        ("Add inventory manually", None),
    ]
    assert _trail("/core/go-live") == [("Home", "/core/dashboard"), ("Go live", None)]


def test_a_detail_page_hangs_off_its_registered_ancestor():
    assert _trail("/core/contracts/abc", leaf="CO-12") == [
        ("Production", "/core"),
        ("Planner", "/core/planner"),
        ("Contract orders", "/core/contracts"),
        ("CO-12", None),
    ]
    assert _trail(
        "/core/contracts/abc/portal-sharing",
        leaf="Portal sharing",
        extra=[{"label": "CO-12", "href": "/core/contracts/abc"}],
    ) == [
        ("Production", "/core"),
        ("Planner", "/core/planner"),
        ("Contract orders", "/core/contracts"),
        ("CO-12", "/core/contracts/abc"),
        ("Portal sharing", None),
    ]
    assert _trail("/compliant/nz-alcohol/np3-audit/check/recall-policy", leaf="Check")[-2:] == [
        ("Food safety", "/compliant/nz-alcohol/food-safety"),
        ("Check", None),
    ]
    assert _trail("/crm/customers/7")[-1] == ("Details", None)


def test_every_registered_page_is_reachable_up_the_trail_to_its_section():
    for page in PAGES:
        crumbs = breadcrumbs(page.path)
        for crumb in crumbs[:-1]:
            assert crumb["href"], f"{page.path}: {crumb}"
        if crumbs:
            assert crumbs[0]["label"] == SECTION_LABELS[page.section], page.path


def test_rendered_pages_tell_the_back_arrow_where_up_is(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.ADMIN)
    try:
        html = client.get("/core/planner/board").get_data(as_text=True)
        assert 'data-nav-back="/core/planner"' in html and "Production board" in html
        root = client.get("/core/planner").get_data(as_text=True)
        assert 'data-nav-back=""' in root
        wizard = client.get("/core/flows/create/step/1").get_data(as_text=True)
        assert "data-nav-back" not in wizard  # keeps the wizard's own back handling
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


@pytest.mark.parametrize("role", list(UserRole))
def test_every_role_has_at_most_four_workspace_destinations(role):
    from types import SimpleNamespace

    from app.ui.navigation import section_tabs

    user = SimpleNamespace(role=role)
    for section in ("production", "compliance", "sales"):
        assert len(section_tabs(section, user)) <= 4


def test_secondary_pages_select_their_primary_parent_and_keep_a_trail(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.ADMIN)
    try:
        for path, parent in [
            ("/core/contracts", "overview"),
            ("/core/suppliers", "inventory"),
            ("/compliant/tools", "overview"),
            ("/crm/matching", "analytics"),
            ("/crm/invoices", "customers"),
        ]:
            html = client.get(path).get_data(as_text=True)
            assert [key for key, active in _tabs(html) if active] == [parent]
            assert 'aria-label="Breadcrumb"' in html or 'aria-label="Breadcrumbs"' in html
        # Going up from a secondary page passes through the tab that lights up for it.
        assert _trail("/core/contracts") == [
            ("Production", "/core"),
            ("Planner", "/core/planner"),
            ("Contract orders", None),
        ]
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_contextual_actions_follow_role_permissions(db, flask_app):  # noqa: F811
    org, client = _client(flask_app, db, UserRole.SALES)
    try:
        html = client.get("/core").get_data(as_text=True)
        assert 'data-workspace-link="contracts"' in html
        assert 'data-workspace-link="suppliers"' in html
        assert 'data-workspace-link="batches"' not in html
        assert 'data-workspace-link="tasks"' not in html
        assert 'data-can-adjust="false"' in html and 'data-can-record="false"' in html
        sales = client.get("/crm").get_data(as_text=True)
        assert 'data-workspace-link="matching"' in sales
        assert 'data-workspace-link="configuration"' not in sales
    finally:
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_going_up_passes_through_the_tab_a_page_sits_under():
    # The arrow goes to the last-but-one crumb, so these are where it leads.
    assert _trail("/core/suppliers")[-2] == ("Inventory", "/core/inventory/view")
    assert _trail("/core/executions/live")[-2] == ("Workflows", "/core/processes")
    assert _trail("/crm/matching")[-2] == ("Analytics", "/crm/analytics")
    assert _trail("/compliant/nz-alcohol/food-registrations")[-2] == (
        "Food safety",
        "/compliant/nz-alcohol/food-safety",
    )
    # A primary tab's secondaries under Overview go to the section's home, as before.
    assert _trail("/compliant/tools") == [("Compliance", "/compliant"), ("Tools", None)]


def test_the_food_safety_summary_is_its_tabs_own_page():
    # The tab pointed at /np3-audit, which redirects to the summary: the arrow there led back to itself.
    assert breadcrumbs("/compliant/nz-alcohol/food-safety") == []


def test_a_batch_step_screen_goes_back_to_its_workflow(flask_app):  # noqa: F811
    with flask_app.test_request_context("/core/flows/batches/start?id=abc&execution_id=x"):
        assert _trail("/core/flows/batches/start", leaf="Record step")[-2:] == [
            ("Workflow editor", "/core/flows?id=abc"),
            ("Record step", None),
        ]


def test_home_and_production_offer_purchases_without_inventory_access(flask_app, monkeypatch):  # noqa: F811
    from flask import g

    from app.ui import navigation

    permissions = {"production.view", "costs.view"}
    monkeypatch.setattr(navigation, "has_permission", lambda user, *perms: bool(permissions.intersection(perms)))
    monkeypatch.setattr(navigation, "_conditions", lambda: {"costing": True})
    for path in ["/core/dashboard", "/core", "/core/planner"]:
        with flask_app.test_request_context(path):
            g.current_user = object()
            tabs = navigation.nav_context()["section_tabs"]
            assert [tab["key"] for tab in tabs if not tab["hidden"]] == [
                "overview",
                "purchases",
            ]
