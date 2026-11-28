"""What every Hub request passes through: live membership, switches, noindex, errors.

Order of checks (spec A24): signed out → 401 (``@requires_auth``); inactive user or passed access
end date → 401 (tenant middleware / policy hook end the session); then ``resolve_viewer``:
Auditor, org suspended → 403; Hub switched off for the org → 404; no entitlement, no
``hub.access``, suspended in Hub → 403. A pillar switched off → 404 for that pillar's routes.
"""

from __future__ import annotations

from functools import wraps

from flask import abort, g, jsonify, redirect, request

from app.core.db import db_session
from app.features.hub.services.common import HubError
from app.features.hub.services.membership import NotEligibleError, resolve_viewer
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError

logger = get_logger(__name__)

NOINDEX = "noindex, nofollow"


def _is_api() -> bool:
    return request.path.startswith("/api/")


def hub_before_request():
    g.hub_viewer = None
    user = getattr(g, "current_user", None)
    if user is None:
        return None  # @requires_auth answers 401 for every route
    try:
        g.hub_viewer = resolve_viewer(db_session(), user)
    except NotEligibleError as exc:
        db_session().rollback()
        logger.info("hub.access_refused", reason=exc.reason, user_id=str(user.id))
        if exc.reason == "switched_off":
            abort(404)
        if _is_api():
            return jsonify({"error": "Producer Hub isn't available to you.", "code": "hub_unavailable"}), 403
        return redirect("/core/dashboard?denied=1")
    return None


def hub_after_request(response):
    response.headers["X-Robots-Tag"] = NOINDEX
    if _is_api():
        response.headers["Cache-Control"] = "private, no-store"
    return response


def viewer():
    v = getattr(g, "hub_viewer", None)
    if v is None:
        abort(401, description="Authentication required")
    return v


def pillar(name: str):
    """404 the route when ``name`` is switched off for the viewer's org (spec A14, AC37)."""

    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not viewer().pillar(name):
                abort(404)
            return f(*args, **kwargs)

        return wrapped

    return decorator


def handle_hub_error(exc: HubError):
    db_session().rollback()
    if not _is_api() and exc.status == 404:
        abort(404)
    return jsonify({"error": exc.message, "code": exc.code}), exc.status


def handle_invalid_input(exc: InvalidInputError):
    return exc.response()


def install(bp) -> None:
    bp.before_request(hub_before_request)
    bp.after_request(hub_after_request)
    bp.register_error_handler(HubError, handle_hub_error)
    bp.register_error_handler(InvalidInputError, handle_invalid_input)


def rate_key() -> str:
    user = getattr(g, "current_user", None)
    return f"hub:{user.id}" if user is not None else f"hub-ip:{request.remote_addr}"
