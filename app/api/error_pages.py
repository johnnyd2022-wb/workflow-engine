"""Error pages and error JSON that say how to get help, with a reference (GL-C04).

A page that isn't there, or a request that fails on the server, used to answer Flask's bare
"Not Found" / "Internal Server Error" page with nothing to quote. Now:

* a page (browser navigation) gets a short page in the app's words, with the support email and
  the request's reference;
* an API call gets ``{"error": ..., "reference": ...}``, so a script or a page's own error
  message can show the reference too.

Every response already carries the full id as ``X-Request-ID`` (observability middleware).
"""

from __future__ import annotations

from flask import jsonify, render_template, request
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import HTTPException, InternalServerError, NotFound, RequestEntityTooLarge

from app.core.db.web_timeouts import is_time_limit_error
from app.observability import get_logger
from app.observability.reference import request_reference

logger = get_logger(__name__)

_COPY = {
    404: ("We couldn't find that page", "The link may be old, or the page may have moved."),
    500: ("Something went wrong on our side", "Nothing you did caused this. Try again in a minute."),
    503: (
        "That took too long on our side",
        "If you were saving something, check whether it went through before you try again.",
    ),
}


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _wants_json() -> bool:
    if request.path.startswith("/api/") or request.is_json:
        return True
    accept = request.accept_mimetypes
    return accept.best_match(["application/json", "text/html"]) == "application/json"


def _respond(status: int, api_message: str, headers: dict | None = None):
    reference = request_reference()
    if _wants_json():
        return jsonify({"error": api_message, "reference": reference}), status, headers or {}
    title, detail = _COPY[status]
    page = render_template("errors/error.html", status=status, title=title, detail=detail, reference=reference)
    return page, status, headers or {}


def register_error_pages(app) -> None:
    app.add_template_global(request_reference, "request_reference")

    @app.errorhandler(NotFound)
    def _not_found(_e: HTTPException):
        return _respond(404, "Not found")

    @app.errorhandler(RequestEntityTooLarge)
    def _request_too_large(e: RequestEntityTooLarge):
        if request.path.startswith("/api/"):
            return _respond(413, "Request body is too large")
        return e

    @app.errorhandler(OperationalError)
    def _database_time_limit(e: OperationalError):
        # A web request hit the statement or lock time limit (app/core/db/web_timeouts.py). Postgres
        # rolled back the current transaction, but the request may have committed earlier work, so the
        # answer doesn't claim nothing was saved. Only a read is safe to retry blindly (Retry-After).
        # Any other OperationalError is a real failure: re-raise it into the 500 handler.
        if not is_time_limit_error(e):
            raise e
        logger.warning(
            "database_time_limit",
            reference=request_reference(),
            sqlstate=e.orig.pgcode,
            path=request.path,
            method=request.method,
        )
        retry = {"Retry-After": "5"} if request.method in _SAFE_METHODS else None
        if request.method in _SAFE_METHODS:
            message = "The server took too long to answer. Try again in a moment."
        else:
            message = "The server took too long to answer. Check whether the change was saved before trying again."
        return _respond(503, message, retry)

    @app.errorhandler(InternalServerError)
    def _server_error(e: InternalServerError):
        # The original exception was already logged with its traceback by Flask; this line ties
        # the reference the person sees to that log entry.
        logger.error("server_error_page", reference=request_reference(), original=type(e.original_exception).__name__)
        return _respond(500, "Something went wrong on our side")
