"""Staff roles, permissions, and the one table that says who may call what (plan item 0.4).

How it works:

- A **permission** is a named capability ("sales.view", "production.record", ...).
- A **role** is a fixed set of permissions (``ROLE_PERMISSIONS``). Users have one role.
- ``POLICY`` maps every Flask endpoint to what it requires. The first matching rule wins.
  An endpoint no rule matches is **denied** (and logged): new routes are closed until
  someone decides who should reach them. ``tests/test_access_policy.py`` walks the live URL
  map and fails if any endpoint falls through to that default, so the decision is made in
  review rather than discovered in production.
- ``setup_access_policy`` enforces it in one ``before_request`` hook for signed-in users.
  Unauthenticated requests are left to each route's existing ``@requires_auth``.

The table lives here, keyed on endpoint names, rather than as a decorator on every route:
the feature-slicing carve (plan 5.1) is moving route code between files, and one table
keeps that churn out of the permission model. When a slice gets its own blueprint the
endpoint names change and the coverage test says exactly which rules to update.

The UI hides what a role can't use (``can()`` in templates, ``permissions`` on /auth/me),
but this hook is the source of truth.
"""

from __future__ import annotations

from datetime import UTC, datetime
from fnmatch import fnmatchcase

from flask import current_app, g, has_request_context, jsonify, redirect, request, session
from sqlalchemy import and_, select

from app.core.db.models.org_role import OrgRole
from app.core.db.models.user import User, UserRole
from app.core.security.staff_site_scope import SELECTED_PERMISSIONS, selected_scope
from app.observability import get_logger

logger = get_logger(__name__)

# --- permissions -------------------------------------------------------------------------

PERMISSIONS: dict[str, str] = {
    "production.view": "See workflows, batches, steps and production history",
    "production.record": "Start batches, complete steps, attach evidence, manage production tasks",
    "production.design": "Create and change workflows and their steps and documents",
    "inventory.view": "See stock on hand, suppliers and traceability",
    "inventory.adjust": "Receive, edit, adjust and remove stock; manage suppliers",
    "sales.view": "See customers, invoices and revenue",
    # GL-S01 (founder, 2026-10-26): with FIFO matching, a sale always takes its stock off once the
    # invoice is authorised. With Xero, biz-e creates drafts only (CRM-INVOICE-UX, founder 2026-12-08):
    # they are authorised in Xero and the next sync applies them. Invoices issued in biz-e (spec
    # sales_without_xero) are approved here, under sales.invoice.approve below. Choosing the batch by
    # hand or re-running matching moves stock on purpose and also needs inventory.adjust.
    "sales.record": (
        "Add customers, notes and tasks; edit customer details; create draft invoices "
        "(with FIFO matching, an invoice authorised in Xero takes its stock off the oldest batches); "
        "edit biz-e drafts and mark approved invoices paid; draft biz-e credit notes"
    ),
    # Founder decision 7 (2026-12-16, confirmed 2026-12-22): approving a biz-e invoice is its own
    # permission, for Admin and Sales, not Staff. Editing or voiding an approved one needs it too, as
    # both move stock. Custom roles that hold sales.record get it by migration sales_nx_invoices_002.
    "sales.invoice.approve": (
        "Approve invoices issued in biz-e: numbers them and, with FIFO matching, takes their stock off "
        "the oldest batches; edit approved ones until paid (re-matches their stock) and void them; "
        "approve and void biz-e credit notes"
    ),
    # SALES-PERM (2026-11-06, follows GL-S01): connecting Xero and syncing only bring in sales
    # Xero already holds, and a sync applies authorised ones to stock (GL-S01). Changing the
    # matching mode decides whether waiting sales take stock, so it also needs inventory.adjust
    # (checked in the traceability-config route).
    "sales.manage": (
        "Connect Xero and sync, map products, set up invoice items, configure sales traceability "
        "(a sync applies authorised sales to stock; changing the matching mode also needs inventory.adjust)"
    ),
    # Live cost (roadmap 8.1, spec .agents/specs/live-cogs.md). Entering a price changes no
    # stock; recording a purchase that creates or links stock (8.1c) also needs inventory.adjust.
    "costs.view": "See costs, cost per unit, stock value and margins",
    "costs.manage": "Enter costs, record purchases and change purchase rules and costing settings",
    "compliance.view": "See compliance checks, evidence and reports",
    "compliance.record": "Log checks, attach evidence and sign off compliance records",
    "compliance.manage": "Configure compliance modules and their rules",
    "users.manage": "Invite and remove people, change roles and organisation details",
    "settings.manage": "Maintenance actions such as initialising or resetting data",
    # Producer Hub (spec .agents/specs/producer-hub.md): separate from every operational
    # permission, so someone can take part in Hub with no access to records, recipes or costs.
    "hub.access": "Use Producer Hub: the feed, member offers, messages, groups, events and stories",
    "hub.publish": "Publish member offers for your business in Hub and handle their order requests",
    "hub.manage": "Edit your business's Hub profile and approve stories about it",
}

# The founder: Hub is on for every role but Auditor (spec A1, A18). Custom roles get them by migration,
# except Auditor-based ones; ``services.membership`` refuses an Auditor-based user whatever the role says.
HUB_PERMISSIONS = frozenset({"hub.access", "hub.publish", "hub.manage"})

_ALL = frozenset(PERMISSIONS)

ROLE_PERMISSIONS: dict[UserRole, frozenset[str]] = {
    UserRole.ADMIN: _ALL,
    # "Staff": exactly what a member could do before roles existed, i.e. everything except
    # the routes that were already admin-only (compliance configuration, users, org). Approving a biz-e
    # invoice is for Admin and Sales (founder, 2026-12-22).
    UserRole.MEMBER: _ALL - {"users.manage", "settings.manage", "compliance.manage", "sales.invoice.approve"},
    UserRole.PRODUCTION: frozenset(
        {
            "production.view",
            "production.record",
            "inventory.view",
            "inventory.adjust",
            "compliance.view",
            "compliance.record",  # cleaning logs, checks done on the floor
        }
    )
    | HUB_PERMISSIONS,
    UserRole.COMPLIANCE: frozenset(
        {
            "compliance.view",
            "compliance.record",
            "compliance.manage",
            "production.view",
            "inventory.view",
        }
    )
    | HUB_PERMISSIONS,
    UserRole.SALES: frozenset({"sales.view", "sales.record", "sales.invoice.approve", "inventory.view"})
    | HUB_PERMISSIONS,
    # Founder, 2026-11-28: Auditors are external and time-limited, so they get no Hub at all.
    UserRole.AUDITOR: frozenset({"production.view", "inventory.view", "sales.view", "compliance.view"}),
}

ROLE_LABELS: dict[UserRole, str] = {
    UserRole.ADMIN: "Admin",
    UserRole.MEMBER: "Staff",
    UserRole.PRODUCTION: "Production",
    UserRole.COMPLIANCE: "Compliance",
    UserRole.SALES: "Sales",
    UserRole.AUDITOR: "Auditor",
}

ROLE_DESCRIPTIONS: dict[UserRole, str] = {
    UserRole.ADMIN: "Everything, including people, roles and settings.",
    UserRole.MEMBER: "Everything except people, roles, compliance configuration and approving biz-e invoices.",
    UserRole.PRODUCTION: "Record batches, steps, stock and floor checks. No sales or revenue.",
    UserRole.COMPLIANCE: "Run compliance; read-only production and stock. No sales or revenue.",
    UserRole.SALES: "Customers, invoices and finished stock on hand. No recipes or production.",
    UserRole.AUDITOR: "Read-only access to production, stock, sales and compliance, until a set date.",
}


# Custom roles (plan 0.4c) can grant anything Staff can. People, organisation settings and
# compliance configuration stay with Admins: those routes also check the Admin role itself.
ADMIN_ONLY = frozenset({"users.manage", "settings.manage", "compliance.manage"})
GRANTABLE = _ALL - ADMIN_ONLY
CUSTOM_ROLE_BASES = tuple(role for role in UserRole if role != UserRole.ADMIN)


def _custom_role(user):
    role_id = getattr(user, "custom_role_id", None)
    if role_id is None:
        return None
    from sqlalchemy.orm import object_session

    session = object_session(user)
    role = session.get(OrgRole, role_id) if session is not None else None
    return role if role is not None and role.org_id == getattr(user, "org_id", None) else False


def permissions_for(user) -> frozenset[str]:
    held = _role_permissions(user)
    scope = selected_scope()
    if scope is not None and scope.user_id == getattr(user, "id", None):
        return held & SELECTED_PERMISSIONS
    return held


def _role_permissions(user) -> frozenset[str]:
    if user is None:
        return frozenset()
    custom = _custom_role(user)
    if custom is False:  # a custom role we can't load: deny rather than fall back
        return frozenset()
    if custom is not None:
        return frozenset(custom.permissions or ()) & GRANTABLE
    return ROLE_PERMISSIONS.get(getattr(user, "role", None), frozenset())


def role_label_for(user) -> str | None:
    if user is None:
        return None
    custom = _custom_role(user)
    if custom:
        return custom.name
    return ROLE_LABELS.get(user.role, getattr(user.role, "value", None))


def has_permission(user, *required: str) -> bool:
    """True if ``user`` holds any of ``required``."""
    held = permissions_for(user)
    return any(p in held for p in required)


def access_expired(user, now: datetime | None = None) -> bool:
    expires = getattr(user, "access_expires_at", None)
    if expires is None:
        return False
    return (now or datetime.now(UTC)) >= expires


# --- the policy table --------------------------------------------------------------------

PUBLIC = "public"  # anyone, signed in or not
PORTAL_SIGNED_IN = "portal_signed_in"  # separate principal; enforced by requires_portal
SIGNED_IN = "signed_in"  # any signed-in user, whatever their role

_READ = frozenset({"GET", "HEAD", "OPTIONS"})
ANY_WORKSPACE = ("production.view", "inventory.view", "sales.view", "compliance.view")

# What a read-only assistant token (scope ``bize.read``, public MCP 8.2b) may reach: GET/HEAD on
# routes whose rule names one of these. People, settings, exports and every write sit outside it
# whatever the person's role, and the rule needs no edit as routes are added: a new route is
# unreachable by a token until its POLICY rule names a view permission.
READ_PERMISSIONS = frozenset({"production.view", "inventory.view", "sales.view", "compliance.view", "costs.view"})
# Signed-in-only routes a token may also read: they return the token user's own identity, or the
# description of the API narrowed to what that person may read (8.2f), and nothing of the
# organisation's data. Keep this list as short as it is.
MCP_TOKEN_ENDPOINTS = frozenset({"mcp.get_me", "openapi.get_openapi"})

# (endpoint glob, methods or None for all, requirement). First match wins, so specific
# rules come before the broad ones under them. A requirement is PUBLIC, SIGNED_IN, a
# permission, or a tuple meaning "any of these".
POLICY: list[tuple[str, frozenset[str] | None, object]] = [
    ("planning.static", None, PUBLIC),
    ("planning.*", _READ, "production.view"),
    ("planning.*", frozenset({"POST"}), "production.record"),
    ("costing.costing_me", _READ, SIGNED_IN),  # "may I see cost?" — answered for everyone
    ("costing.*", _READ, "costs.view"),
    ("costing.*", None, "costs.manage"),
    # --- Producer Hub. Every route also checks live membership (entitlement, active user, not
    # suspended) in the Hub blueprint's own before_request; finer rules (publish, manage, platform
    # admin) are checked in the service. Approved public stories are the one public page.
    ("hub_public.*", None, PUBLIC),
    ("hub_api.*", None, "hub.access"),
    ("hub_pages.*", None, "hub.access"),
    # --- public: landing, static assets, sign-in, telemetry ingest
    ("index", None, PUBLIC),
    ("favicon", None, PUBLIC),
    ("landing_diagram", None, PUBLIC),
    ("legal.*", None, PUBLIC),  # pricing, terms, privacy (GL-C01, GL-C02)
    ("healthcheck", None, PUBLIC),
    ("static", None, PUBLIC),
    ("*.static", None, PUBLIC),
    ("serve_*", None, PUBLIC),
    ("*.serve_*", None, PUBLIC),
    ("ingest_faro_telemetry", None, PUBLIC),
    ("ingest_posthog_telemetry", None, PUBLIC),
    ("csp_report", None, PUBLIC),
    ("crm.xero_webhook.receive", frozenset({"POST"}), PUBLIC),
    # --- assistants (public MCP 8.2b): OAuth endpoints and the settings / connected-apps API.
    # authorize is SIGNED_IN, yet a signed-out visitor reaches it: this hook only judges signed-in
    # users, and the route itself sends the visitor to sign in and back.
    ("audit_pack.*", None, PUBLIC),  # AUDIT-CONNECT: opened by a link's token, never a session
    ("oauth.metadata", None, PUBLIC),
    ("oauth.register", None, PUBLIC),
    ("oauth.token", None, PUBLIC),
    ("oauth.revoke", None, PUBLIC),
    ("oauth.authorize", None, SIGNED_IN),
    ("oauth.authorize_decision", None, SIGNED_IN),
    # Real time (spec .agents/specs/pulse.md): a ticket grants only your own topic plus what
    # feature providers decide for you, so no permission is needed to ask for one.
    ("realtime.issue_ticket", None, SIGNED_IN),
    ("realtime.ping", None, SIGNED_IN),
    ("mcp.get_me", _READ, SIGNED_IN),
    ("mcp.get_settings", _READ, "users.manage"),
    ("mcp.update_settings", None, "users.manage"),
    ("mcp.list_grants", _READ, SIGNED_IN),  # your own; every grant in the organisation with users.manage
    ("mcp.revoke_grant", None, SIGNED_IN),  # your own; any in the organisation with users.manage
    # The OpenAPI document (8.2f): every signed-in user and token may fetch it; the route narrows it to
    # the operations that caller's own permissions reach, so it names nothing they could not call.
    ("openapi.get_openapi", _READ, SIGNED_IN),
    ("mcp_pages.ai_assistants_page", None, SIGNED_IN),  # admin controls render only with users.manage
    ("auth.login", None, PUBLIC),
    ("auth.signup", None, PUBLIC),
    ("auth.verify_two_factor", None, PUBLIC),
    ("auth.get_current_user", None, PUBLIC),
    ("auth.get_csrf_token", frozenset({"GET"}), SIGNED_IN),
    ("auth.logout", None, PUBLIC),
    ("auth.check_password_policy", None, PUBLIC),
    ("auth.accept_invite", None, PUBLIC),
    ("invite.accept_invite_page", None, PUBLIC),
    ("google_auth.start", frozenset({"POST"}), PUBLIC),
    ("google_auth.invite", frozenset({"POST"}), PUBLIC),
    ("google_auth.callback", frozenset({"GET"}), PUBLIC),
    ("google_auth.challenge", frozenset({"GET"}), PUBLIC),
    ("google_auth.link", frozenset({"POST"}), SIGNED_IN),
    ("google_auth.unlink", frozenset({"POST"}), SIGNED_IN),
    ("google_auth.second_factor", frozenset({"POST"}), "settings.manage"),
    ("google_auth.methods", frozenset({"GET"}), SIGNED_IN),
    ("google_auth.set_password", frozenset({"POST"}), SIGNED_IN),
    # Passkeys (wb AUTH-PASSKEYS). The sign-in second factor is reached before anyone is signed in; each route
    # checks the pending second-factor session itself. Managing your own passkeys needs only a sign-in.
    ("passkey_login.*", None, PUBLIC),
    ("passkeys.*", None, SIGNED_IN),
    # Portal entry routes remain CSRF protected. Authenticated routes have a portal
    # decorator; this requirement can never be satisfied by a staff role.
    ("contract_portal.login_page", None, PUBLIC),
    ("contract_portal.invite_page", None, PUBLIC),
    ("contract_portal.login", None, PUBLIC),
    ("contract_portal.key_login_options", None, PUBLIC),
    ("contract_portal.key_login", None, PUBLIC),
    ("contract_portal.key_register_options", None, PORTAL_SIGNED_IN),
    ("contract_portal.key_register", None, PORTAL_SIGNED_IN),
    ("contract_portal.key_remove", None, PORTAL_SIGNED_IN),
    ("contract_portal.accept", None, PUBLIC),
    ("contract_portal.home", None, PORTAL_SIGNED_IN),
    ("contract_portal.order_page", None, PORTAL_SIGNED_IN),
    ("contract_portal.list_orders", None, PORTAL_SIGNED_IN),
    ("contract_portal.get_order", None, PORTAL_SIGNED_IN),
    ("contract_portal.respond_to_approval", None, PORTAL_SIGNED_IN),
    ("contract_portal.send_message", None, PORTAL_SIGNED_IN),
    ("contract_portal.reorder", None, PORTAL_SIGNED_IN),
    ("contract_portal.download_document", None, PORTAL_SIGNED_IN),
    ("contract_portal.logout", None, PORTAL_SIGNED_IN),
    ("contracts.portal_sharing_page", None, ("production.record", "users.manage")),
    ("contracts.portal_list_people", None, "users.manage"),
    ("contracts.portal_issue_invite", None, "users.manage"),
    ("contracts.portal_revoke_invite", None, "users.manage"),
    ("contracts.portal_revoke_person", None, "users.manage"),
    ("contracts.portal_publish_order", None, "production.record"),
    ("contracts.portal_request_approval", None, "production.record"),
    ("contracts.portal_withdraw_approval", None, "production.record"),
    ("contracts.portal_send_message", None, "production.record"),
    ("contracts.portal_unpublish_order", None, "production.record"),
    ("contracts.portal_upload_document", None, "production.record"),
    ("contracts.portal_revoke_document", None, "production.record"),
    # --- your own account, and pages every role lands on
    ("auth.*", None, SIGNED_IN),
    ("dashboard", None, SIGNED_IN),  # /dashboard -> /core/dashboard
    ("core.dashboard", None, SIGNED_IN),
    ("core.get_dashboard_summary", None, SIGNED_IN),  # sections filtered by permission
    ("core.settings", None, SIGNED_IN),
    ("core.get_allowed_units", None, SIGNED_IN),
    ("org.get_current_org", _READ, SIGNED_IN),
    ("org.list_users", _READ, SIGNED_IN),  # assignee pickers on tasks and cases
    ("core.notifications_page", None, ANY_WORKSPACE),
    ("attention.attention_items", _READ, SIGNED_IN),  # each provider checks its own permission
    ("core.list_system_findings", None, ANY_WORKSPACE),
    ("core.get_changes", None, ANY_WORKSPACE),  # live-sync feed used across workspaces
    # --- people, organisation and maintenance
    ("sites.list_sites", _READ, ("inventory.view", "production.view", "settings.manage")),
    ("sites.site_position", _READ, "inventory.view"),
    ("sites.site_choices", _READ, ("inventory.view", "inventory.adjust", "production.view")),
    ("sites.*", None, "settings.manage"),
    ("site_transfers.*", _READ, "inventory.view"),
    ("site_transfers.*", None, "inventory.adjust"),
    ("org.*", None, "users.manage"),
    ("people_pages.*", None, "users.manage"),
    ("initialize", None, "settings.manage"),
    ("data_export.*", None, "settings.manage"),  # GL-P10: every record, admins only
    # ACCOUNT-CLOSE: the routes also require the built-in admin role and a fresh second factor; the
    # closed-account page and the status read are for whoever a closing organisation still lets in.
    ("account_closure.closed_page", _READ, SIGNED_IN),
    ("account_closure.closure_status", _READ, SIGNED_IN),
    ("account_closure.*", None, "settings.manage"),
    ("billing.*", None, "settings.manage"),  # what the business pays biz-e: admins only
    # Guarded by the route itself: demo org only, local/test environments only.
    ("core.reset_demo_db_route", None, SIGNED_IN),
    # --- go-live stocktake (plan 1.3)
    # --- quality holds (GL-P02): holding is the safe direction; release is signed off
    ("lot_holds.release_lot_hold", None, "compliance.manage"),
    ("lot_holds.*", _READ, "inventory.view"),
    ("lot_holds.*", None, "inventory.adjust"),
    ("go_live.set_go_live_date", None, "settings.manage"),  # changes which sales are matched
    ("go_live.create_opening_stock", None, "inventory.adjust"),
    ("go_live.set_opening_stock_product", None, "inventory.adjust"),  # which product a line is
    ("go_live.go_live_page", None, "inventory.adjust"),
    ("go_live.get_go_live", None, ("inventory.view", "production.view")),
    # --- getting started (GL-P09): a guide over pages that keep their own rules
    ("getting_started.getting_started_page", None, SIGNED_IN),
    ("getting_started.get_getting_started", None, SIGNED_IN),
    # --- process design
    ("core.get_workflow_product_image", _READ, "production.view"),
    ("core.put_workflow_product_image", None, "production.design"),
    ("core.delete_workflow_product_image", None, "production.design"),
    ("core.get_inventory_product_image", _READ, "inventory.view"),
    ("core.create_process", None, "production.design"),
    ("core.update_process", None, "production.design"),
    ("core.delete_process", None, "production.design"),
    ("core.add_step", None, "production.design"),
    ("core.update_step", None, "production.design"),
    ("core.delete_step", None, "production.design"),
    ("core.delete_steps", None, "production.design"),
    ("core.reorder_steps", None, "production.design"),
    ("core.flows_create*", None, "production.design"),
    ("core.process_docs_upload", None, "production.design"),
    ("core.process_docs_inline", None, "production.design"),
    ("core.process_docs_delete", None, "production.design"),
    ("process_templates.process_templates_api.copy_process_template", None, "production.design"),
    ("process_templates.process_templates_api.apply_starter_pack", None, "production.design"),  # plan 2.4c
    ("process_templates.*", _READ, "production.design"),
    # --- recording production
    ("core.create_execution", None, "production.record"),
    ("core.complete_step", None, "production.record"),
    ("core.amend_execution_step_record", None, "production.record"),  # plan 1.5: correcting a completed step
    ("core.flows_batches_start", None, "production.record"),
    ("record_step.record_page", None, "production.record"),
    ("record_step.get_record_options", None, "production.record"),
    ("record_step.get_site_lots", None, "production.record"),  # only for a role limited to some sites
    ("core.evidence_upload", None, "production.record"),
    ("core.evidence_delete", None, "production.record"),
    ("core.record_wastage", None, "production.record"),
    ("core.reconcile_via_*", None, "production.record"),
    ("core.inventory_dispose*", None, "production.record"),
    ("core.*task*", _READ, "production.view"),
    ("core.*task*", None, "production.record"),
    # GL-P03 recalls: opening one holds stock (compliance.manage); working the customer list is
    # sales or compliance work; anyone who sees production, sales or compliance can read it.
    ("recalls.open_recall", None, "compliance.manage"),
    ("recalls.*", _READ, ("production.view", "sales.view", "compliance.view")),
    ("recalls.*", None, ("compliance.manage", "sales.record")),
    ("operational_cases.*", _READ, "production.view"),
    ("operational_cases.*", None, "production.record"),
    # --- stock
    ("core.create_inventory_item", None, "inventory.adjust"),
    ("core.update_inventory_item", None, "inventory.adjust"),
    ("core.delete_inventory_item", None, "inventory.adjust"),
    ("core.adjust_inventory_item_quantity", None, "inventory.adjust"),
    ("core.csv_validate", None, "inventory.adjust"),
    ("core.csv_commit", None, "inventory.adjust"),
    ("core.csv_template", None, "inventory.adjust"),
    ("core.csv_error_report", None, "inventory.adjust"),  # POST, but read-only
    ("core.consume_final_product_fifo", None, "inventory.adjust"),
    ("core.inventory_add*", None, "inventory.adjust"),
    ("core.get_matching_untracked_for_add", None, "inventory.adjust"),
    ("core.list_core_suppliers", None, "inventory.view"),  # before the write glob below
    ("core.*_core_supplier*", None, "inventory.adjust"),  # create/update/delete/import
    ("core.suppliers_page", None, "inventory.view"),
    ("core.inventory_live_view", None, "inventory.view"),
    ("core.inventory_view", None, "inventory.view"),
    ("core.list_inventory", None, "inventory.view"),
    ("core.barcode_lookup", None, "inventory.view"),
    ("core.decode_barcode", None, "inventory.view"),  # POST, but read-only
    ("core.list_expired_materials", None, "inventory.view"),
    ("core.list_out_of_stock_raw_materials", None, "inventory.view"),
    ("core.list_output_expiry", None, "inventory.view"),
    ("core.list_output_ready_date", None, "inventory.view"),
    ("core.list_untracked_items", None, "inventory.view"),
    ("core.list_wastage", None, "inventory.view"),
    # traceability (includes the customers a batch went to, for recalls)
    ("core.sourcemap", None, "inventory.view"),
    ("core.sourcemap_objects", None, "inventory.view"),
    ("core.sourcemap_trace", None, "inventory.view"),  # POST, but read-only
    ("core.trace_*", None, "inventory.view"),
    ("stock_locations.*", _READ, "inventory.view"),  # plan 2.1
    ("stock_locations.*", None, "inventory.adjust"),
    # Contract orders (7.2a): production sees order demand, never CRM contact details;
    # Sales sees commercial lines, with recipe/spec references removed by the DTO.
    ("contracts.list_customers", None, "sales.view"),
    # GL-P08: a dispatch takes stock off; the receipt is the customer's acknowledgement for Customs.
    ("contracts.list_dispatches", None, ("sales.view", "production.view", "inventory.view")),
    ("contracts.dispatch_order", None, "inventory.adjust"),
    ("contracts.record_dispatch_receipt", None, ("inventory.adjust", "compliance.record")),
    ("contracts.list_materials", None, "inventory.view"),
    ("contracts.materials_page", None, "inventory.view"),
    ("contracts.receive_customer_material", None, "inventory.adjust"),
    ("contracts.create_customer", None, "sales.record"),
    ("contracts.update_customer", None, "sales.record"),
    ("contracts.list_orders", None, ("sales.view", "production.view")),
    ("contracts.get_order", None, ("sales.view", "production.view")),
    ("contracts.home", None, ("sales.view", "production.view")),
    ("contracts.order_page", None, ("sales.view", "production.view")),
    ("contracts.create_order", None, "sales.record"),
    ("contracts.update_order", None, "sales.record"),
    ("contracts.create_line", None, "sales.record"),
    ("contracts.update_line", None, "sales.record"),
    ("contracts.link_batch", None, "production.record"),
    ("contracts.unlink_batch", None, "production.record"),
    ("stocktake.update_stocktake_settings", None, "compliance.manage"),  # plan 2.6
    ("stocktake.*", _READ, "inventory.view"),
    ("stocktake.*", None, "inventory.adjust"),
    # --- reading production
    ("core.get_hub_overview", None, ("production.view", "inventory.view")),
    ("core.core", None, ("production.view", "inventory.view")),
    ("core.*", _READ, "production.view"),
    # --- sales
    ("crm.crm_oauth.xero_status", None, "sales.view"),
    ("crm.crm_oauth.xero_setup_page", None, "sales.view"),
    ("crm.crm_oauth.xero_setup_state", None, "sales.view"),
    ("crm.crm_oauth.*", None, "sales.manage"),
    ("crm.crm_pages.crm_configuration", None, "sales.manage"),
    ("core.integrations", None, "sales.manage"),
    ("crm.crm_api.*mapping*", _READ, "sales.view"),
    ("crm.crm_api.*mapping*", None, "sales.manage"),
    ("crm.crm_api.*contact_sync_settings", _READ, "sales.view"),
    ("crm.crm_api.*contact_sync_settings", None, "sales.manage"),
    ("crm.crm_api.*sales_channel_sites", _READ, "sales.view"),
    ("crm.crm_api.*sales_channel_sites", None, "sales.manage"),
    ("crm.crm_api.*traceability_config", _READ, "sales.view"),
    ("crm.crm_api.*traceability_config", None, "sales.manage"),
    ("crm.crm_api.list_pending_returns", _READ, "sales.view"),
    ("crm.crm_api.record_credit_note_line_no_return", None, "sales.record"),
    ("crm.crm_api.list_customer_returns", _READ, "sales.view"),
    ("crm.crm_api.record_customer_return", None, "sales.record"),  # GL-P01b: moves stock back
    # Invoices issued in biz-e (spec sales_without_xero, founder decisions 2026-12-16). Listed one by
    # one, not left to crm.*: approving, editing an approved invoice and voiding move stock (GL-S01).
    ("crm.crm_pages.crm_invoices", _READ, "sales.view"),
    ("crm.crm_api.search_invoices", _READ, "sales.view"),
    ("crm.crm_api.get_invoice", _READ, "sales.view"),
    ("crm.crm_export.*", _READ, "sales.view"),  # SALES-NX-EXPORT: a file of what that permission already shows
    ("crm.crm_api.create_customer_invoice", None, "sales.record"),
    ("crm.crm_api.update_invoice", None, "sales.record"),  # an approved one: approve, checked in the route
    ("crm.crm_api.delete_invoice", None, "sales.record"),
    ("crm.crm_api.approve_invoice", None, "sales.invoice.approve"),  # founder decision 7
    ("crm.crm_api.void_invoice", None, "sales.invoice.approve"),  # founder, 2026-12-22
    ("crm.crm_api.mark_invoice_paid", None, "sales.record"),
    ("crm.crm_api.get_invoice_settings", _READ, "sales.view"),
    ("crm.crm_api.update_invoice_settings", None, "sales.manage"),
    # Credit notes issued in biz-e (SALES-NX-CREDITS): drafted, edited and voided as invoices are;
    # approving one is sales.invoice.approve, as approving an invoice is (decision 7).
    ("crm.crm_api.list_invoice_credit_notes", _READ, "sales.view"),
    ("crm.crm_api.get_credit_note", _READ, "sales.view"),
    ("crm.crm_api.create_invoice_credit_note", None, "sales.record"),
    ("crm.crm_api.update_credit_note", None, "sales.record"),
    ("crm.crm_api.delete_credit_note", None, "sales.record"),
    ("crm.crm_api.approve_credit_note", None, "sales.invoice.approve"),
    ("crm.crm_api.void_credit_note", None, "sales.invoice.approve"),  # founder, 2026-12-22
    # Where new invoices are issued (founder decision 9, SALES-NX-ROUTING): changing it needs manage.
    ("crm.crm_api.get_invoice_destination", _READ, "sales.view"),
    # One customer history across biz-e and Xero (SALES-NX-IDENTITY). Joining two customers or creating
    # one in Xero is recording work; undoing a join moves records apart again, so it is sales.manage.
    # Holding or counting a sale moves stock and revenue, as approving an invoice does.
    ("crm.crm_overlaps.*", _READ, "sales.view"),
    ("crm.crm_overlaps.*", None, "sales.invoice.approve"),
    ("crm.crm_identity.*", _READ, "sales.view"),
    ("crm.crm_identity.unlink_customer", None, "sales.manage"),
    ("crm.crm_identity.*", None, "sales.record"),
    ("crm.crm_api.update_invoice_destination", None, "sales.manage"),
    # Invoice items (decision 5): anyone who sees Sales can read them (the invoice form picks lines
    # from them); setting them up is sales.manage.
    ("crm.crm_api.list_invoice_items", _READ, "sales.view"),
    ("crm.crm_api.create_invoice_item", None, "sales.manage"),
    ("crm.crm_api.update_invoice_item", None, "sales.manage"),
    ("crm.crm_api.delete_invoice_item", None, "sales.manage"),
    # Print and PDF (SALES-NX-PRINT): anyone who can see sales can print; the logo is a setting.
    ("crm.crm_pages.print_invoice", _READ, "sales.view"),
    ("crm.crm_pages.print_credit_note", _READ, "sales.view"),
    ("crm.crm_api.get_credit_note_pdf", _READ, "sales.view"),
    ("crm.crm_api.get_invoice_pdf", _READ, "sales.view"),
    ("crm.crm_api.get_invoice_view_url", _READ, "sales.view"),
    ("crm.crm_api.get_invoice_logo", _READ, "sales.view"),
    ("crm.crm_api.upload_invoice_logo", None, "sales.manage"),
    ("crm.crm_api.delete_invoice_logo", None, "sales.manage"),
    ("tastings.*", _READ, "sales.view"),
    ("tastings.*", None, "sales.record"),
    ("crm.*", _READ, "sales.view"),
    ("crm.*", None, "sales.record"),
    # --- compliance
    ("compliant.compliant_api.capture_context", None, ("production.view", "compliance.view")),
    ("compliant.compliant_tools.*", None, ("production.view", "compliance.view")),  # calculators
    ("compliant.compliant_api.update_profile", None, "compliance.manage"),
    # Excise (plan 2.1): lodging and setup are for people who run compliance.
    ("compliant.compliant_api.lodge_excise_period", None, "compliance.manage"),
    ("compliant.compliant_api.leave_out_late_sale", None, "compliance.manage"),
    ("compliant.compliant_api.answer_excise_credit", None, "compliance.manage"),
    ("compliant.compliant_api.put_back_late_sale", None, "compliance.manage"),
    ("compliant.compliant_api.update_excise_settings", None, "compliance.manage"),
    ("compliant.compliant_api.add_excise_rate", None, "compliance.manage"),
    ("compliant.compliant_api.save_excise_product", None, "compliance.manage"),
    ("compliant.compliant_api.set_excise_product_not_alcohol", None, "compliance.manage"),
    ("compliant.compliant_api.update_abv_rules", None, "compliance.manage"),
    ("compliant.compliant_api.update_np3_check_settings", None, "compliance.manage"),
    # Files on NP check evidence: attaching is recording, downloading is viewing.
    ("compliant.compliant_api.attach_np3_record_file", None, "compliance.record"),
    ("compliant.compliant_api.download_np3_record_file", _READ, "compliance.view"),
    ("compliant.compliant_verification.update_verification_registration", None, "compliance.manage"),  # 2.2
    # liquor licensing register (2.5): the log and check records are compliance.record
    ("compliant.compliant_licensing.add_log_entry", None, "compliance.record"),
    ("compliant.compliant_licensing.*", _READ, "compliance.view"),
    ("compliant.compliant_licensing.*", None, "compliance.manage"),
    ("compliant.compliant_api.create_alcohol_product", None, "compliance.manage"),
    ("compliant.compliant_pages.nz_alcohol_configuration", None, "compliance.manage"),
    ("compliant.compliant_pages.nz_alcohol_customs_settings", None, "compliance.manage"),
    ("compliant.compliant_cca_movements.*", _READ, "compliance.view"),
    ("compliant.compliant_cca_transfers.*", _READ, "compliance.view"),
    ("compliant.compliant_cca_transfers.add_destination", None, "compliance.manage"),
    ("compliant.compliant_cca_transfers.update_destination", None, "compliance.manage"),
    ("compliant.compliant_cca_transfers.*", None, "compliance.record"),
    ("compliant.compliant_audit_links.*", None, "compliance.manage"),  # reads too: AUDIT-CONNECT
    ("compliant.compliant_food_registrations.*", _READ, "compliance.view"),
    ("compliant.compliant_food_registrations.*", None, "compliance.manage"),
    ("compliant.compliant_wine.add_record", None, "compliance.record"),
    ("compliant.compliant_wine.report_problem", None, "compliance.record"),
    ("compliant.compliant_wine.add_consignment", None, "compliance.record"),
    ("compliant.compliant_wine.*", _READ, "compliance.view"),
    ("compliant.compliant_wine.*", None, "compliance.manage"),
    ("compliant.compliant_premises.*", _READ, "compliance.view"),
    ("compliant.compliant_premises.*", None, "compliance.manage"),
    ("compliant.*", _READ, "compliance.view"),
    ("compliant.*", None, "compliance.record"),
]

DENY = "deny"


def requirement_for(endpoint: str, method: str) -> object:
    """What ``endpoint`` requires for ``method``; ``DENY`` when no rule matches."""
    method = method.upper()
    for pattern, methods, requirement in POLICY:
        if methods is not None and method not in methods:
            continue
        if fnmatchcase(endpoint, pattern):
            return requirement
    return DENY


def allows(user, endpoint: str, method: str) -> bool:
    requirement = requirement_for(endpoint, method)
    if requirement == PUBLIC:
        return True
    if requirement in (DENY, PORTAL_SIGNED_IN) or user is None:
        return False
    if requirement == SIGNED_IN:
        return True
    required = requirement if isinstance(requirement, tuple) else (requirement,)
    return has_permission(user, *required)


def permissions_now(db, scope) -> frozenset[str] | None:
    """What the person's role allows, read again now; ``None`` when they can't sign in any more.

    For a write, once a lock that role changes wait for is held: an admin can take a permission away after the
    request was let in. Reads columns, so nothing already loaded in the session answers for them.
    """
    row = db.execute(
        select(User.role, User.custom_role_id, User.is_active, OrgRole.permissions)
        .select_from(User)
        .outerjoin(OrgRole, and_(OrgRole.id == User.custom_role_id, OrgRole.org_id == User.org_id))
        .where(User.id == scope.user_id, User.org_id == scope.org_id)
    ).one_or_none()
    if row is None or not row.is_active:
        return None
    if row.custom_role_id is None:
        held = ROLE_PERMISSIONS.get(row.role, frozenset())
    else:  # a custom role that can't be loaded gives nothing
        held = frozenset(row.permissions or ()) & GRANTABLE
    return held & SELECTED_PERMISSIONS if scope.mode == "selected" else held


def still_permitted(db, scope) -> bool:
    """Whether ``permissions_now`` still allows this request. True outside one, where no endpoint is asked for."""
    if not has_request_context():
        return True
    requirement = requirement_for(request.endpoint, request.method)
    held = permissions_now(db, scope)
    if held is None or requirement in (DENY, PORTAL_SIGNED_IN):
        return False
    if requirement in (PUBLIC, SIGNED_IN):
        return True
    return not held.isdisjoint(requirement if isinstance(requirement, tuple) else (requirement,))


_TOKEN_METHODS = frozenset({"GET", "HEAD"})


def token_scope_includes(endpoint: str, method: str, *, mcp: bool) -> bool:
    """Whether the ``bize.read`` scope reaches this route at all, whoever the person is.

    True for GET/HEAD on a public route, on the few signed-in routes in ``MCP_TOKEN_ENDPOINTS``, and
    on a route that is in the MCP catalogue (``mcp``: its OpenAPI operation is marked ``x-bize.mcp``)
    and whose rule names a view permission. Anything else is out of scope: deny by default, so a
    route with no overlay entry is never reachable with a token. The caller says whether the route
    is in the catalogue; the one source of that is the overlay, read by ``app.api.openapi``. The
    OpenAPI document reads this to say which operations take a token; ``token_access`` reads it to
    enforce the same thing.
    """
    if method.upper() not in _TOKEN_METHODS:
        return False
    requirement = requirement_for(endpoint, method)
    if requirement == PUBLIC or endpoint in MCP_TOKEN_ENDPOINTS:
        return True
    if not mcp or requirement in (DENY, PORTAL_SIGNED_IN, SIGNED_IN):
        return False
    required = requirement if isinstance(requirement, tuple) else (requirement,)
    return bool(READ_PERMISSIONS.intersection(required))


def token_access(user, endpoint: str, method: str, *, mcp: bool) -> str:
    """How a request authenticated with an assistant token fares against the policy.

    ``"ok"``: public, the token user's own identity, or a catalogue read route whose view permission
    the person holds. ``"out_of_scope"``: a write method, a route outside the MCP catalogue, or one
    that names no view permission (``users.manage``, ``settings.manage``, signed-in-only pages,
    anything unclassified). ``"denied"``: a view route the person's own role does not hold.
    """
    if not token_scope_includes(endpoint, method, mcp=mcp):
        return "out_of_scope"
    requirement = requirement_for(endpoint, method)
    if requirement == PUBLIC or endpoint in MCP_TOKEN_ENDPOINTS:
        return "ok"
    required = requirement if isinstance(requirement, tuple) else (requirement,)
    readable = READ_PERMISSIONS.intersection(required)
    return "ok" if has_permission(user, *readable) else "denied"


def in_mcp_catalogue(app, endpoint: str, rule: str | None, method: str) -> bool:
    """Whether this endpoint, URL rule and method are an ``x-bize.mcp`` operation of ``app``.

    The set is built once at app start (``app.extensions["mcp_operations"]``, from the OpenAPI
    overlay). An app without one has an empty catalogue, so tokens reach nothing but the
    always-allowed routes. HEAD is answered as GET, as the OpenAPI document describes it.
    """
    method = method.upper()
    key = (endpoint, rule, "GET" if method == "HEAD" else method)
    return key in app.extensions.get("mcp_operations", frozenset())


def setup_access_policy(app) -> None:
    """Enforce ``POLICY`` for signed-in users. Register after tenant context."""

    @app.context_processor
    def _inject_can():
        user = getattr(g, "current_user", None)
        return {"can": lambda *perms: has_permission(user, *perms)}

    @app.before_request
    def enforce_access_policy():
        user = getattr(g, "current_user", None)
        endpoint = request.endpoint
        if user is None or not endpoint:
            return None
        if access_expired(user) and requirement_for(endpoint, request.method) != PUBLIC:
            # Time-limited access (e.g. an Auditor) has ended: end the session too.
            logger.info("access_expired_session_ended", user_id=str(user.id))
            session.clear()  # nosemgrep: bize-session-clear-without-rotate
            session.modified = True
            return jsonify({"error": "Your access to this organisation has ended.", "code": "access_expired"}), 401
        if getattr(g, "auth_via", None) == "mcp":
            rule = request.url_rule.rule if request.url_rule is not None else None
            mcp = in_mcp_catalogue(current_app, endpoint, rule, request.method)
            verdict = token_access(user, endpoint, request.method, mcp=mcp)
            if verdict == "out_of_scope":
                logger.warning("mcp.out_of_scope", endpoint=endpoint, method=request.method, user_id=str(user.id))
                response = jsonify({"error": "insufficient_scope"})
                response.status_code = 403
                response.headers["WWW-Authenticate"] = 'Bearer error="insufficient_scope", scope="bize.read"'
                return response
            permitted = verdict == "ok"
        else:
            permitted = allows(user, endpoint, request.method)
        if permitted:
            return None

        requirement = requirement_for(endpoint, request.method)
        if requirement == DENY:
            logger.error("access_policy_unclassified_endpoint", endpoint=endpoint, method=request.method)
        else:
            logger.warning(
                "access_denied",
                reason="missing_permission",
                endpoint=endpoint,
                required=list(requirement) if isinstance(requirement, tuple) else requirement,
                user_role=getattr(user.role, "value", None),
                user_id=str(user.id),
            )
        is_api = request.path.startswith(("/api/", "/auth/", "/org")) or request.is_json
        if request.method == "GET" and not is_api and request.accept_mimetypes.accept_html:
            # A page the role can't use: send them to the dashboard, which every role has.
            return redirect("/core/dashboard?denied=1")
        return jsonify({"error": "You don't have permission to do this.", "code": "permission_denied"}), 403
