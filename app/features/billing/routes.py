"""Settings -> Billing. Administrators only (access policy: settings.manage)."""

from __future__ import annotations

from io import BytesIO
from typing import Annotated
from uuid import UUID

from flask import Blueprint, g, jsonify, send_file
from pydantic import StringConstraints

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.features.billing import service
from app.utils.request_validation import CleanText, InvalidInputError, JsonInput, read_json

bp = Blueprint(
    "billing",
    __name__,
    template_folder="templates",
    static_folder="static",
    static_url_path="/static/billing",
)


class ContactInput(JsonInput):
    name: Annotated[CleanText, StringConstraints(max_length=255)]
    email: Annotated[CleanText, StringConstraints(max_length=255, pattern=r"^([^@\s]+@[^@\s]+\.[^@\s]+)?$")]


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _contact(row) -> dict:
    return {"name": row.contact_name if row else None, "email": row.contact_email if row else None}


@bp.get("/api/core/billing")
@requires_auth
def get_billing():
    db, org_id = db_session(), g.current_org_id
    row = service.get_billing(db, org_id)
    plan = None
    if row is not None and row.plan_name:
        plan = {
            "name": row.plan_name,
            "price": f"{row.price:.2f}" if row.price is not None else None,
            "period": row.period,
            "next_invoice_on": _iso(row.next_invoice_on),
        }
    return jsonify(
        {
            "plan": plan,
            "contact": _contact(row),
            "how_to_pay": service.how_to_pay(db, org_id),
            "invoices": [
                {
                    "id": str(i.id),
                    "number": i.number,
                    "issued_on": _iso(i.issued_on),
                    "due_on": _iso(i.due_on),
                    "total": f"{i.total:.2f}",
                    "amount_due": f"{i.amount_due:.2f}",
                    "currency": i.currency,
                    "status": i.status,
                }
                for i in service.list_invoices(db, org_id)
            ],
        }
    )


@bp.put("/api/core/billing/contact")
@requires_auth
def set_contact():
    try:
        data = read_json(ContactInput)
    except InvalidInputError as exc:
        return exc.response()
    return jsonify({"contact": _contact(service.set_contact(db_session(), g.current_org_id, **data.model_dump()))})


@bp.get("/api/core/billing/invoices/<uuid:invoice_id>/pdf")
@requires_auth
def invoice_pdf(invoice_id: UUID):
    found = service.invoice_pdf(db_session(), g.current_org_id, invoice_id)
    if found is None:
        return jsonify({"error": "Invoice not found"}), 404
    pdf, filename = found
    response = send_file(BytesIO(pdf), mimetype="application/pdf", as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "private, no-store"
    return response
