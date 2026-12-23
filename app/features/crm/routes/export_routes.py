"""Download biz-e invoices for an accountant (SALES-NX-EXPORT). Nothing here writes to or calls Xero."""

from datetime import date

from flask import Blueprint, Response, g, jsonify, request

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.db.models.audit_log import AuditLog
from app.core.security.permissions import requires_auth
from app.features.crm.services.sales_export import ExportError, SalesExport, SalesExportService

export_bp = Blueprint("crm_export", __name__)


def _user_key() -> str:
    user = getattr(g, "current_user", None)
    return f"sales-export:{user.id}" if user is not None else "sales-export:anon"


@export_bp.errorhandler(ExportError)
def export_error(exc: ExportError):
    return jsonify({"error": str(exc)}), 400


def _build() -> SalesExport:
    try:
        start, end = (date.fromisoformat(request.args.get(name) or "") for name in ("from", "to"))
    except ValueError:
        raise ExportError("Choose the first and last day.") from None
    return SalesExportService(db_session()).build(g.current_org_id, start, end)


@export_bp.route("/api/crm/invoice-export", methods=["GET"])
@requires_auth
def preview_export():
    """What a download of biz-e invoices would hold for the dates: counts, totals and what may be in Xero."""
    return jsonify(_build().summary()), 200


@export_bp.route("/api/crm/invoice-export.csv", methods=["GET"])
@requires_auth
@limiter.limit("20 per hour", key_func=_user_key)
def download_export():
    """Approved biz-e invoices and credit notes for the dates, one row per line, as a CSV file."""
    export = _build()
    session = db_session()
    # Recorded before the file is sent: no record, no file.
    session.add(
        AuditLog(
            org_id=g.current_org_id,
            user_id=g.current_user.id,
            action="sales_export_downloaded",
            entity="organisation",
            entity_id=g.current_org_id,
            meta_data={
                "from": export.start.isoformat(),
                "to": export.end.isoformat(),
                "invoices": export.invoices,
                "credit_notes": export.credit_notes,
                "in_xero": len(export.in_xero),
                "maybe_in_xero": len(export.maybe_in_xero),
            },
        )
    )
    body = export.csv()
    session.commit()
    name = f"biz-e-invoices-{export.start.isoformat()}-to-{export.end.isoformat()}.csv"
    return Response(
        body,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
