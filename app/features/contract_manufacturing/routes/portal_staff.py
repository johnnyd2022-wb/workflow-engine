"""Staff explicitly choose what to share; invitations require people management."""

from datetime import UTC, datetime
from uuid import UUID

from flask import g, jsonify, render_template, request
from flask_limiter.util import get_remote_address

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.db.models.execution import ExecutionStatus
from app.core.security.permissions import requires_auth
from app.features.contract_manufacturing.models.portal import PortalDocument, PortalInvite, PortalPublication
from app.features.contract_manufacturing.routes.orders import bp, handled, service
from app.features.contract_manufacturing.routes.request_payloads import PortalDocumentForm, read_contract_body
from app.features.contract_manufacturing.services import order_facts
from app.features.contract_manufacturing.services.orders import OrderError, batch_view
from app.features.contract_manufacturing.services.portal_approvals import (
    request_approval,
    staff_approvals,
    withdraw_approval,
)
from app.features.contract_manufacturing.services.portal_auth import audit, issue_invite, portal_people, revoke_access
from app.features.contract_manufacturing.services.portal_messages import (
    message_dto,
    messages_for_order,
    send_staff_message,
)
from app.features.contract_manufacturing.services.portal_progress import step_candidates
from app.features.contract_manufacturing.services.portal_reorders import reorder_for_order
from app.features.contract_manufacturing.services.portal_sharing import (
    document_dto,
    publish_order,
    revoke_publication,
    share_document,
)
from app.utils.request_validation import read_form


@bp.get("/core/contracts/<uuid:order_id>/portal-sharing")
@requires_auth
@handled
def portal_sharing_page(order_id):
    svc = service()
    order = svc.order(order_id)
    documents = (
        db_session().query(PortalDocument).filter_by(org_id=UUID(g.org_id), order_id=order.id, revoked_at=None).all()
    )
    publication = (
        db_session()
        .query(PortalPublication)
        .filter_by(org_id=UUID(g.org_id), order_id=order.id)
        .order_by(PortalPublication.revision.desc())
        .first()
    )
    return render_template(
        "contracts/sharing.html",
        active_page="contracts",
        order=order,
        documents=[document_dto(d) for d in documents],
        publication=publication,
        step_candidates=step_candidates(db_session(), UUID(g.org_id), order) if _can_record() else [],
        selected_steps={
            item["execution_step_id"]: item["label"]
            for item in ((publication.payload.get("progress") or {}).get("selection") or [])
        }
        if publication and _can_record()
        else {},
        live_milestones=_live_choices(order, publication) if _can_record() else [],
        share_materials=bool(publication and (publication.payload.get("materials") or {}).get("available")),
        live_facts=_live_facts(publication),
        lab_batches=_lab_batches(order),
        customer_supplies=_customer_supplies(order),
        approval_requests=staff_approvals(db_session(), UUID(g.org_id), order.id) if _can_record() else [],
        messages=messages_for_order(db_session(), UUID(g.org_id), order.customer_id, order.id) if _can_record() else [],
        reorder_request=reorder_for_order(db_session(), UUID(g.org_id), order.customer_id, order.id)
        if _can_record()
        else None,
        people=portal_people(db_session(), UUID(g.org_id), order.customer_id)
        if g.current_user and _manage_people()
        else None,
    )


def _live_facts(publication):
    """What was chosen last time, so publishing again keeps it. All off for a first update."""
    payload = publication.payload if publication else {}
    return {
        "live_ready_dates": bool((payload.get("timing") or {}).get("live")),
        "share_quantities": bool((payload.get("quantities") or {}).get("live")),
        "share_delivery": bool((payload.get("delivery") or {}).get("available")),
        "share_quality": bool((payload.get("quality") or {}).get("live")),
        "share_yield": bool((payload.get("yield") or {}).get("available")),
        "share_trace": bool((payload.get("batches") or {}).get("share_trace")),
    }


def _lab_batches(order):
    return [
        {"id": str(link.execution_id), "text": batch_view(link.execution)["text"]}
        for line in order.lines
        for link in line.batches
        if link.execution.status != ExecutionStatus.CANCELLED
    ]


def _customer_supplies(order):
    return any(line.materials_source in order_facts.SUPPLIED for line in order.lines)


def _live_choices(order, publication):
    """Every milestone this order can share, with where it stands and what was chosen last time."""
    facts = order_facts.facts_for(db_session(), UUID(g.org_id), [order])[order.id]
    progress = (publication.payload.get("progress") or {}) if publication else {}
    chosen = {item["key"]: item["label"] for item in progress.get("live_selection") or []}
    return [
        {**step, "label": chosen.get(step["key"], step["label"]), "checked": step["key"] in chosen}
        for step in order_facts.milestones_dto(facts)
    ]


def _manage_people():
    from app.core.security.access_policy import has_permission

    return has_permission(g.current_user, "users.manage")


def _can_record():
    from app.core.security.access_policy import has_permission

    return has_permission(g.current_user, "production.record")


@bp.get("/api/core/contract-customers/<uuid:customer_id>/portal-people")
@requires_auth
@handled
def portal_list_people(customer_id):
    return jsonify(portal_people(db_session(), UUID(g.org_id), customer_id))


@bp.post("/api/core/contract-customers/<uuid:customer_id>/portal-invites")
@requires_auth
@limiter.limit("20 per hour", key_func=get_remote_address)
@handled
def portal_issue_invite(customer_id):
    invite, token = issue_invite(db_session(), UUID(g.org_id), g.current_user.id, customer_id, read_contract_body())
    db_session().commit()
    return jsonify(
        {
            "invite_id": str(invite.id),
            "expires_at": invite.expires_at.isoformat(),
            "invite_link": f"/portal/invite#{token}",
        }
    ), 201


@bp.delete("/api/core/contract-customers/<uuid:customer_id>/portal-invites/<uuid:invite_id>")
@requires_auth
@handled
def portal_revoke_invite(customer_id, invite_id):
    service().customer(customer_id)
    row = (
        db_session()
        .query(PortalInvite)
        .filter_by(org_id=UUID(g.org_id), customer_id=customer_id, id=invite_id)
        .with_for_update()
        .first()
    )
    if row is None:
        raise OrderError("Invitation not found", 404)
    row.revoked_at = datetime.now(UTC)
    audit(db_session(), UUID(g.org_id), "invitation_revoked", row)
    db_session().commit()
    return "", 204


@bp.delete("/api/core/contract-customers/<uuid:customer_id>/portal-people/<uuid:principal_id>")
@requires_auth
@handled
def portal_revoke_person(customer_id, principal_id):
    revoke_access(db_session(), UUID(g.org_id), customer_id, principal_id)
    db_session().commit()
    return "", 204


@bp.post("/api/core/contract-orders/<uuid:order_id>/portal-publications")
@requires_auth
@handled
def portal_publish_order(order_id):
    row = publish_order(db_session(), UUID(g.org_id), g.current_user.id, order_id, read_contract_body())
    db_session().commit()
    return jsonify({"publication_id": str(row.id), "revision": row.revision}), 201


@bp.post("/api/core/contract-orders/<uuid:order_id>/portal-messages")
@requires_auth
@handled
def portal_send_message(order_id):
    row = send_staff_message(db_session(), UUID(g.org_id), g.current_user.id, order_id, read_contract_body())
    db_session().commit()
    return jsonify({"message": message_dto(row)}), 201


@bp.post("/api/core/contract-orders/<uuid:order_id>/portal-approvals")
@requires_auth
@handled
def portal_request_approval(order_id):
    row = request_approval(db_session(), UUID(g.org_id), g.current_user.id, order_id, read_contract_body())
    db_session().commit()
    return jsonify({"approval_id": str(row.id)}), 201


@bp.delete("/api/core/contract-orders/<uuid:order_id>/portal-approvals/<uuid:approval_id>")
@requires_auth
@handled
def portal_withdraw_approval(order_id, approval_id):
    withdraw_approval(db_session(), UUID(g.org_id), order_id, approval_id)
    db_session().commit()
    return "", 204


@bp.delete("/api/core/contract-orders/<uuid:order_id>/portal-publications")
@requires_auth
@handled
def portal_unpublish_order(order_id):
    revoke_publication(db_session(), UUID(g.org_id), order_id)
    db_session().commit()
    return "", 204


@bp.post("/api/core/contract-orders/<uuid:order_id>/portal-documents")
@requires_auth
@handled
def portal_upload_document(order_id):
    files = request.files.getlist("document")
    if set(request.files) != {"document"} or len(files) != 1:
        raise OrderError("Provide a title and one document")
    form = read_form(PortalDocumentForm)
    row = share_document(
        db_session(),
        UUID(g.org_id),
        g.current_user.id,
        order_id,
        form.title,
        files[0],
    )
    db_session().commit()
    return jsonify({"document": document_dto(row)}), 201


@bp.delete("/api/core/contract-orders/<uuid:order_id>/portal-documents/<uuid:document_id>")
@requires_auth
@handled
def portal_revoke_document(order_id, document_id):
    order = service().order(order_id, lock=True)
    row = (
        db_session()
        .query(PortalDocument)
        .filter_by(org_id=UUID(g.org_id), order_id=order.id, customer_id=order.customer_id, id=document_id)
        .first()
    )
    if row is None:
        raise OrderError("Document not found", 404)
    row.revoked_at = datetime.now(UTC)
    audit(db_session(), UUID(g.org_id), "document_revoked", row)
    db_session().commit()
    return "", 204
