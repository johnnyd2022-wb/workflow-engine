"""The business's side of evidence pack links. Nested in the Compliant blueprint for its subscription check;
the access policy lets only people who manage compliance in, for reading as well as writing."""

from uuid import UUID

from flask import Blueprint, abort, g, jsonify, render_template, url_for
from pydantic import Field, StrictBool, StrictInt

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.core.utils.log_action import log_action
from app.features.audit_pack.routes.public import pdf_response
from app.features.audit_pack.services import links
from app.features.compliant.np3_pack import current_pack_pdf
from app.utils.request_validation import CleanText, InvalidInputError, JsonInput, read_json

bp = Blueprint("compliant_audit_links", __name__, template_folder="../frontend/templates")


class ShareInput(JsonInput):
    days: StrictInt = Field(default=links.DEFAULT_DAYS, ge=1, le=links.MAX_DAYS)
    label: CleanText | None = Field(default=None, max_length=100)
    confirmed: StrictBool = False


@bp.errorhandler(links.LinkError)
def _refused(exc):
    db_session().rollback()
    return jsonify({"error": str(exc)}), exc.status


@bp.after_request
def _not_kept(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _iso(value):
    return value.isoformat() if value else None


def _view(row) -> dict:
    return {
        "id": str(row.id),
        "state": links.state(row),
        "label": row.label,
        "copied_at": _iso(row.created_at),
        "shared_at": _iso(row.shared_at),
        "expires_at": _iso(row.expires_at),
        "cancelled_at": _iso(row.cancelled_at),
        "pages": row.page_count,
        "size_bytes": row.size_bytes,
        "open_count": row.open_count,
        "last_opened_at": _iso(row.last_opened_at),
    }


@bp.route("/api/compliant/audit-links", methods=["GET"])
@requires_auth
def list_links():
    """The business's links, newest first, with how often each was opened."""
    rows = links.history(db_session(), g.current_org_id)
    return jsonify({"links": [_view(row) for row in rows]}), 200


@bp.route("/api/compliant/audit-links", methods=["POST"])
@requires_auth
def make_copy():
    """Copy today's evidence pack so it can be checked. This shares nothing."""
    try:
        pdf = current_pack_pdf(db_session(), g.current_org_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    row = links.make_copy(db_session(), g.current_org_id, g.current_user.id, pdf)
    return jsonify({"link": _view(row)}), 201


@bp.route("/api/compliant/audit-links/<uuid:link_id>/file", methods=["GET"])
@requires_auth
def read_copy(link_id: UUID):
    """The exact PDF a link opens, for the business to check."""
    content = links.read_copy(db_session(), g.current_org_id, link_id)
    if content is None:
        return jsonify({"error": "That copy has gone. Make a new one."}), 404
    return pdf_response(content, save=False)


@bp.route("/api/compliant/audit-links/<uuid:link_id>/share", methods=["POST"])
@requires_auth
def share(link_id: UUID):
    """Turn a checked copy into a link. The full link is in this one answer and can't be fetched again.

    Not wrapped in ``idempotent_write``: that would store the answer, and the link's token with it. A copy can
    be shared once, so a repeat is refused instead."""
    try:
        data = read_json(ShareInput)
        if not data.confirmed:
            raise InvalidInputError({"confirmed": "Confirm that you have checked the pack."})
    except InvalidInputError as exc:
        return exc.response()
    row, token = links.share(db_session(), g.current_org_id, link_id, data.days, data.label)
    log_action("evidence_pack_link_shared", "evidence_pack_link", row.id, {"days": data.days})
    # A path, not a full address: the page adds its own origin, so nothing here trusts a Host header.
    return jsonify({"link": _view(row), "path": f"{url_for('audit_pack.page')}#{token}"}), 201


@bp.route("/api/compliant/audit-links/<uuid:link_id>/cancel", methods=["POST"])
@requires_auth
def cancel(link_id: UUID):
    """Stop a link straight away and wipe the copy it opened."""
    row = links.cancel(db_session(), g.current_org_id, link_id)
    if row is None:
        return jsonify({"error": "Link not found"}), 404
    log_action("evidence_pack_link_cancelled", "evidence_pack_link", row.id)
    return jsonify({"link": _view(row)}), 200


@bp.route("/compliant/nz-alcohol/food-safety/audit-links/<uuid:link_id>/preview", methods=["GET"])
@requires_auth
def preview(link_id: UUID):
    """The auditor's own page, showing this copy, before it is shared."""
    row = links.EvidencePackLinkRepository(db_session()).find_link(g.current_org_id, link_id)
    if row is None or links.state(row) not in ("draft", "working"):
        abort(404)
    return render_template(
        "audit_pack/open.html",
        preview={
            "file_url": url_for("compliant.compliant_audit_links.read_copy", link_id=row.id),
            "details": links.auditor_view(row),
            "shared": row.token_hash is not None,
        },
    )
