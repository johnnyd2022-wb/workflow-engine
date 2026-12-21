import os
import sys

# Add parent directory to path so 'app' can be imported as a package
# This is needed when running app/app.py directly
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

import datetime
import gzip
import ssl

# Import xero client stuff here
import subprocess
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from flask import g, make_response, redirect, render_template, request, send_file, url_for

from app.api.app_factory import create_app
from app.core.security.permissions import requires_auth
from app.initialize import db_conn
from app.observability import get_logger
from app.utils.config_loader import config

# Create app using factory (blueprints are registered in create_app)
app = create_app()
LOGGER = get_logger(__name__)


def _development_ssl_context(cert_file: str, key_file: str) -> ssl.SSLContext:
    """Build the HTTPS context used by the Werkzeug development/test server.

    The E2E fixture uses the same TLS ceiling: Werkzeug's TLS 1.3 session-ticket
    shutdown can reset a connection after the page loads but before its CSS arrives.
    Production serves TLS at the proxy and does not use this context.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


# Log feature status from configuration
def log_feature_status():
    """Log configuration sections and values with ZERO maintenance required"""
    # Access the underlying ConfigParser object from config
    configparser_obj = config.config

    section_snapshot: dict[str, dict] = {}
    # Process each section dynamically - NO HARDCODED LOGIC
    for section_name in sorted(configparser_obj.sections()):
        section_snapshot[section_name] = {}

        for key, value in configparser_obj[section_name].items():
            # Convert snake_case to readable format
            # Handle boolean values (true/false) - ONLY check the value itself
            if value.lower() in ["true", "false"]:
                section_snapshot[section_name][key] = value.lower() == "true"
            else:
                # Hide sensitive information
                if any(sensitive_word in key.lower() for sensitive_word in ["password", "secret", "token", "key"]):
                    section_snapshot[section_name][key] = "***HIDDEN***"
                else:
                    section_snapshot[section_name][key] = value

    # Dynamically detect and log blueprint registrations by checking Flask app
    blueprints = []
    for blueprint_name, blueprint in app.blueprints.items():
        _ = blueprint
        # Skip the default Flask blueprints and only show custom blueprints
        if blueprint_name not in ["static", "url_defaults"]:
            blueprints.append(blueprint_name)

    LOGGER.info("feature_status", sections=section_snapshot, blueprints=blueprints)


# Call the logging function
log_feature_status()


@app.route("/")
def index():
    """Send signed-in visitors Home after the normal session checks."""
    if g.auth_via == "session":
        response = redirect(url_for("core.dashboard"))
    else:
        response = make_response(render_template("landing.html"))
    # Both the redirect and the landing page's CSRF token depend on this session.
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/favicon.ico")
def favicon():
    """Inline SVG favicon so browsers stop 404ing /favicon.ico on every page (base_spa
    also carries a <link rel=icon>, but auth/landing pages that don't extend it hit this)."""
    from flask import Response

    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
        "<rect width='32' height='32' rx='7' fill='#2DD4BF'/>"
        "<text x='16' y='23' font-size='19' text-anchor='middle' fill='#fff'"
        " font-family='system-ui,sans-serif' font-weight='700'>F</text></svg>"
    )
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


_LANDING_DIAGRAM = Path(__file__).resolve().parent / "ui/templates/biz-e-diagram-landing.html"


@lru_cache(maxsize=1)
def _compressed_landing_diagram(_mtime_ns: int, _size: int) -> tuple[bytes, str]:
    body = gzip.compress(_LANDING_DIAGRAM.read_bytes(), mtime=0)
    return body, sha256(body).hexdigest()


@app.route("/landing-diagram")
def landing_diagram():
    """Serve the static operational diagram embedded on the landing page."""
    encodings = request.accept_encodings
    if encodings["gzip"] > 0 and encodings["gzip"] >= encodings["identity"]:
        source = _LANDING_DIAGRAM.stat()
        body, etag = _compressed_landing_diagram(source.st_mtime_ns, source.st_size)
        response = send_file(
            BytesIO(body), mimetype="text/html", etag=etag, last_modified=source.st_mtime, max_age=3600
        )
        response.headers["Content-Encoding"] = "gzip"
    else:
        response = send_file(_LANDING_DIAGRAM, max_age=3600)
    response.cache_control.public = None
    response.cache_control.private = True
    response.vary.add("Accept-Encoding")
    return response


@app.route("/dashboard")
@requires_auth
def dashboard():
    """Alias for the core dashboard."""
    return redirect("/core/dashboard")


@app.route("/healthcheck")
def healthcheck():
    """Health check endpoint that verifies database connectivity"""
    try:
        # Test database connection
        connection, cursor = db_conn()

        # Run a simple PostgreSQL version query
        cursor.execute("SELECT version();")
        version = cursor.fetchone()

        # Close the connection
        cursor.close()
        connection.close()

        return {
            "status": "healthy",
            "database": "connected",
            "postgresql_version": version[0] if version else "unknown",
            "timestamp": datetime.datetime.now().isoformat(),
            "environment": config.environment,
        }, 200

    except Exception as e:
        return {
            "status": "unhealthy",
            "database": "disconnected",
            "error": str(e),
            "timestamp": datetime.datetime.now().isoformat(),
            "environment": config.environment,
        }, 503


## Initialize Database Calls ##


# Function to call the main() function from initialize.py
def initialize_database():
    python_executable = sys.executable
    initialize_script = "app/initialize.py"
    result = subprocess.run([python_executable, initialize_script], capture_output=True, text=True)

    if result.returncode != 0:
        LOGGER.error(
            "initialize_script_failed",
            return_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )
        raise Exception(f"Database initialization failed: {result.stderr}")
    else:
        LOGGER.info("initialize_script_completed", output=result.stdout)


@app.route("/initialize", methods=["POST"])
@requires_auth
def initialize():
    LOGGER.info("initialize_route_accessed")
    try:
        initialize_database()
        return redirect(url_for("index"))
    except Exception as e:
        LOGGER.exception("initialize_route_failed", error=str(e))
        return "Database initialization failed", 500


if __name__ == "__main__":
    from app.core.db.web_timeouts import mark_web_process

    mark_web_process()  # web database time limits (app/core/db/web_timeouts.py)
    # Run the app on all available network interfaces (0.0.0.0)
    # Use configuration for host, port, and debug settings

    # Resolve SSL certificate paths relative to app.py location
    app_dir = os.path.dirname(os.path.abspath(__file__))
    cert_file = os.path.join(app_dir, "tls", "app_cert.pem")
    key_file = os.path.join(app_dir, "tls", "app_cert.key")

    # Only use SSL if certificate files exist
    ssl_context = None
    if os.path.exists(cert_file) and os.path.exists(key_file):
        ssl_context = _development_ssl_context(cert_file, key_file)
        LOGGER.info("ssl_enabled", cert_file=cert_file, key_file=key_file)
    else:
        LOGGER.warning("ssl_certificates_missing", cert_file=cert_file, key_file=key_file)

    # threaded=True: the SPA fires several /api/core/* calls in parallel on page load
    # (metrics, processes, executions, inventory...); Werkzeug's default single-threaded
    # dev server queues them and serves one at a time regardless of how fast each one's
    # own DB query is, which is directly visible as multi-second page loads even though
    # server-side per-request duration_ms stays under 250ms. DB sessions are already
    # request-scoped (teardown_appcontext), so concurrent handling is safe.
    app.run(host=config.host, port=config.port, debug=config.debug, ssl_context=ssl_context, threaded=True)
