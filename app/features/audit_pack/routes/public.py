"""The auditor's side of an evidence pack link: a page, its details, and the one PDF.

No session is read or made. The token travels in the link's fragment, which a browser never sends, and then in
a request body, so it stays out of addresses, access logs, referrers and analytics. Opening the link's page
says nothing and counts nothing: the page is the same for everyone.
"""

from flask import Blueprint, Response, jsonify, render_template, request
from flask_limiter.util import get_remote_address

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.features.audit_pack.services import links
from app.observability import get_logger

logger = get_logger(__name__)

bp = Blueprint(
    "audit_pack",
    __name__,
    template_folder="../frontend/templates",
    static_folder="../frontend/static",
    static_url_path="/audit-pack/static",
)

RATE_LIMIT = "20 per minute;200 per hour"
MAX_BODY = 4 * 1024
NOT_WORKING = "This link doesn't work. It may have ended or been cancelled. Ask the business for a new one."
FILE_NAME = "food-safety-evidence-pack.pdf"


@bp.before_request
def _small_bodies():
    request.max_content_length = MAX_BODY


@bp.after_request
def _private(response):
    if request.endpoint != "audit_pack.static":
        response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


def pdf_response(content: bytes, *, save: bool) -> Response:
    disposition = "attachment" if save else "inline"
    return Response(
        content,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{FILE_NAME}"', "Cache-Control": "no-store"},
    )


@bp.route("/audit-pack", methods=["GET"])  # nosemgrep: route-missing-requires-auth -- the same page for everyone
def page():
    """The page a link opens. It is the same for every link, working or not."""
    return render_template("audit_pack/open.html", preview=None)


@bp.route("/audit-pack/details", methods=["POST"])  # nosemgrep: route-missing-requires-auth -- opened by a link's token
@limiter.limit(RATE_LIMIT, key_func=get_remote_address)
def details():
    """What the link holds: the business, the copy's date and when the link ends."""
    body = request.get_json(silent=True)
    found = links.describe(db_session(), body.get("token") if isinstance(body, dict) else None)
    if found is None:
        logger.info("audit_pack_link_refused", step="details")
        return jsonify({"error": NOT_WORKING}), 404
    return jsonify(found), 200


@bp.route("/audit-pack/file", methods=["POST"])  # nosemgrep: route-missing-requires-auth -- opened by a link's token
@limiter.limit(RATE_LIMIT, key_func=get_remote_address)
def file():
    """The pack itself, as a form post from the page, so the token isn't in the address."""
    content = links.open_pack(db_session(), request.form.get("token"))
    if content is None:
        logger.info("audit_pack_link_refused", step="file")
        return render_template("audit_pack/open.html", preview=None, refused=True), 404
    return pdf_response(content, save=request.form.get("save") == "1")
