"""Which main tab and sub-nav tab a request belongs to, and what the sub-nav shows.

Everything comes from `app.ui.page_registry`; templates only render what this returns
(`shared/sidebar-v2.html`, `shared/section_tabs.html`). See docs/ux-overhaul-plan.md (2.1, 2.2).
"""

from __future__ import annotations

from urllib.parse import urlencode

from flask import g, has_request_context, request

from app.core.security.access_policy import has_permission
from app.core.security.staff_site_scope import ACCOUNT_PAGE, STOCK_PAGE, selected_scope
from app.ui.page_registry import PAGES, SECTION_LABELS, SECTION_TABS, WORKSPACE_TAB_GROUPS, Tab

_BY_PATH = {page.path: page for page in PAGES}


def resolve(path: str) -> tuple[str | None, str | None]:
    """``(section, tab)`` for a URL path: the page itself, else its nearest registered ancestor."""
    path = (path or "/").rstrip("/") or "/"
    page = _BY_PATH.get(path)
    if page is None:
        parts = path.split("/")
        while len(parts) > 2 and page is None:
            parts.pop()
            page = _BY_PATH.get("/".join(parts))
    if page is not None:
        return page.section, page.tab
    return None, None


def _normal(path: str) -> str:
    return (path or "/").rstrip("/") or "/"


def _nearest_page(path: str):
    path = _normal(path)
    parts = path.split("/")
    page = _BY_PATH.get(path)
    while page is None and len(parts) > 2:
        parts.pop()
        page = _BY_PATH.get("/".join(parts))
    return page


def breadcrumbs(path: str, leaf: str | None = None, extra: list[dict] | None = None) -> list[dict]:
    """The trail for a page: its main tab, its sub-nav tab, registered parents, then the page itself.

    Empty for a page that is a main tab or a sub-nav tab's own page (the tabs already say where you
    are). For an unregistered detail URL (an order, a customer, a case) the nearest registered ancestor
    is a link and ``leaf`` names the page; ``extra`` adds links between them (an order above its
    portal-sharing page). Each crumb is ``{"label", "href"}``; the last has ``href`` None.
    """
    path = _normal(path)
    page = _nearest_page(path)
    if page is None:
        return []
    exact = page.path == path
    section = page.section
    tab = next((t for t in SECTION_TABS.get(section, ()) if t.key == page.tab), None)
    if exact and (
        path == _HOME.get(section)
        or (
            tab is not None
            and tab.path == path
            # A section without groups shows every tab, so each tab's page is in the row.
            and (
                section not in WORKSPACE_TAB_GROUPS
                or tab.key in {_lead(section, group) for group in WORKSPACE_TAB_GROUPS[section]}
            )
        )
    ):
        return []
    crumbs = [{"label": SECTION_LABELS[section], "href": _HOME[section]}]
    # A secondary page sits under the primary tab that lights up for it (Suppliers under Inventory),
    # so going up passes through that tab rather than jumping to the section's home.
    primary = _primary_tab(section, tab)
    if primary is not None and primary.path not in {path, crumbs[-1]["href"]}:
        crumbs.append({"label": primary.label, "href": primary.path})
    if tab is not None and tab.path not in {path, crumbs[-1]["href"]}:
        crumbs.append({"label": tab.label, "href": tab.path})
    chain = []
    parent = page.parent if exact else page.path
    while parent:
        found = _BY_PATH.get(parent)
        if found is None:
            break
        chain.append(found)
        parent = found.parent
    for found in reversed(chain):
        href = _REDIRECTS.get(found.path, found.path)
        if href not in {crumb["href"] for crumb in crumbs}:
            crumbs.append({"label": found.title, "href": _with_kept_query(href)})
    if exact:
        crumbs.append({"label": page.title, "href": None})
    else:
        crumbs.extend({"label": item["label"], "href": item.get("href")} for item in (extra or []))
        crumbs.append({"label": leaf or "Details", "href": None})
    if selected_scope() is not None:  # limited to some sites: no trail through pages they can't open
        crumbs = crumbs[:1] + [c for c in crumbs[1:] if c["href"] in (None, STOCK_PAGE, ACCOUNT_PAGE)]
    return crumbs


# Registered paths that only redirect: a crumb to one would lead back round, so it points where the
# redirect goes (and drops out when that page is already in the trail).
_REDIRECTS = {"/compliant/nz-alcohol/np3-audit": "/compliant/nz-alcohol/food-safety"}

# Parent pages that need the current page's query to mean anything: the workflow editor without
# ``?id=`` opens no workflow, so a step screen's way up keeps the workflow it came from.
_KEPT_QUERY = {"/core/flows": ("id",)}


def _with_kept_query(href: str) -> str:
    keys = _KEPT_QUERY.get(href)
    if not keys or not has_request_context():
        return href
    kept = [(key, request.args[key]) for key in keys if request.args.get(key)]
    return href + ("?" + urlencode(kept) if kept else "")


def _lead(section: str | None, group: tuple[str, ...]) -> str:
    """The tab that leads a slot. Normally its first; a winery's Wine leads the food-safety
    slot, since its plan is a WSMP rather than an NP (docs/wine-compliance-plan.md)."""
    if section == "compliance" and "wine" in group and has_request_context() and getattr(g, "org_id", None):
        if _conditions().get("wine"):
            return "wine"
    return group[0]


def _primary_tab(section: str, tab: Tab | None) -> Tab | None:
    """The primary tab a secondary tab's page sits under, if the signed-in person can open it."""
    if tab is None:
        return None
    group = next((group for group in WORKSPACE_TAB_GROUPS.get(section, ()) if tab.key in group), None)
    # An Overview tab is the section's home, which the trail already starts with.
    lead = _lead(section, group) if group is not None else None
    if group is None or lead in (tab.key, "overview"):
        return None
    primary = next((t for t in SECTION_TABS.get(section, ()) if t.key == lead), None)
    user = getattr(g, "current_user", None) if has_request_context() else None
    if primary is None or (user is not None and not _permitted(primary, user)):
        return None
    return primary


def _conditions() -> dict[str, bool]:
    """Setup-dependent tabs, read once per request (compliance, sales, settings and production pages)."""
    # Cached on the request's own environ: `g` can outlive a request when an app context is reused.
    cached = request.environ.get("bize.nav_conditions")
    if cached is not None:
        return cached
    from uuid import UUID

    from app.core.db import db_session
    from app.core.db.site_entitlement import entitled
    from app.features.compliant.routes.page_routes import _food_safety_programme
    from app.features.compliant.service import ComplianceService, nz_alcohol_active

    org_id = getattr(g, "org_id", None)
    settings: dict = {}
    if org_id:
        profile = ComplianceService(db_session()).get_profile(UUID(str(org_id)))
        settings = (profile.settings if profile else {}) or {}
    programme = _food_safety_programme(settings)
    conditions = {
        "food_safety": programme != "none",
        "licensing": bool(settings.get("liquor_licence_types")),
        "programme": programme,
        "nz_alcohol": nz_alcohol_active(db_session(), org_id) if org_id else False,
        "wine": "wine" in (settings.get("alcohol_product_types") or []),
        # Settings, Sites: only where the deployment and the organisation's plan allow it.
        "multi_site": entitled(db_session(), UUID(str(org_id))) if org_id else False,
        "costing": _costing_on(org_id),
    }
    request.environ["bize.nav_conditions"] = conditions
    return conditions


def _costing_on(org_id) -> bool:
    if not org_id:
        return False
    from app.core.db import db_session
    from app.core.security.entitlements import org_has_feature
    from app.features.costing import FEATURE_KEY

    return org_has_feature(db_session(), org_id, FEATURE_KEY)


def _permitted(tab: Tab, user) -> bool:
    if tab.requires_all and not all(has_permission(user, perm) for perm in tab.requires_all):
        return False
    return not tab.requires or has_permission(user, *tab.requires)


def _hidden(tab: Tab, conditions: dict[str, bool]) -> bool:
    """A setup-dependent tab stays in the page, hidden, so the configuration page can reveal it live."""
    return tab.when is not None and not conditions.get(tab.when)


def section_tabs(section: str | None, user) -> list[Tab]:
    """At most four permitted primary destinations, with role-aware fallbacks."""
    available = {tab.key: tab for tab in SECTION_TABS.get(section or "", ()) if _permitted(tab, user)}
    if selected_scope() is not None:  # limited to some sites: their stock and their own account
        return [tab for tab in available.values() if tab.path in (STOCK_PAGE, ACCOUNT_PAGE)]
    groups = WORKSPACE_TAB_GROUPS.get(section or "")
    if groups is None:
        return list(available.values())
    tabs = []
    for group in groups:
        lead = _lead(section, group)
        ordered = (lead,) + tuple(k for k in group if k != lead)
        key = next((key for key in ordered if key in available), None)
        if key:
            tabs.append(available[key])
    return tabs


def _primary_key(section: str | None, key: str | None, tabs: list[Tab]) -> str | None:
    for group in WORKSPACE_TAB_GROUPS.get(section or "", ()):
        if key in group:
            return next((tab.key for tab in tabs if tab.key in group), None)
    return key


def _workspace_links(section: str | None, key: str | None, user, conditions: dict) -> list[dict]:
    """Secondary actions on workspace pages, filtered by the same permissions as tabs."""
    all_tabs = SECTION_TABS.get(section or "", ())
    if (
        selected_scope() is not None
        or user is None
        or request.path not in {tab.path for tab in all_tabs} | {"/compliant"}
    ):
        return []
    groups = WORKSPACE_TAB_GROUPS.get(section or "", ())
    leads = {group: _lead(section, group) for group in groups}
    primary_keys = set(leads.values())
    primary = next((leads[group] for group in groups if key in group), key)
    related = {
        other
        for group in groups
        if primary == "overview" or primary == leads[group]
        for other in group
        if other != leads[group]
    }
    links = [
        {
            "key": tab.key,
            "label": tab.label,
            "href": tab.path,
            "hidden": _hidden(tab, conditions),
            "food_safety": tab.when == "food_safety",
        }
        for tab in all_tabs
        if tab.key not in primary_keys
        and tab.key in related
        and tab.path != request.path
        and _permitted(tab, user)
        # Module-gated links aren't in the page at all for orgs without the module.
        and not (tab.when in ("nz_alcohol", "costing") and _hidden(tab, conditions))
    ]
    if section == "production" and primary == "overview" and has_permission(user, "production.view"):
        links.append({"key": "tasks", "label": "Production tasks", "href": "/core/tasks", "hidden": False})
    return links


_HOME = {
    "dashboard": "/core/dashboard",
    "production": "/core",
    "compliance": "/compliant",
    "sales": "/crm",
    "hub": "/hub",
    "settings": "/core/settings",
}


def section_home(section: str, user) -> str:
    """Where the sidebar sends someone for ``section``: its home page, or the first tab they may open
    when the home page is not theirs to see (a sales-only user's Production starts at Contract orders)."""
    tabs = section_tabs(section, user)
    if not tabs or any(tab.key == "overview" for tab in tabs):
        return _HOME.get(section, "/core/dashboard")
    return tabs[0].path


def nav_context() -> dict:
    """Template variables for the sidebar and the shared sub-nav."""
    if not has_request_context():
        return {}
    user = getattr(g, "current_user", None)
    section, tab_key = resolve(request.path)
    if request.path == "/core" and request.args.get("tab") in {"inventory", "workflows"}:
        tab_key = request.args["tab"]
    # Home shares Production's permission-filtered destinations, including fallback tabs.
    group = "production" if section == "dashboard" else section
    tabs = section_tabs(group, user) if user is not None else []
    conditions = (
        _conditions()
        if user is not None
        and (section in ("compliance", "sales", "settings", "production") or any(tab.when for tab in tabs))
        else {}
    )
    primary_key = _primary_key(section, tab_key, tabs)
    # Keep the registry groups for permissions, breadcrumbs and secondary links.
    # Only fold them into Production when this user can open its landing page.
    tools = []
    if group == "production" and any(tab.key == "overview" for tab in tabs):
        nested = {"planner", "workflows", "contracts"}
        if primary_key in nested:
            primary_key = "overview"
        if section == "production" and primary_key == "overview":
            tools = [tab for tab in tabs if tab.key in nested]
        tabs = [tab for tab in tabs if tab.key not in nested]
    section_label = SECTION_LABELS.get(section or "", "")
    if section == "production" and primary_key == "inventory" and request.path != "/core":
        section_label = "Stock"
    items = []
    for tab in tabs:
        label = tab.label
        if group == "production" and tab.key == "overview":
            label = "Production"
        if group == "production" and tab.key == "inventory":
            label = "Stock"
        if tab.key == "np3" and conditions.get("programme"):
            label = conditions["programme"].upper()
        items.append(
            {
                "key": tab.key,
                "label": label,
                "href": tab.path,
                "active": tab.key == primary_key,
                "hidden": _hidden(tab, conditions),
                "food_safety": tab.key == "np3",
            }
        )
    return {
        "active_section": section,
        "active_tab": tab_key,
        "section_tabs": items,
        "production_tools": tools,
        "workspace_links": _workspace_links(section, tab_key, user, conditions),
        "section_label": section_label,
        "section_home": lambda name: section_home(name, user),
        "nav_breadcrumbs": lambda leaf=None, extra=None: breadcrumbs(request.path, leaf, extra),
    }
