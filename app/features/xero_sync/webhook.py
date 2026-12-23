"""Xero sends signed notifications. Only the worker reads the actual accounting data."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from uuid import UUID

from flask import Blueprint, Response, request
from flask_limiter.util import get_remote_address
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.db.models.api_idempotency_key import ApiIdempotencyKey
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.xero_sync.services.queue import (
    WEBHOOK_RECEIPT_PREFIX,
    XeroSyncDisabledError,
    enqueue_sync,
    sync_enabled,
)
from app.observability import get_logger
from app.utils.config_loader import config

logger = get_logger(__name__)
webhook_bp = Blueprint("xero_webhook", __name__)
MAX_BYTES = 1024 * 1024


def _tenants(body: bytes) -> set[str]:
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ValueError("Expected Xero events")
    tenants = set()
    malformed = 0
    for event in payload["events"]:
        if not isinstance(event, dict) or event.get("tenantType") != "ORGANISATION":
            continue
        if event.get("eventCategory") not in ("INVOICE", "CREDITNOTE", "CONTACT"):
            continue
        if event.get("eventType") not in ("CREATE", "UPDATE"):
            continue
        tenant = event.get("tenantId")
        try:
            tenants.add(str(UUID(tenant if isinstance(tenant, str) else "")))
        except ValueError:
            malformed += 1
    if malformed:
        # A bad event must not discard the other tenants in this signed batch.
        logger.warning("xero_webhook.invalid_tenant", count=malformed)
    return tenants


def _enqueue(db: Session, tenants: set[str], digest: str) -> None:
    # Xero expects an acknowledgement within five seconds. On contention let Xero retry.
    db.execute(text("SET LOCAL lock_timeout = '500ms'"))
    db.execute(text("SET LOCAL statement_timeout = '2s'"))
    # One signed delivery may span multiple customers. Only resolve connected organisation
    # IDs here. Neither a session nor an event-supplied biz-e ID can select the destination.
    with unscoped():
        orgs = (
            db.query(XeroTenant.org_id)
            .filter(XeroTenant.is_connected.is_(True), func.lower(XeroTenant.xero_tenant_id).in_(tenants))
            .distinct()
            .order_by(XeroTenant.org_id)
            .all()
        )
    if not orgs:
        return
    # One receipt per connected org, committed with the work. The queue coalesces distinct
    # events while pending. This also covers exact retries after a worker has claimed a job.
    receipts = (
        insert(ApiIdempotencyKey.__table__)
        .values(
            [
                dict(
                    org_id=org_id,
                    key=WEBHOOK_RECEIPT_PREFIX + digest,
                    payload_hash=digest,
                    response_json="",
                    http_status=200,
                )
                for (org_id,) in orgs
            ]
        )
        .on_conflict_do_nothing(index_elements=["org_id", "key"])
        .returning(ApiIdempotencyKey.org_id)
    )
    new_orgs = db.execute(receipts).scalars().all()
    for org_id in sorted(new_orgs):
        with tenant_scope(org_id):
            enqueue_sync(db, org_id, "incremental", triggered_by="webhook")
    db.commit()


# Xero authenticates with a delivery signature, never a browser session.
@webhook_bp.post("/webhooks/xero")  # nosemgrep: route-missing-requires-auth
@limiter.limit("120 per minute", key_func=get_remote_address)
def receive():
    """Authenticate the exact request bytes, including the empty intent-to-receive batch."""
    key = config.xero_webhook_key
    if not key:
        return Response(status=404)
    request.max_content_length = MAX_BYTES
    body = request.get_data(cache=False)
    supplied = request.headers.get("X-Xero-Signature", "").encode()
    expected = base64.b64encode(hmac.digest(key.encode(), body, "sha256"))
    if not hmac.compare_digest(supplied, expected):
        return Response(status=401)
    try:
        tenants = _tenants(body)
    except (ValueError, RecursionError):
        return Response(status=400)
    if tenants and sync_enabled():
        db = db_session()
        try:
            _enqueue(db, tenants, hashlib.sha256(body).hexdigest())
        except (SQLAlchemyError, XeroSyncDisabledError):
            db.rollback()
            logger.warning("xero_webhook.enqueue_failed")
            return Response(status=503)
    return Response(status=200)
