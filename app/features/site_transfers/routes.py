"""Tenant-scoped transfer API and screen; policy integration is fail-closed."""

import base64
import io
from uuid import UUID

import qrcode
from flask import Blueprint, g, jsonify, render_template, request, url_for
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.db.models.stock_location import StockLocation
from app.core.db.site_entitlement import sites_on
from app.core.security.access_policy import has_permission
from app.core.security.permissions import requires_auth
from app.core.security.staff_site_scope import selected_scope
from app.features.site_transfers import service
from app.utils.request_validation import InvalidInputError, read_service_json

site_transfers_bp = Blueprint(
    "site_transfers",
    __name__,
    template_folder="frontend/templates",
    static_folder="frontend/static",
    static_url_path="/static/site-transfers",
)


def _org():
    return UUID(g.org_id)


def _policy(session, org_id, context):
    try:
        from app.features.compliant.platform.stock_movements import evaluate_stock_movement
    except ImportError:
        raise service.TransferError("Stock movement policies have not been installed yet") from None
    return evaluate_stock_movement(session, org_id, context)


def _prepare(session, org_id, source_item_id):
    from app.features.compliant.platform.stock_movements import prepare_stock_movement

    return prepare_stock_movement(session, org_id, source_item_id)


def _requirements():
    try:
        from app.features.compliant.platform.stock_movements import movement_requirements
    except ImportError:
        return {"fields": [], "blocked": True, "authority_permission": None}
    return movement_requirements(db_session, _org())


def _authority():
    requirements = _requirements()
    permission = requirements.get("authority_permission")
    if requirements.get("blocked") or (permission and not has_permission(g.current_user, permission)):
        raise service.TransferError("Movement authority requires a permitted compliance operator")


@site_transfers_bp.errorhandler(ValueError)
def invalid(error):
    db_session.rollback()
    if isinstance(error, InvalidInputError):
        return error.response()
    status = {service.NotFoundError: 404, service.OtherEndError: 403}.get(type(error), 400)
    return jsonify({"error": str(error)}), status


@site_transfers_bp.errorhandler(IntegrityError)
def conflict(_error):
    db_session.rollback()
    return jsonify({"error": "Transfer facts conflict with an existing record"}), 409


@site_transfers_bp.route("/core/site-transfers")
@requires_auth
def page():
    return render_template("site_transfers/transfers.html", active_page="core")


def _matches(code, *columns):
    """Keep UPC-A and its zero-prefixed EAN-13 equivalent together, including on batch labels."""
    value = code.strip().lower()
    if not value:
        raise service.TransferError("That code is empty.")
    values = [value]
    if value.isascii() and value.isdigit():
        if len(value) == 12:
            values.append("0" + value)
        elif len(value) == 13 and value.startswith("0"):
            values.append(value[1:])
    return or_(*(func.lower(func.btrim(column, " \t\r\n")).in_(values) for column in columns))


@site_transfers_bp.route("/api/core/site-transfers", methods=["GET"])
@requires_auth
def list_transfers():
    scope = selected_scope()
    query = db_session.query(SiteStockTransfer).filter(SiteStockTransfer.org_id == _org())
    if scope is not None:
        query = query.filter(
            or_(
                SiteStockTransfer.source_site_id.in_(scope.site_ids),
                SiteStockTransfer.destination_site_id.in_(scope.site_ids),
            )
        )
    query = query.order_by(SiteStockTransfer.created_at.desc(), SiteStockTransfer.id)
    scan = request.args.get("scan")
    if scan is None:
        query = query.limit(200)
    else:
        transfer = SiteStockTransfer
        if scope is not None:
            query = query.filter(transfer.destination_site_id.in_(scope.site_ids))
        query = query.filter(
            transfer.quantity > transfer.received_quantity + transfer.loss_quantity,
            _matches(
                scan,
                transfer.consignment_reference,
                transfer.source_snapshot["barcode"].astext,
                transfer.source_snapshot["supplier_batch_number"].astext,
            ),
        )
    rows = query.all()
    org = db_session.query(Organisation).filter(Organisation.id == _org()).one()
    return jsonify(
        {
            "operations_available": sites_on(db_session, org.id, org.multiple_sites_enabled),
            "transfers": [service.serialise_for(row, scope) for row in rows],
        }
    )


def _own(model, scope):
    return () if scope is None else (model.site_id.in_(scope.site_ids),)


@site_transfers_bp.route("/api/core/site-transfers/options", methods=["GET"])
@requires_auth
def options():
    scope = selected_scope()
    requirements = _requirements()
    permission = requirements.get("authority_permission")
    requirements["can_authorise"] = not requirements.get("blocked") and (
        not permission or has_permission(g.current_user, permission)
    )
    org = db_session.query(Organisation).filter(Organisation.id == _org()).one()
    if not org.multiple_sites_enabled:
        return jsonify({"sites": [], "locations": [], "stock": [], "requirements": requirements})
    sites = db_session.query(Site).filter(Site.org_id == _org(), Site.is_active.is_(True)).order_by(Site.name).all()
    locations = (
        db_session.query(StockLocation)
        .filter(StockLocation.org_id == _org(), StockLocation.is_active.is_(True), *_own(StockLocation, scope))
        .order_by(StockLocation.name)
        .all()
    )
    stock_query = (
        db_session.query(InventoryItem)
        .filter(InventoryItem.org_id == _org(), InventoryItem.quantity > 0, *_own(InventoryItem, scope))
        .order_by(InventoryItem.name, InventoryItem.id)
    )
    scan = request.args.get("scan")
    if scan is None:
        stock = stock_query.limit(1000).all()
    elif (
        requirements["can_authorise"]
        and has_permission(g.current_user, "inventory.adjust")
        and sites_on(db_session, org.id, org.multiple_sites_enabled)
    ):
        barcode = func.coalesce(
            func.nullif(InventoryItem.barcode, ""), InventoryItem.extra_data["original_barcode"].astext
        )
        stock = stock_query.filter(_matches(scan, barcode, InventoryItem.supplier_batch_number)).all()
    else:
        stock = []
    return jsonify(
        {
            "requirements": requirements,
            # Any site can be sent to, so every active one is named, even to someone limited to some.
            "limited_to_sites": scope is not None,
            "sites": [{"id": str(row.id), "name": row.name} for row in sites],
            "locations": [{"id": str(row.id), "site_id": str(row.site_id), "name": row.name} for row in locations],
            "stock": [
                {
                    "id": str(row.id),
                    "site_id": str(row.site_id),
                    "location_id": str(row.location_id) if row.location_id else None,
                    "name": row.name,
                    "quantity": str(row.quantity),
                    "unit": row.unit,
                    "batch": row.supplier_batch_number,
                    "barcode": row.barcode or (row.extra_data or {}).get("original_barcode"),
                    "contract_customer_id": str(row.contract_customer_id)
                    if row.contract_customer_id and scope is None
                    else None,
                }
                for row in stock
                if "contract_customer_id" not in (row.extra_data or {})
            ],
        }
    )


@site_transfers_bp.route("/api/core/site-transfers", methods=["POST"])
@requires_auth
def dispatch():
    _authority()
    transfer, replay = service.dispatch(
        db_session,
        _org(),
        g.current_user.id,
        request.headers.get("Idempotency-Key"),
        read_service_json(),
        _policy,
        _prepare,
        scope=selected_scope(),
    )
    db_session.commit()
    return jsonify(
        {"transfer": service.serialise_for(transfer, selected_scope()), "idempotent_replay": replay}
    ), 200 if replay else 201


@site_transfers_bp.route("/api/core/site-transfers/<transfer_id>", methods=["GET"])
@requires_auth
def detail(transfer_id):
    scope = selected_scope()
    transfer = service.visible_transfer(db_session, _org(), transfer_id, scope)
    if transfer is None:
        return jsonify({"error": "Transfer not found"}), 404
    receipts = (
        db_session.query(SiteStockReceipt)
        .filter(SiteStockReceipt.org_id == _org(), SiteStockReceipt.transfer_id == transfer.id)
        .order_by(SiteStockReceipt.created_at, SiteStockReceipt.id)
        .all()
    )
    fragments = (
        {
            row.transfer_receipt_id: row
            for row in db_session.query(InventoryItem)
            .filter(InventoryItem.org_id == _org(), InventoryItem.transfer_receipt_id.in_([row.id for row in receipts]))
            .all()
        }
        if receipts
        else {}
    )
    receives = scope is None or scope.permits(transfer.destination_site_id)
    return jsonify(
        {
            "transfer": service.serialise_for(transfer, scope),
            "receipts": [
                {
                    "id": str(row.id),
                    "quantity": str(row.quantity),
                    "damaged_quantity": str(row.damaged_quantity),
                    "short_quantity": str(row.short_quantity),
                    "loss_reason": row.loss_reason if receives else None,
                    "occurred_on": row.occurred_on.isoformat(),
                    "stock_item_id": str(fragments[row.id].id) if receives and row.id in fragments else None,
                }
                for row in receipts
            ],
        }
    )


@site_transfers_bp.route("/api/core/site-transfers/<transfer_id>/receipts", methods=["POST"])
@requires_auth
def receive(transfer_id):
    scope = selected_scope()
    if service.visible_transfer(db_session, _org(), transfer_id, scope) is None:
        return jsonify({"error": "Transfer not found"}), 404
    data = read_service_json()
    facts = (db_session, _org(), g.current_user.id, transfer_id, request.headers.get("Idempotency-Key"), data, _policy)
    if isinstance(data, dict) and "confirm_extra" in data:
        _authority()  # the extra is dispatched as well as received
        receipt, replay = service.receive_with_extra(*facts, _prepare, scope=scope)
    else:
        receipt, replay = service.receive(*facts, scope=scope)
    db_session.commit()
    return jsonify({"receipt_id": str(receipt.id), "idempotent_replay": replay}), 200 if replay else 201


def _docket_code(transfer):
    """A QR code that opens this delivery on Stock transfers, ready to receive."""
    code = qrcode.QRCode(box_size=6, border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
    code.add_data(request.host_url.rstrip("/") + url_for("site_transfers.page", transfer=str(transfer.id)))
    image = io.BytesIO()
    code.make_image(fill_color="black", back_color="white").save(image, format="PNG")
    return "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii")


@site_transfers_bp.route("/core/site-transfers/<transfer_id>/docket", methods=["GET"])
@requires_auth
def docket(transfer_id):
    scope = selected_scope()
    transfer = service.visible_transfer(db_session, _org(), transfer_id, scope)
    if transfer is None:
        return jsonify({"error": "Transfer not found"}), 404
    # Project bounded, generic evidence fields; never render the raw policy payload.
    evidence = []
    for key, label in (
        ("source_licence", "Source licence"),
        ("destination_licence", "Destination licence"),
        ("authority", "Movement authority"),
    ):
        record = transfer.decision_snapshot.get(key)
        if isinstance(record, dict):
            fields = [
                (name.replace("_", " ").capitalize(), value)
                for name, value in record.items()
                if name
                in {
                    "number",
                    "kind",
                    "legal_entity_reference",
                    "evidence_reference",
                    "valid_from",
                    "valid_until",
                    "authority",
                    "reference",
                    "approved_on",
                }
                and isinstance(value, str)
            ]
            if fields:
                evidence.append((label, fields))
    return render_template(
        "site_transfers/docket.html",
        transfer=transfer,
        state=service.serialise_transfer(transfer),
        # Licences and approvals name both ends, and an address is more than the other site's name.
        evidence=evidence if scope is None else [],
        limited=scope is not None,
        show_source_address=scope is None or scope.permits(transfer.source_site_id),
        show_destination_address=scope is None or scope.permits(transfer.destination_site_id),
        code=_docket_code(transfer),
    )
