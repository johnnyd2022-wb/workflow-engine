"""Fail-closed endpoint coverage for selected-site staff.

The registry is an audit inventory, not proof that routes can safely return site data.
Selected-site assignment remains unavailable until the operation guards are integrated.
New/unclassified endpoints are denied independently of the ordinary permission policy.
"""

from flask import g, jsonify, make_response, redirect, render_template, request

from app.core.db import db_session
from app.core.security.access_policy import has_permission
from app.core.security.staff_site_endpoint_registry import ENDPOINT_COVERAGE
from app.core.security.staff_site_roles import SELECTED_SITE_ROLES_ACTIVE
from app.core.security.staff_site_scope import (
    ACCOUNT_PAGE,
    RECORD_PAGE,
    STOCK_PAGE,
    load_staff_site_scope,
    selected_scope,
)

# Authentication and immutable assets only. The ordinary RBAC PUBLIC classification
# includes /auth/me and broad serve_* handlers; it is not a site-data safety contract.
PUBLIC_REQUESTS = frozenset(
    {
        ("auth.login", "POST"),
        ("auth.signup", "POST"),
        ("auth.logout", "POST"),
        ("auth.verify_two_factor", "POST"),
        ("auth.check_password_policy", "POST"),
        ("auth.accept_invite", "POST"),
        ("invite.accept_invite_page", "GET"),
        ("static", "GET"),
        ("planning.static", "GET"),
        ("core.static", "GET"),
        ("healthcheck", "GET"),
        ("favicon", "GET"),
        ("legal.pricing", "GET"),
        ("legal.terms", "GET"),
        ("legal.privacy", "GET"),
        ("ingest_faro_telemetry", "POST"),
        ("csp_report", "POST"),
        ("ingest_posthog_telemetry", "GET"),
        ("ingest_posthog_telemetry", "POST"),
    }
)


def coverage_for(endpoint, method):
    return ENDPOINT_COVERAGE.get((endpoint, "GET" if method == "HEAD" else method), "unclassified")


def _own_page(user):
    """Where Home and every other page lead: their stock, else recording production, else their own account.
    Never a loop, as the person may open it."""
    if has_permission(user, "inventory.view"):
        return STOCK_PAGE
    if has_permission(user, "production.record") and has_permission(user, "production.view"):
        return RECORD_PAGE
    return ACCOUNT_PAGE


def setup_staff_site_policy(app):
    @app.context_processor
    def _inject_limited_to_sites():
        return {"limited_to_sites": selected_scope() is not None}

    @app.before_request
    def enforce_staff_site_policy():
        g.staff_site_scope = None
        user = getattr(g, "current_user", None)
        if user is None or not request.endpoint:
            return None
        method = "GET" if request.method == "HEAD" else request.method
        if (request.endpoint, method) in PUBLIC_REQUESTS:
            return None
        scope = load_staff_site_scope(db_session(), g.current_org_id, user.id)
        g.staff_site_scope = scope
        if scope.mode == "all":
            return None
        # Only handlers reviewed for this are "scoped"; a code-gate flip alone opens nothing else.
        classification = coverage_for(request.endpoint, request.method)
        code = "site_scope_invalid" if scope.mode == "deny" else "site_scope_not_available"
        # A page the browser is opening names text/html; a script, picture or API call doesn't.
        is_page = (
            method == "GET"
            and "text/html" in request.headers.get("Accept", "")
            and not request.path.startswith("/api/")
        )
        # A link followed inside the app asks for part of a page and doesn't name text/html.
        is_link = method == "GET" and "HX-Boosted" in request.headers and not request.path.startswith("/api/")
        if scope.reason == "empty_site_grants" and SELECTED_SITE_ROLES_ACTIVE:
            if is_page:
                return make_response(render_template("staff_no_sites.html"), 403)
            refused = jsonify({"error": "Your role has no sites yet. Ask an admin to add one.", "code": code})
            if is_link:
                refused.headers["HX-Refresh"] = "true"  # loads the page above
            return refused, 403
        own_page = None
        if scope.mode == "selected" and SELECTED_SITE_ROLES_ACTIVE:
            if classification == "scoped":
                return None
            own_page = _own_page(user)
            if is_page:
                return redirect(own_page)
        refused = jsonify(
            {
                "error": "Access with this site's role is not available. Ask an admin to use an all-sites role.",
                "code": code,
            }
        )
        if own_page and is_link:
            refused.headers["HX-Redirect"] = own_page
        return refused, 403

    @app.teardown_request
    def clear_staff_site_scope(_error):
        # g is request-local; explicit cleanup also covers test/reused app contexts.
        g.pop("staff_site_scope", None)
