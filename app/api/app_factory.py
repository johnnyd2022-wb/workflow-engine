"""Flask application factory"""

import json
import os
import re

import requests
from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory, session
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix

from app.api.middleware.session_security import setup_session_security
from app.api.middleware.tenant_context import setup_tenant_context
from app.api.routes.auth_routes import auth_bp, invite_bp
from app.api.routes.org_routes import org_bp, people_pages
from app.core.security import csp
from app.core.security.access_policy import setup_access_policy
from app.core.security.two_factor_policy import resolve_require_admin_2fa, setup_two_factor_policy
from app.core.services.product_images import MAX_UPLOAD_BYTES
from app.observability import (
    configure_logging,
    configure_metrics,
    configure_sql_profile,
    configure_tracing,
    get_logger,
    setup_observability,
)
from app.utils.config_loader import config

# Assets under /ui/shared that the logged-out landing page needs. Everything else in that
# directory stays authenticated. password-policy.js is only a thin client for
# /auth/password-policy-check, which is itself public (auth_routes.py) because signup must
# call it before a session exists — gating the script but not its endpoint left the signup
# form with no live password guidance at all. Add here only for assets a logged-out page
# genuinely loads, and only when the asset is not org-specific: these bytes are
# world-readable.
# actions.js: the landing page and the public print pages need it before anyone signs in (GL-S03).
PUBLIC_UI_SHARED_FILES = frozenset({"password-policy.js", "actions.js"})
MAX_TELEMETRY_QUERY_BYTES = 8192


def create_app():
    """Create and configure Flask application"""
    configure_logging(config)
    logger = get_logger(__name__)

    # Get the path to app/ui/templates for shared components
    current_file = os.path.abspath(__file__)  # app/api/app_factory.py
    api_dir = os.path.dirname(current_file)  # app/api/
    app_dir = os.path.dirname(api_dir)  # app/
    ui_templates_dir = os.path.join(app_dir, "ui", "templates")

    # Set the app's template folder to the shared templates directory
    # Flask will also search blueprint template folders automatically
    app = Flask(__name__, template_folder=ui_templates_dir)

    # Enforce max request body for uploads, to avoid memory spikes under load. Must be the
    # LARGEST of every feature's own upload cap (evidence, process-docs, ...) — a smaller
    # global value here silently truncates a larger per-feature limit before that feature's
    # own size check ever runs, turning its configured/advertised max into dead config.
    upload_limit_mb_attrs = ("evidence_max_file_size_mb", "process_docs_max_file_size_mb")
    upload_limits_mb = [getattr(config, attr) for attr in upload_limit_mb_attrs if hasattr(config, attr)]
    if upload_limits_mb:
        app.config["MAX_CONTENT_LENGTH"] = max(upload_limits_mb) * 1024 * 1024

    # Session cookies and CSRF tokens require a stable, private key in every environment.
    # Publicly reachable test deployments must never fall back to a known development key.
    app.secret_key = config.session_secret_key

    # Xero tokens and 2FA backup codes at rest are sealed under deployment secrets in every environment
    # (the environment, else KeePassXC on local and test). Resolve them now so a missing key stops
    # startup: inside XeroOAuthService.decrypt the error would be swallowed into XeroTokenExpiredError,
    # and _refresh_token would then invalidate every stored token.
    if config.crm_enabled:
        config.xero_token_secret
    config.backup_code_encryption_key

    # Configure session cookies for production security
    # CRITICAL: Always use Secure=True (HTTPS is used in both local dev and production)
    # This prevents session cookies from being sent over unencrypted connections
    app.config["SESSION_COOKIE_SECURE"] = config.getboolean("app", "session_cookie_secure", fallback=True)
    app.config["SESSION_COOKIE_HTTPONLY"] = True  # Prevent XSS attacks by blocking JavaScript access
    app.config["SESSION_COOKIE_SAMESITE"] = (
        "Lax"  # Lax: blocks cross-site POST/PUT/DELETE (CSRF) while allowing top-level GET navigations
    )
    app.config["SESSION_COOKIE_PATH"] = "/"  # Explicitly set cookie path to root
    # Align PERMANENT_SESSION_LIFETIME with default user session timeout (7 days default, max 30 days)
    app.config["PERMANENT_SESSION_LIFETIME"] = 30 * 24 * 3600  # 30 days (max session lifetime)
    app.config.setdefault("ENFORCE_HTTPS", True)

    # Plan 0.2: admins must use 2FA. Only local/test may opt out (their scripted admin
    # logins have no authenticator); any other environment enforces it whatever the ini
    # says, so a copied config can't switch it off in production.
    app.config["REQUIRE_ADMIN_2FA"] = resolve_require_admin_2fa(
        config.environment, config.getboolean("app", "require_admin_2fa", fallback=True)
    )

    # Shared CI runners can step their wall clock backwards by a few seconds. Keep this
    # bounded workaround test-only so deployed session expiry remains strictly enforced.
    if config.environment == "test":
        from app.api.session_interface import ClockSkewTolerantTestSessionInterface

        app.session_interface = ClockSkewTolerantTestSessionInterface()

    from app.core.cache import settings as cache_settings

    logger.info(
        "backend.transport",
        transport=config.backend_transport.mode,
        postgres_host=config.backend_transport.postgres_host(config.db_host),
        postgres_port=config.db_port,
        **cache_settings.describe(cache_settings.load(config)),
    )

    # Initialize rate limiter (IP-based)
    # Import limiter from auth_routes and initialize it with the app
    # Rate-limit counts must be shared by every gunicorn worker, or each limit is N x looser
    # (design review S4). test.ini/prod.ini name their Valkey; the password is VALKEY_PASSWORD.
    # No store with more than one worker logs an error and keeps MCP from being switched on.
    from app.api.ratelimit_store import configure_ratelimit
    from app.api.routes.auth_routes import limiter

    configure_ratelimit(app, limiter, config)
    app.limiter = limiter

    # Observability providers and automatic instrumentation are configured before
    # blueprint registration so request hooks and spans are available to all routes.
    configure_tracing(app, config)
    configure_metrics(config)
    # PERF-SQLPROF-CORE: attaches no listener at all unless sql_profile is counts or full.
    configure_sql_profile(app, config)
    if config.otel_enabled and config.grafana_data_enabled:
        try:
            from opentelemetry.instrumentation.requests import RequestsInstrumentor
            from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

            from app.core.db import engine

            SQLAlchemyInstrumentor().instrument(engine=engine)
            RequestsInstrumentor().instrument()
        except Exception:
            logger.exception("Failed to initialize OpenTelemetry auto-instrumentors")

    # CRITICAL: HTTPS Enforcement - Redirect all HTTP traffic to HTTPS
    # This ensures all connections are encrypted, preventing man-in-the-middle attacks.
    # Registered before the blueprints and the session and access checks, so none of them answers
    # over plain HTTP. Only the rate limiter is earlier.
    @app.before_request
    def force_https():
        """Redirect HTTP requests to HTTPS to ensure encrypted connections"""
        if not app.config.get("ENFORCE_HTTPS", True):
            return
        # Skip for healthcheck and static files
        # CRITICAL: Check if endpoint is None before calling methods on it
        if request.endpoint is None:
            return  # Skip if no endpoint (e.g., Chrome DevTools requests)

        if request.endpoint in ("healthcheck", "static", "serve_ui_shared") or (
            request.endpoint and request.endpoint.endswith(".static")
        ):
            return

        # Check if request is not secure (HTTP instead of HTTPS)
        if not request.is_secure:
            # Check for X-Forwarded-Proto header (used by reverse proxies like nginx)
            if request.headers.get("X-Forwarded-Proto") != "https":
                # Redirect to HTTPS version of the same URL
                url = request.url.replace("http://", "https://", 1)
                return redirect(url, code=301)

    # Register multi-tenant blueprints
    from app.features.phone_app.hand_back import hand_back_bp
    from app.features.phone_app.home_screen import home_screen_bp

    app.register_blueprint(hand_back_bp)
    app.register_blueprint(home_screen_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(invite_bp)
    from app.features.google_sign_in.oidc import setup_google_oidc
    from app.features.google_sign_in.routes import google_auth_bp

    setup_google_oidc(app, config)
    app.register_blueprint(google_auth_bp)
    from app.features.passkeys.config import setup_passkeys
    from app.features.passkeys.routes.login_routes import passkey_login_bp
    from app.features.passkeys.routes.manage_routes import passkeys_bp

    setup_passkeys(app, config)
    app.register_blueprint(passkeys_bp)
    app.register_blueprint(passkey_login_bp)

    @app.context_processor
    def _inject_google_sign_in():
        return {
            "csp_nonce": csp.csp_nonce,
            "google_sign_in_enabled": app.config.get("GOOGLE_SIGN_IN_ENABLED", False),
            "passkeys_enabled": app.config.get("PASSKEYS_ENABLED", False),
            "support_email": config.support_email,
        }

    app.register_blueprint(org_bp)
    app.register_blueprint(people_pages)

    from app.ui.legal import legal_bp

    app.register_blueprint(legal_bp)

    # Register core blueprint
    from app.core.backend.backend import core_bp

    app.register_blueprint(core_bp)
    from app.core.attention import attention_bp  # features' "needs attention" items (Home, Notifications)

    app.register_blueprint(attention_bp)
    # Real time through Pulse: tickets and a self-ping (spec .agents/specs/pulse.md).
    from app.core.realtime.routes import bp as realtime_bp

    app.register_blueprint(realtime_bp)
    # Go-live stocktake (plan 1.3), kept out of core_bp / backend.py.
    from app.core.backend.go_live import go_live_bp

    app.register_blueprint(go_live_bp)
    # GL-P02: quality hold and release on a lot.
    from app.features.inventory.lot_holds_routes import lot_holds_bp

    app.register_blueprint(lot_holds_bp)
    # GL-P10: download every record the business holds as one ZIP.
    from app.features.data_export.routes import bp as data_export_bp

    app.register_blueprint(data_export_bp)
    from app.features.account_closure.routes import bp as account_closure_bp

    app.register_blueprint(account_closure_bp)  # ACCOUNT-CLOSE
    from app.features.billing.routes import bp as billing_bp

    app.register_blueprint(billing_bp)  # BILLING-INVOICES
    # GL-P03: product recall cases (on operational cases).
    from app.features.recalls.routes import bp as recalls_bp

    app.register_blueprint(recalls_bp)
    # Getting started (GL-P09): the guided first-day path.
    from app.core.backend.getting_started import getting_started_bp

    app.register_blueprint(getting_started_bp)
    # Record a production step: the Production overview's main button (go-live UX blocker).
    from app.features.execution.record_step import record_step_bp

    app.register_blueprint(record_step_bp)

    # Stock locations and moves (plan 2.1), kept out of core_bp / backend.py.
    from app.features.inventory.stock_locations import stock_locations_bp

    app.register_blueprint(stock_locations_bp)
    # Stocktakes (plan 2.6).
    from app.features.inventory.stocktake import stocktake_bp

    app.register_blueprint(stocktake_bp)

    from app.features.contract_manufacturing.routes import (
        materials,  # noqa: F401 -- staff material routes
        portal_staff,  # noqa: F401 -- registers staff sharing routes
    )
    from app.features.contract_manufacturing.routes.orders import bp as contracts_bp
    from app.features.contract_manufacturing.routes.portal import bp as contract_portal_bp
    from app.features.contract_manufacturing.services.stock_guard import register_material_stock_guard

    app.register_blueprint(contracts_bp)
    app.register_blueprint(contract_portal_bp)
    register_material_stock_guard()
    materials.install_material_request_guard(app)

    # The auditor's side of evidence pack links (WB AUDIT-CONNECT): public, no session.
    from app.features.audit_pack.routes.public import bp as audit_pack_bp

    app.register_blueprint(audit_pack_bp)

    from app.features.planning.routes import planning_bp

    app.register_blueprint(planning_bp)

    from app.features.sites.routes import sites_bp

    app.register_blueprint(sites_bp)

    from app.features.site_transfers.routes import site_transfers_bp

    app.register_blueprint(site_transfers_bp)

    from app.features.costing.routes import costing_bp

    app.register_blueprint(costing_bp)

    # Public MCP 8.2b: the app is the OAuth authorization server for AI assistants, and serves the
    # org's switch and connected-apps API. Always mounted; each org is off until an admin turns it on.
    from app.features.mcp_oauth.routes import mcp_bp, oauth_bp, pages_bp

    app.register_blueprint(oauth_bp)
    app.register_blueprint(mcp_bp)
    app.register_blueprint(pages_bp)  # 8.2e: Settings -> AI assistants

    # Producer Hub (spec .agents/specs/producer-hub.md): always mounted; every request is gated by
    # the org's entitlement, its rollout switches and the person's live membership.
    from app.features.hub.routes import hub_api, hub_pages, hub_public

    app.register_blueprint(hub_api)
    app.register_blueprint(hub_pages)
    app.register_blueprint(hub_public)

    # Public MCP 8.2f: the API's own OpenAPI 3.1 description, narrowed to what each caller may reach.
    from app.api.openapi.routes import openapi_bp

    app.register_blueprint(openapi_bp)

    # Register process templates blueprint (always on — exposure is gated per-org,
    # per-request by ComplianceProfile inside the routes, not by a static config flag;
    # see .agents/specs/process_templates.md's "no new feature flag" ASSUMPTION).
    from app.features.process_templates.process_templates_bp import (
        create_process_templates_blueprint,
    )

    app.register_blueprint(create_process_templates_blueprint())

    # Optional product areas must never prevent Core from starting. A malformed optional
    # module is logged and omitted from the shell rather than taking down every tenant.
    crm_available = False
    if config.crm_enabled:
        try:
            from app.features.crm.crm_bp import create_crm_blueprint

            app.register_blueprint(create_crm_blueprint())
        except Exception:
            logger.exception("optional_product_unavailable", product="crm")
        else:
            crm_available = True
            from app.features.tastings.routes.tasting_routes import bp as tastings_bp

            app.register_blueprint(tastings_bp)

    # Compliant is a separately mounted, feature-gated product area.  Its checks register
    # with CoreChecksRunner only when this flag is on; core remains usable without it.
    compliant_available = False
    if config.compliant_enabled:
        try:
            from app.features.compliant.compliant_bp import create_compliant_blueprint

            app.register_blueprint(create_compliant_blueprint())
        except Exception:
            logger.exception("optional_product_unavailable", product="compliant")
        else:
            compliant_available = True

    app.extensions["product_availability"] = {
        "crm": crm_available,
        "compliant": compliant_available,
    }

    # Always mount history/recovery routes; ordinary feature access is gated per request.
    operational_cases_available = False
    try:
        from app.features.operational_cases.operational_cases_bp import create_operational_cases_blueprint

        app.register_blueprint(create_operational_cases_blueprint())
    except Exception:
        logger.exception("optional_product_unavailable", product="operational_cases")
    else:
        operational_cases_available = True
    app.extensions["product_availability"]["operational_cases"] = operational_cases_available

    # Serve shared UI files (JavaScript and CSS) (register before middleware)
    @app.route("/ui/shared/<path:filename>")
    @limiter.exempt
    def serve_ui_shared(filename):
        """Serve shared UI files (JS/CSS): authenticated by default, public by allowlist.

        Auth is enforced inside the view rather than via @requires_auth so the allowlist
        can be honoured. A 401 here would be turned into a 302 to "/" by the global 401
        handler, so a gated script returns HTML and the browser refuses to execute it —
        which is exactly the bug this allowlist fixes for password-policy.js.
        """
        from flask import abort
        from werkzeug.security import safe_join

        if filename not in PUBLIC_UI_SHARED_FILES and (not hasattr(g, "current_user") or not g.current_user):
            logger.warning(
                "access_denied",
                reason="unauthenticated",
                path=request.path,
                method=request.method,
            )
            abort(401, description="Authentication required")

        # Path traversal protection: reject filenames with .. or /
        if ".." in filename or "/" in filename or "\\" in filename:
            abort(400, "Invalid filename")

        # Extension whitelist for security
        allowed_extensions = {".js", ".css"}
        if not any(filename.lower().endswith(ext) for ext in allowed_extensions):
            abort(400, "Invalid file type")

        # Calculate path: app_factory.py is in app/api/
        # Go up 3 levels: app/api/ -> app/ -> project_root/
        # Then join with app/ui/shared
        current_file = os.path.abspath(__file__)  # full path to app/api/app_factory.py
        api_dir = os.path.dirname(current_file)  # app/api/
        app_dir = os.path.dirname(api_dir)  # app/
        project_root = os.path.dirname(app_dir)  # project root
        shared_dir = os.path.join(project_root, "app", "ui", "shared")

        # Use safe_join for validation only (not for file access)
        safe_path = safe_join(shared_dir, filename)
        if safe_path is None:
            abort(400, "Invalid filename")

        # File serving must be done exclusively via send_from_directory
        from werkzeug.exceptions import NotFound

        try:
            response = send_from_directory(shared_dir, filename)
            # Set explicit Content-Type headers
            if filename.endswith(".js"):
                response.headers["Content-Type"] = "application/javascript; charset=utf-8"
            elif filename.endswith(".css"):
                response.headers["Content-Type"] = "text/css; charset=utf-8"
            # X-Content-Type-Options is set globally in after_request handler
            return response
        except (FileNotFoundError, NotFound):
            # Missing static file - log at info level (not error). On this Werkzeug pin,
            # send_from_directory raises NotFound (an HTTPException), not
            # FileNotFoundError, for a missing file — both are caught here so a missing
            # asset 404s instead of falling into the generic 500 handler below (shell
            # review, .agents/reports/shell/e2e-playwright.md).
            logger.info(f"Static file not found: {filename} from {shared_dir}")
            abort(404, "File not found")
        except Exception:
            # Unexpected exception - log at exception level
            logger.exception(f"Unexpected error serving static file: {filename}")
            abort(500, "Internal server error")

    def _telemetry_response(upstream_base, endpoint_path, data_enabled):
        """Forward a constrained telemetry payload to one configured collector endpoint."""
        if not config.rum_enabled or not data_enabled:
            return jsonify({"error": "Telemetry disabled"}), 404

        upstream_url = f"{upstream_base.rstrip('/')}/{endpoint_path.lstrip('/')}"
        query = request.query_string
        if len(query) > MAX_TELEMETRY_QUERY_BYTES or any(byte < 32 or byte >= 127 for byte in query):
            return jsonify({"error": "Invalid telemetry query"}), 400
        if query:
            upstream_url = f"{upstream_url}?{query.decode('ascii')}"

        allowed_headers = {
            "accept",
            "content-encoding",
            "content-type",
            "user-agent",
            "x-requested-with",
        }
        outbound_headers = {
            header: value
            for header, value in request.headers.items()
            if header.lower() in allowed_headers or header.lower().startswith("x-posthog-")
        }

        try:
            upstream_response = requests.request(
                method=request.method,
                url=upstream_url,
                headers=outbound_headers,
                data=request.get_data(),
                allow_redirects=False,
                timeout=(3.05, 15),
            )
        except requests.RequestException:
            logger.exception("Telemetry proxy request failed")
            return jsonify({"error": "Telemetry collector unavailable"}), 503

        response_headers = [
            (header, value)
            for header, value in upstream_response.headers.items()
            if header.lower() in {"cache-control", "content-type", "etag"}
        ]
        return Response(upstream_response.content, status=upstream_response.status_code, headers=response_headers)

    # Intentionally public, rate-limited: the browser posts CSP violation reports with no
    # session or CSRF token. Only the directive, the blocked origin and path, the page path
    # and a 40-character sample are logged (app/core/security/csp.py).
    # Keyed on the address alone: the default key reads a JSON body for an email, which here
    # would read the whole body before the size check below.
    @app.post(csp.REPORT_PATH)  # nosemgrep: route-missing-requires-auth
    @limiter.limit("60 per minute", key_func=get_remote_address)
    def csp_report():
        # Read no more than a report can be: a declared oversized body is refused unread, and an
        # undeclared one is read only to one byte past the limit (which parse_report then drops).
        if (request.content_length or 0) > csp.MAX_REPORT_BYTES:
            return "", 413
        raw = request.stream.read(csp.MAX_REPORT_BYTES + 1)
        for violation in csp.parse_report(raw):
            logger.warning("csp_violation", **violation)
        return "", 204

    # Intentionally public, rate-limited ingest endpoint for browser RUM (Faro); the
    # browser has no session-authenticated way to call this before/during page load.
    @app.post("/telemetry")  # nosemgrep: route-missing-requires-auth
    @limiter.limit("120 per minute", key_func=get_remote_address)
    def ingest_faro_telemetry():
        """Accept Faro's fixed collect endpoint without exposing a general HTTP proxy."""
        return _telemetry_response(config.rum_faro_upstream, "collect", config.grafana_data_enabled)

    def _posthog_telemetry_upstream(endpoint: str):
        """Return the dedicated PostHog ingestion service for an SDK endpoint."""
        normalized = endpoint.strip("/")
        if normalized in {"e", "i/v0/e"}:
            return config.rum_posthog_capture_upstream, f"{normalized}/"
        if normalized == "s":
            return config.rum_posthog_replay_upstream, "s/"
        if normalized == "flags":
            return config.rum_posthog_feature_flags_upstream, "flags/"
        # Static SDK assets (e.g. the lazy-loaded session-recording recorder)
        # are Django-served files, unlike the array/config endpoint below.
        if normalized.startswith("static/"):
            return config.rum_posthog_upstream, normalized
        return None

    # Intentionally public, rate-limited ingest/config endpoint for browser RUM (PostHog
    # SDK); same reasoning as the Faro telemetry route above.
    @app.route("/telemetry/posthog/<path:endpoint>", methods=["GET", "POST"])  # nosemgrep: route-missing-requires-auth
    @limiter.limit("120 per minute", key_func=get_remote_address)
    def ingest_posthog_telemetry(endpoint):
        """Forward only the PostHog SDK endpoints required by the browser bundle."""
        if not config.rum_enabled or not config.posthog_data_enabled:
            return jsonify({"error": "Telemetry disabled"}), 404
        normalized = endpoint.strip("/")
        # Self-hosted PostHog's Django app has no route for this SDK asset
        # (it's cloud/CDN-only infrastructure); requests fall through to its
        # login-redirect catch-all. The SDK loads this as a <script> tag and
        # only reads one thing from the resulting global (`sessionRecording`,
        # checked truthy) before it will ever arm the recorder, so synthesize
        # the minimal shape as executable JS rather than proxy to a route
        # that doesn't exist.
        config_match = re.fullmatch(r"array/([^/]+)/config(?:\.js)?", normalized)
        if config_match:
            token = json.dumps(config_match.group(1))
            remote_config = json.dumps({"sessionRecording": {}, "supportedCompression": ["gzip-js"]})
            script = (
                "window._POSTHOG_REMOTE_CONFIG = window._POSTHOG_REMOTE_CONFIG || {};"
                f"window._POSTHOG_REMOTE_CONFIG[{token}] = {{config: {remote_config}}};"
            )
            return Response(script, mimetype="application/javascript")
        target = _posthog_telemetry_upstream(endpoint)
        if target is None:
            return jsonify({"error": "Unknown telemetry endpoint"}), 404
        upstream_base, endpoint_path = target
        return _telemetry_response(upstream_base, endpoint_path, config.posthog_data_enabled)

    # Global 401 handler: clear session; redirect browser requests, return JSON for API calls.
    # This dual-mode behavior is intentional (SPA + API usage): browser GETs redirect to login,
    # API/auth calls get JSON so the client can show errors and avoid redirect loops.
    @app.errorhandler(401)
    def handle_unauthorized(e):
        if request.path.startswith("/auth/") and request.method != "GET":
            return jsonify({"error": "Authentication required", "message": "Session expired or not authenticated"}), 401
        accepts_html = "text/html" in (request.headers.get("Accept") or "")
        is_static_asset = request.path.startswith("/static/")
        is_likely_page = (
            request.method == "GET"
            and not request.path.startswith("/api/")
            and not request.path.startswith("/auth/")
            and not is_static_asset
        )
        if accepts_html or is_likely_page:
            return redirect("/", code=302)
        return jsonify({"error": "Authentication required", "message": "Session expired or not authenticated"}), 401

    # Set up middleware
    from app.features.contract_manufacturing.portal_security import setup_portal_security

    setup_portal_security(app)
    setup_tenant_context(app)
    # After tenant context: the policy reads g.current_user.
    setup_two_factor_policy(app)
    # After tenant context: reads g.current_user. Every endpoint must be in POLICY.
    from app.core.security.staff_site_policy import setup_staff_site_policy
    from app.core.security.staff_site_recheck import setup_staff_site_recheck

    setup_staff_site_policy(app)
    setup_staff_site_recheck(app)
    # Design review S1: the token rule enforces the MCP catalogue. Built once, after every
    # blueprint is registered, from the same overlay flags the OpenAPI document publishes.
    from app.api.openapi.document import mcp_operations

    app.extensions["mcp_operations"] = mcp_operations(app)
    setup_access_policy(app)
    from app.features.sites.routes import install_site_request_validation

    install_site_request_validation(app)
    setup_session_security(app)
    setup_observability(app)
    from app.api.error_pages import register_error_pages

    register_error_pages(app)  # GL-C04: 404/500 say how to get help, with a reference

    # CRITICAL: Security Headers - Add security headers to all responses
    # These headers protect against various attack vectors (XSS, clickjacking, MIME sniffing, etc.)
    @app.after_request
    def set_security_headers(response):
        """Set security headers on all responses to protect against common attacks"""
        # Prevent MIME type sniffing (forces browsers to respect Content-Type)
        response.headers["X-Content-Type-Options"] = "nosniff"

        # An in-app htmx navigation gets the page's CSS and scripts inside #page-content
        # (shared/base_spa.html); a full load gets them in <head> and at the end of <body>.
        if response.mimetype == "text/html":
            response.vary.update(("HX-Boosted", "HX-Target"))

        # Prevent clickjacking: DENY by default; SAMEORIGIN for process-docs download and the
        # landing diagram (embedded as an iframe on the landing page).
        path = (request.path or "").strip()
        if ("/api/core/process-docs/" in path and path.rstrip("/").endswith("/download")) or path == "/landing-diagram":
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        else:
            response.headers["X-Frame-Options"] = "DENY"

        # Enable XSS protection in older browsers (modern browsers have better built-in protection)
        response.headers["X-XSS-Protection"] = "1; mode=block"

        # Content Security Policy - balance security with functionality
        # /landing-diagram is a self-contained bundled app that unpacks base64 assets into blob URLs
        # at runtime, so it needs blob: in script-src, style-src, and font-src.
        if path == "/landing-diagram":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self' blob:; "
                "style-src 'self' 'unsafe-inline' blob:; "
                "font-src 'self' blob:; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
                "img-src 'self' data: blob:; "
                "connect-src 'self' blob:"
            )
        else:
            # GL-S03: the nonce policy is enforced; report-only remains for regression telemetry.
            framable = response.headers.get("X-Frame-Options") == "SAMEORIGIN"
            nonce = csp.csp_nonce()
            connect = csp.realtime_connect_sources()
            # Producer Hub story pages set this to their fixed embed hosts; empty everywhere else.
            frame_src = tuple(g.pop("csp_frame_src", ()) or ())  # popped: g can outlive a request in tests
            response.headers["Content-Security-Policy"] = csp.enforced_policy(
                nonce, framable=framable, connect=connect, frame_src=frame_src
            )
            if response.mimetype == "text/html":
                response.headers["Content-Security-Policy-Report-Only"] = csp.report_only_policy(
                    nonce, framable=framable, connect=connect, frame_src=frame_src
                )

        # HSTS (HTTP Strict Transport Security) - Force HTTPS for 1 year
        # This prevents protocol downgrade attacks and cookie hijacking
        # includeSubDomains ensures all subdomains also use HTTPS
        if request.is_secure or request.headers.get("X-Forwarded-Proto") == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        return response

    @app.before_request
    def limit_product_image_upload():
        if request.endpoint == "core.put_workflow_product_image":
            # Set the limit before Flask-WTF reads the multipart form.
            request.max_content_length = MAX_UPLOAD_BYTES + 64 * 1024

    # CRITICAL: CSRF Protection - Protect against Cross-Site Request Forgery attacks
    # Flask-WTF validates mutating requests; SPA sends token via X-CSRFToken (see base_spa.html + core-api.js).
    app.config.setdefault("WTF_CSRF_HEADERS", ["X-CSRFToken", "X-CSRF-Token"])
    try:
        from flask_wtf.csrf import CSRFProtect

        csrf = CSRFProtect(app)
        # Session-cookie JSON auth API (/auth/*): integration tests and API clients POST JSON without
        # a CSRF header. The SPA may still send X-CSRFToken; exemption only skips validation.
        # SameSite=Strict on the session cookie limits cross-site cookie use in browsers.
        for endpoint, view in app.view_functions.items():
            if (
                endpoint.startswith("auth.")
                and endpoint not in {"auth.enroll_2fa", "auth.enable_2fa", "auth.disable_2fa"}
            ) or endpoint in {
                "ingest_faro_telemetry",
                "ingest_posthog_telemetry",
                "csp_report",
                "crm.xero_webhook.receive",  # Xero signs the raw body. No session is used.
                # Public MCP 8.2b: an assistant calls these with no cookie and no session, so there
                # is nothing for a forged cross-site request to ride on. The consent form
                # (oauth.authorize_decision) is NOT here: it is an ordinary CSRF-protected form.
                "oauth.register",
                "oauth.token",
                "oauth.revoke",
                # An auditor opening an evidence pack link has no session; the link's token is the permission.
                "audit_pack.details",
                "audit_pack.file",
            }:
                csrf.exempt(view)

        from flask_wtf.csrf import CSRFError

        @app.errorhandler(CSRFError)
        def handle_csrf_error(e):
            # GL-U03: a write from a page whose session has ended fails CSRF before it reaches the
            # sign-in check (the CSRF secret went with the session). Say "signed out", as a 401
            # would, so the page offers to sign in again. A signed-in session with a stale token
            # (it signed in again in another tab) gets code "csrf", so the page can fetch a fresh
            # token from /auth/csrf-token and retry. Public forms (sign-in, Google sign-in, invite
            # acceptance) and the customer portal keep Flask-WTF's own 400: nobody was signed in.
            from app.core.security.access_policy import PUBLIC, requirement_for

            if request.path.startswith("/portal") or requirement_for(request.endpoint or "", request.method) == PUBLIC:
                return e
            if not session.get("user_id"):
                return jsonify(
                    {
                        "error": "Session expired or not authenticated",
                        "message": "Session expired or not authenticated",
                        "code": "signed_out",
                    }
                ), 401
            return jsonify({"error": e.description, "code": "csrf"}), 400
    except ImportError:
        # Unsafe to run session-backed mutating APIs without CSRF outside local dev / CI test.
        if config.environment not in ("local", "test"):
            raise RuntimeError(
                "Flask-WTF is required in this environment for CSRF protection. Install with: pip install Flask-WTF"
            ) from None
        logger.error(
            "Flask-WTF not installed — CSRF protection disabled (allowed only for local/test). "
            "Install with: pip install Flask-WTF"
        )

        @app.context_processor
        def _csrf_token_placeholder():
            def csrf_token():
                return ""

            return dict(csrf_token=csrf_token)

    from app.ui.navigation import nav_context

    app.context_processor(nav_context)

    @app.context_processor
    def _inject_feature_flags():
        product_availability = app.extensions["product_availability"]
        crm_available = bool(product_availability["crm"])
        compliant_available = bool(product_availability["compliant"])
        # Per-org Compliant entitlement for the sidebar. Reuse the value the compliant
        # blueprint's before_request cached on g for /compliant* requests — but ONLY when
        # it was cached for THIS request's org (g.compliant_subscribed_org), since a
        # reused Flask app context can carry a prior request's g attributes. On any other
        # page, compute it once when there is a tenant context. The nav item shows iff the
        # deployment flag AND the org's subscription are both on.
        org_id = getattr(g, "current_org_id", None)
        if getattr(g, "compliant_subscribed_org", None) == org_id and org_id is not None:
            compliant_subscribed = bool(getattr(g, "compliant_subscribed", False))
        elif org_id and compliant_available:
            from app.core.db import db_session
            from app.core.security.entitlements import org_has_feature

            try:
                compliant_subscribed = org_has_feature(db_session(), org_id, "compliant")
            except Exception:
                # This runs on *every* rendered page. A failed entitlement lookup (DB
                # blip, table missing mid-migration) must degrade to "no Compliance nav",
                # never 500 an unrelated page. The gate on /compliant* still enforces.
                logger.warning("compliant_subscription_check_failed", org_id=str(org_id))
                compliant_subscribed = False
        else:
            compliant_subscribed = False

        cases_available = bool(
            org_id and product_availability["operational_cases"] and config.operational_cases_enabled
        )

        # Producer Hub tab: entitlement, rollout switch, hub.access, not an Auditor, not suspended.
        hub_visible = False
        user = getattr(g, "current_user", None)
        if org_id and user is not None:
            from app.core.db import db_session
            from app.features.hub.services.membership import hub_tab_visible

            try:
                hub_visible = hub_tab_visible(db_session(), user)
            except Exception:
                # Runs on every page: a failed lookup hides the tab, never 500s the page.
                logger.warning("hub_tab_check_failed", org_id=str(org_id))
                hub_visible = False

        return dict(
            operational_cases_available=cases_available,
            crm_enabled=crm_available,
            compliant_enabled=compliant_available,
            compliant_subscribed=bool(compliant_subscribed),
            hub_visible=hub_visible,
            rum_enabled=config.rum_enabled,
            grafana_data_enabled=config.grafana_data_enabled,
            posthog_data_enabled=config.posthog_data_enabled,
            rum_collector_url=config.rum_collector_url,
            rum_sample_rate=config.rum_sample_rate,
            rum_mask_inputs=config.rum_mask_inputs,
            rum_posthog_api_key=config.rum_posthog_api_key,
            rum_user_id=getattr(g, "user_id", None),
            rum_org_id=getattr(g, "org_id", None),
        )

    # Trust Cloudflare's forwarded headers (1 proxy hop)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    # Serve the unauthenticated JS/CSS bundles straight from the WSGI layer, before Flask
    # routing / logging / tracing / tenant middleware ever run. A full /core load pulls
    # ~65 of these; through the Flask routes each one is a full request cycle occupying a
    # gunicorn worker slot, which starves the slots and (behind a Cloudflare tunnel) 524s
    # the page. WhiteNoise turns each into a ~1ms stat + sendfile with ETag/Last-Modified,
    # so the CDN edge-caches them after the first hit and the origin stops being in the
    # asset path.
    #
    # Scope: /static/js, /static/css, /static/inventory, /static/img, /static/fonts (+ /crm/static/*
    # when CRM is on). /ui/shared (per-file auth gate) stays on its Flask route.
    # WhiteNoise falls through to the wrapped app for any path it has no file for, so the
    # traversal (400) / bad-extension (400) / 404 / filename-allowlist guards on every
    # route are untouched -- only the happy path (an existing, valid asset) is
    # short-circuited.
    #
    # IMPORTANT: WhiteNoise.add_files() recursively publishes *every* file beneath the
    # directory it is given -- it does not honour the Flask route's filename allowlist. So
    # the source dir handed to it must contain public assets only. `img/` qualifies (its
    # sole file is the allowlisted hero image). `inventory/` does NOT: it holds
    # server-rendered Jinja (add.html, dispose.html, view.html, ...) alongside the two
    # public assets. Those two live in the feature's `inventory_static/` dir, which holds
    # nothing else, and only that dir is exposed here -- still at the /static/inventory/
    # URL prefix, so no template or url_for() reference changes. The Flask
    # `serve_core_inventory_static` route stays as the fall-through with its hard-coded
    # two-file allowlist (defence in depth). inventory_static/ and img/ are served this
    # way (not via the Flask route) because the threaded test server was seen returning an
    # empty 200 for inventory-spa-header.css -> the browser retried to
    # ERR_TOO_MANY_RETRIES; WhiteNoise serves them the same robust way it serves js/css.
    from app.core.backend.public_static import PublicStaticFiles

    def _static_asset_headers(headers, path, url):
        # WhiteNoise bypasses Flask's after_request, so re-assert the header that matters
        # on a script/style response and pin the exact Cache-Control the Flask /static
        # routes emit (asserted byte-for-byte by tests/e2e/test_static_asset_security.py).
        headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=60"
        headers["X-Content-Type-Options"] = "nosniff"
        if os.path.isfile(path + ".gz"):
            stat = os.stat(path)
            headers["ETag"] = f'W/"{stat.st_mtime_ns:x}-{stat.st_size:x}"'

    app.wsgi_app = PublicStaticFiles(
        app.wsgi_app,
        add_headers_function=_static_asset_headers,
        # Re-scan the source dirs on each request only in local dev (edit-and-refresh);
        # in the Docker image the files are immutable, so scan once at boot.
        autorefresh=(config.environment == "local"),
    )
    from app.core.backend.static_assets import INVENTORY_STATIC_DIR, core_asset_directories

    _core_frontend = os.path.join(app_dir, "core", "frontend")
    for asset_dir in core_asset_directories("js"):
        app.wsgi_app.add_files(str(asset_dir), prefix="static/js/")
    for asset_dir in core_asset_directories("css"):
        app.wsgi_app.add_files(str(asset_dir), prefix="static/css/")
    app.wsgi_app.add_files(str(INVENTORY_STATIC_DIR), prefix="static/inventory/")
    app.wsgi_app.add_files(os.path.join(_core_frontend, "img"), prefix="static/img/")
    # Self-hosted webfonts (fonts.css): woff2 files plus their licence note, all public.
    app.wsgi_app.add_files(os.path.join(_core_frontend, "fonts"), prefix="static/fonts/")
    if crm_available:
        _crm_frontend = os.path.join(app_dir, "features", "crm", "frontend")
        app.wsgi_app.add_files(os.path.join(_crm_frontend, "js"), prefix="crm/static/js/")
        app.wsgi_app.add_files(os.path.join(_crm_frontend, "css"), prefix="crm/static/css/")

    return app
