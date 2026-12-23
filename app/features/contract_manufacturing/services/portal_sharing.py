"""Copy only explicitly shared facts; customer reads never serialize operational records."""

import copy
import hashlib
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import func

from app.core.db.models.execution import ExecutionStatus
from app.core.db.models.organisation import Organisation
from app.features.contract_manufacturing.models.portal import PortalDocument, PortalPublication
from app.features.contract_manufacturing.services.orders import (
    ContractOrderService,
    OrderError,
    batch_view,
    identifier,
    object_body,
    text_value,
)
from app.features.contract_manufacturing.services.portal_auth import audit
from app.features.contract_manufacturing.services.portal_progress import (
    derived_progress,
    live_selection,
    with_live_milestones,
)

UNAVAILABLE = {"available": False, "reason": "Not shared yet"}
# Facts the producer can let the customer see change by themselves. Each is off unless chosen.
LIVE_CHOICES = (
    "live_ready_dates",
    "share_quantities",
    "share_delivery",
    "share_quality",
    "share_yield",
    "share_trace",
)
# Where a publication says that a fact about its batches is shared.
_BATCH_SECTIONS = (("quality", "live"), ("yield", "available"), ("batches", "share_trace"))
MAX_DOCUMENT_BYTES = 5 * 1024 * 1024


def measurement(value, name):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise OrderError(f"{name} must be a number between 0 and 100")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number <= 100 or number.as_tuple().exponent < -4:
            raise ValueError
    except (ValueError, InvalidOperation):
        raise OrderError(f"{name} must be a number between 0 and 100 (up to four decimal places)") from None
    return format(number, "f")


def share_document(db, org_id, actor_id, order_id, title, upload):
    order = ContractOrderService(db, org_id).order(order_id, lock=True)
    title = text_value(title, "title", 255)
    if upload is None:
        raise OrderError("A document file is required")
    content = upload.stream.read(MAX_DOCUMENT_BYTES + 1)
    if not content or len(content) > MAX_DOCUMENT_BYTES:
        raise OrderError("Documents must be between 1 byte and 5 MB")
    mime = upload.mimetype
    valid = (
        (mime == "application/pdf" and content.startswith(b"%PDF-"))
        or (mime == "image/png" and content.startswith(b"\x89PNG\r\n\x1a\n"))
        or (mime == "image/jpeg" and content.startswith(b"\xff\xd8\xff"))
    )
    if mime == "text/plain":
        try:
            content.decode("utf-8")
            valid = b"\x00" not in content
        except UnicodeDecodeError:
            valid = False
    if not valid:
        raise OrderError("Use PDF, PNG, JPEG or UTF-8 plain text")
    row = PortalDocument(
        org_id=org_id,
        order_id=order.id,
        customer_id=order.customer_id,
        title=title,
        content_type=mime,
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
        uploaded_by=actor_id,
    )
    db.add(row)
    db.flush()
    audit(db, org_id, "document_uploaded", row)
    return row


def document_dto(row):
    return {"id": str(row.id), "title": row.title, "content_type": row.content_type, "sha256": row.sha256}


def _flag(data, name):
    value = data.get(name, False)
    if not isinstance(value, bool):
        raise OrderError(f"{name} must be true or false")
    return value


def _timing(ready):
    """The planner's date, with what was checked, or None without one (GL-P07 B5).

    A forecast only when no batch is blocked, so the customer sees a date the producer expects to
    keep. The customer gets plain words, not the planner's internal reasons, and a date that says
    when it was true (!681 review)."""
    if not ready["planned_ready_date"]:
        return None
    as_of = datetime.now(ZoneInfo("Pacific/Auckland")).date().isoformat()  # the producer's day, not UTC's
    return {
        "available": True,
        "planned_ready_date": ready["planned_ready_date"],
        "forecast_ready_date": ready["forecast_ready_date"],
        "reason": (
            f"Expected ready {ready['forecast_ready_date']}, as of {as_of}"
            if ready["forecast_ready_date"]
            else f"Planned for {ready['planned_ready_date']}, not yet confirmed (as of {as_of})"
        ),
    }


def _timing_now(published, ready, facts):
    """The shared date as it stands now. A date that moved says what it was, so nobody is surprised."""
    from app.features.contract_manufacturing.services import order_facts

    nothing = {"available": True, "planned_ready_date": None, "forecast_ready_date": None}
    if facts.statuses["packed"] == order_facts.COMPLETED:
        return {**nothing, "reason": "Everything is made"}
    before = published["forecast_ready_date"] or published["planned_ready_date"]
    was = f". It was {before} when this update was shared" if before else ""
    now = _timing(ready)
    if now is None:
        return {**nothing, "reason": f"No ready date at the moment{was}"}
    if (now["forecast_ready_date"] or now["planned_ready_date"]) != before:
        now["reason"] += was
    return now


def _quantities_now(lines, stored, order, facts):
    """Fill in each published line from its own order line, by id. An amount that can't be worked
    out stays unknown (None), never zero."""
    from app.features.contract_manufacturing.services.order_facts import number

    for line, source in zip(lines, stored, strict=True):
        found = next((row for key, row in facts.lines.items() if str(key) == source.get("line_id")), None)
        if found is None or found.unit != line["unit"]:
            continue
        line.update(finished=number(found.finished), dispatched=number(found.dispatched))
        if order.status != "completed" and found.finished is not None:
            line["still_to_come"] = number(max(Decimal(line["ordered"]) - found.finished, Decimal(0)))


def _shares_batches(payload):
    return any((payload.get(section) or {}).get(flag) for section, flag in _BATCH_SECTIONS)


def _batches_now(result, payload, batches):
    """Quality, yield and trace, each only when the producer chose it."""
    from app.features.contract_manufacturing.services import order_batches

    if payload["quality"].get("live"):
        items = order_batches.quality_dto(batches)
        result["quality"].update(
            items=items,
            qc_passed=all(item["status"] == order_batches.CLEARED for item in items) if items else None,
            reason="Cleared means finished, not on quality hold, and still here or sent to you."
            if items
            else "No batches yet",
        )
    if result["yield"]["available"]:
        items = order_batches.yield_dto(batches)
        result["yield"].update(items=items, reason=None if items else "No finished batches yet")
    if payload["batches"].get("share_trace"):
        result["batches"]["trace"] = order_batches.trace_dto(batches)


def _lab_results(data, shared, order):
    """{document id: the batch it is a result for}. biz-e can't read a certificate, so a person has to say that
    each one is final and passed, and which batch it is for. Nothing is carried over from the last update."""
    rows = data.get("lab_results", [])
    if not isinstance(rows, list) or len(rows) > 50:
        raise OrderError("lab_results must be a list of up to 50 results")
    batches = {
        str(link.execution_id)
        for line in order.lines
        for link in line.batches
        if link.execution.status != ExecutionStatus.CANCELLED
    }
    found = {}
    for row in rows:
        object_body(row, {"document_id", "batch_id"})
        document_id = str(identifier(row.get("document_id"), "document_id"))
        if document_id not in shared:
            raise OrderError("Share the document before showing it as a lab result")
        batch_id = str(identifier(row.get("batch_id"), "batch_id"))
        if batch_id not in batches:
            raise OrderError("Choose which of this order's batches the lab result is for")
        if document_id in found:
            raise OrderError("A lab result is for one batch")
        found[document_id] = batch_id
    if found and not _flag(data, "lab_results_final"):
        raise OrderError("Confirm that the lab results are final and passed")
    return found


def publish_order(db, org_id, actor_id, order_id, data):
    object_body(
        data,
        {
            "stage_label",
            "step_label",
            "progress_percent",
            "shared_steps",
            "actual_abv",
            "spec_abv",
            "document_ids",
            "lab_results",
            "lab_results_final",
            "bottling_dates",
            "share_ready_dates",
            "live_milestones",
            "share_materials",
            *LIVE_CHOICES,
        },
    )
    order = ContractOrderService(db, org_id).order(order_id, lock=True, with_batches=True)
    share_ready = data.get("share_ready_dates", True)
    if not isinstance(share_ready, bool):
        raise OrderError("share_ready_dates must be true or false")
    share_materials = _flag(data, "share_materials")
    live = {name: _flag(data, name) for name in LIVE_CHOICES}
    if live["live_ready_dates"] and not share_ready:
        raise OrderError("Share the ready date before keeping it up to date")
    timing = {
        "available": False,
        "planned_ready_date": None,
        "forecast_ready_date": None,
        "reason": "Ready dates have not been shared",
    }
    if share_ready:
        from app.features.planning.promise import dates_for_orders

        timing = _timing(dates_for_orders(db, org_id, [order])[str(order.id)]) or timing
    timing["live"] = live["live_ready_dates"]
    stage = text_value(data.get("stage_label"), "stage_label", 100, False)
    step = text_value(data.get("step_label"), "step_label", 100, False)
    progress = measurement(data.get("progress_percent"), "progress_percent")
    selected_steps = data.get("shared_steps")
    if selected_steps is not None and not isinstance(selected_steps, list):
        raise OrderError("shared_steps must be a list")
    if selected_steps and (stage or step or progress is not None):
        raise OrderError("Choose derived shared steps or manually entered progress, not both")
    progress_snapshot = (
        derived_progress(db, org_id, order, selected_steps)
        if selected_steps
        else {
            "available": bool(stage or step or progress is not None),
            "stage_label": stage,
            "step_label": step,
            "percent": progress,
            "milestones": [],
            "selection": [],
        }
    )
    # Only what to show is stored: the customer's page reads where each one stands (shared_order).
    progress_snapshot["live_selection"] = live_selection(order, data.get("live_milestones") or [])
    actual_abv = measurement(data.get("actual_abv"), "actual_abv")
    spec_abv = measurement(data.get("spec_abv"), "spec_abv")
    document_ids = data.get("document_ids", [])
    if not isinstance(document_ids, list) or len(document_ids) > 50:
        raise OrderError("document_ids must be a list of up to 50 shared documents")
    requested_ids = list(dict.fromkeys(identifier(v, "document_id") for v in document_ids))
    document_rows = (
        db.query(PortalDocument)
        .filter_by(org_id=org_id, order_id=order.id, customer_id=order.customer_id, revoked_at=None)
        .filter(PortalDocument.id.in_(requested_ids))
        .all()
    )
    documents_by_id = {row.id: row for row in document_rows}
    documents = []
    for document_id in requested_ids:
        row = documents_by_id.get(document_id)
        if row is None:
            raise OrderError("Shared document not found for this order", 404)
        documents.append(document_dto(row))
    batch_names = {
        str(link.execution_id): batch_view(link.execution)["customer_name"]
        for line in order.lines
        for link in line.batches
    }
    batches = set(batch_names)
    lab_results = _lab_results(data, {document["id"] for document in documents}, order)
    for document in documents:
        document["lab_batch_id"] = lab_results.get(document["id"])
        document["lab_batch"] = batch_names.get(document["lab_batch_id"])
    bottling_dates = data.get("bottling_dates", {})
    if not isinstance(bottling_dates, dict) or set(bottling_dates) - batches:
        raise OrderError("Bottling dates must refer only to this order's linked batches")
    dates = {}
    for batch_id, value in bottling_dates.items():
        try:
            dates[batch_id] = date.fromisoformat(value).isoformat()
        except (TypeError, ValueError):
            raise OrderError("Bottling dates must be YYYY-MM-DD") from None
    now = datetime.now(UTC)
    # Organisation is the tenant root: its primary key is the org ID, not an org_id column.
    organisation = db.query(Organisation).filter_by(id=org_id).one()  # nosemgrep: filter-by-missing-org-id
    revision = (
        db.query(func.max(PortalPublication.revision)).filter_by(org_id=org_id, order_id=order.id).scalar() or 0
    ) + 1
    payload = {
        "schema_version": 1,
        "order_id": str(order.id),
        "reference": order.reference,
        "customer_name": order.customer.name,
        "producer_name": organisation.name,
        "status": order.status,
        "due_date": order.due_date.isoformat(),
        "shared_at": now.isoformat(),
        "revision": revision,
        "progress": progress_snapshot,
        "timing": timing,
        "quantities": {
            "available": True,
            "lines": [
                {
                    "line_id": str(line.id),  # to read its quantities later; never sent to the customer
                    "product_name": line.product_name,
                    "ordered": format(line.quantity.normalize(), "f"),  # 600, not 600.0000
                    "unit": line.unit,
                    "in_production": None,
                    "finished": None,
                    "dispatched": None,
                    "still_to_come": None,
                }
                for line in order.lines
            ],
            "reason": None if live["share_quantities"] else "Production and dispatch quantities have not been shared",
            "live": live["share_quantities"],
        },
        "batches": {
            "available": bool(batches),
            "share_trace": live["share_trace"],
            "items": [
                {"batch_id": batch_id, "batch_name": batch_names[batch_id], "bottling_date": dates.get(batch_id)}
                for batch_id in sorted(batches)
            ],
        },
        "quality": {
            "available": actual_abv is not None or spec_abv is not None or live["share_quality"] or bool(lab_results),
            "actual_abv": actual_abv,
            "spec_abv": spec_abv,
            "qc_passed": None,
            "reason": None if live["share_quality"] else "QC status has not been shared",
            "live": live["share_quality"],
        },
        "materials": {"available": True, "reason": None} if share_materials else copy.deepcopy(UNAVAILABLE),
        "yield": {"available": True, "reason": None} if live["share_yield"] else copy.deepcopy(UNAVAILABLE),
        "delivery": {
            "available": live["share_delivery"],
            "declared_duty_responsibility": order.duty_responsibility,
            "customer_cca_reference": order.customer_cca_reference,
            "reason": None
            if live["share_delivery"]
            else "Dispatch, Customs treatment and payment have not been verified or shared",
        },
        "documents": {"available": bool(documents), "items": documents},
        "waiting_on_you": {
            "available": False,
            "approvals": [],
            "messages": [],
            "reason": "Approvals and messages are not available yet",
        },
    }
    row = PortalPublication(
        org_id=org_id,
        order_id=order.id,
        customer_id=order.customer_id,
        revision=revision,
        payload=payload,
        published_by=actor_id,
        created_at=now,
    )
    db.add(row)
    db.flush()
    audit(db, org_id, "order_published", row)
    return row


def _with_live_facts(db, org_id, payloads):
    """Published orders as the customer sees them, with what the producer chose to keep up to date.

    Only what the publication names is worked out, and only labels, statuses, dates and amounts leave here."""
    from app.features.contract_manufacturing.services import order_batches, order_facts
    from app.features.planning.promise import dates_for_orders

    shared = [publication_dto(payload) for payload in payloads]  # refuses a payload it doesn't recognise
    chosen = {
        identifier(result["order_id"], "order_id"): (payload, result)
        for payload, result in zip(payloads, shared, strict=True)
        if payload["progress"].get("live_selection")
        or payload["timing"].get("live")
        or payload["quantities"].get("live")
        or result["materials"]["available"]
        or result["delivery"]["available"]
        or _shares_batches(payload)
    }
    if not chosen:
        return shared
    orders = {order.id: order for order in ContractOrderService(db, org_id).orders_by_id(list(chosen))}
    facts = order_facts.facts_for(db, org_id, orders.values())
    dated = [orders[key] for key, (payload, _) in chosen.items() if key in orders and payload["timing"].get("live")]
    ready = dates_for_orders(db, org_id, dated) if dated else {}
    batched = [orders[key] for key, (payload, _) in chosen.items() if key in orders and _shares_batches(payload)]
    batches = order_batches.batches_for(db, org_id, batched) if batched else {}
    for order_id, (payload, result) in chosen.items():
        found = facts.get(order_id)
        if found is None:
            continue
        result["progress"] = with_live_milestones(result["progress"], payload["progress"], found)
        if payload["timing"].get("live"):
            result["timing"] = _timing_now(result["timing"], ready[str(order_id)], found)
        if payload["quantities"].get("live"):
            _quantities_now(result["quantities"]["lines"], payload["quantities"]["lines"], orders[order_id], found)
        if result["materials"]["available"]:
            items = order_facts.materials_dto(found)
            result["materials"].update(items=items, reason=None if items else "No materials received yet")
        if result["delivery"]["available"]:
            items = order_facts.deliveries_dto(found)
            result["delivery"].update(
                items=items,
                reason="From the producer's dispatch records. Duty and payment aren't confirmed here."
                if items
                else "Nothing has left yet",
            )
        if order_id in batches:
            _batches_now(result, payload, batches[order_id])
    return shared


def publication_dto(payload):
    """A second allowlist at the customer boundary, independent of the writer.

    New internal snapshot fields never become customer-visible by accident.
    """
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise OrderError("Published order is unavailable", 404)
    base = (
        "schema_version",
        "order_id",
        "reference",
        "customer_name",
        "producer_name",
        "status",
        "due_date",
        "shared_at",
        "revision",
    )
    fields = {
        "progress": ("available", "stage_label", "step_label", "percent"),
        "timing": ("available", "planned_ready_date", "forecast_ready_date", "reason"),
        "quantities": ("available", "reason"),
        "batches": ("available",),
        "quality": ("available", "actual_abv", "spec_abv", "qc_passed", "reason"),
        "materials": ("available", "reason"),
        "yield": ("available", "reason"),
        "delivery": ("available", "declared_duty_responsibility", "customer_cca_reference", "reason"),
        "documents": ("available",),
        "waiting_on_you": ("available", "reason"),
    }
    result = {key: copy.deepcopy(payload.get(key)) for key in base}
    for section, keys in fields.items():
        source = payload.get(section, {})
        if not isinstance(source, dict):
            raise OrderError("Published order is unavailable", 404)
        result[section] = {key: copy.deepcopy(source.get(key)) for key in keys}
    for section, container, keys in (
        ("progress", "milestones", ("batch_id", "batch_name", "label", "status")),
        (
            "quantities",
            "lines",
            ("product_name", "ordered", "unit", "in_production", "finished", "dispatched", "still_to_come"),
        ),
        ("batches", "items", ("batch_id", "batch_name", "bottling_date")),
        ("documents", "items", ("id", "title", "content_type", "sha256", "lab_batch")),
    ):
        items = payload.get(section, {}).get(container, [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise OrderError("Published order is unavailable", 404)
        result[section][container] = [{key: copy.deepcopy(item.get(key)) for key in keys} for item in items]
    result["progress"]["live_milestones"] = []  # filled in by _with_live_facts
    result["materials"]["items"] = []
    for section in ("delivery", "quality", "yield"):
        result[section]["items"] = []
    result["batches"]["trace"] = []
    # Pending approval/message integrations cannot expose arbitrary internal threads.
    result["waiting_on_you"].update(approvals=[], messages=[])
    return result


def shared_orders(db, principal):
    # Include revoked latest revisions in selection: never resurrect an older publication.
    rows = (
        db.query(PortalPublication)
        .filter_by(org_id=principal.org_id, customer_id=principal.customer_id)
        .order_by(PortalPublication.order_id, PortalPublication.revision.desc())
        .all()
    )
    latest = {}
    for row in rows:
        latest.setdefault(row.order_id, row)
    return _with_live_facts(db, principal.org_id, [row.payload for row in latest.values() if row.revoked_at is None])


def shared_order(db, principal, order_id):
    from app.features.contract_manufacturing.services.portal_approvals import customer_approvals

    row = (
        db.query(PortalPublication)
        .filter_by(
            org_id=principal.org_id, customer_id=principal.customer_id, order_id=identifier(order_id, "order_id")
        )
        .order_by(PortalPublication.revision.desc())
        .first()
    )
    if row is None or row.revoked_at:
        raise OrderError("Order not found", 404)
    from app.features.contract_manufacturing.services.portal_messages import messages_for_order

    (result,) = _with_live_facts(db, principal.org_id, [row.payload])
    from app.features.contract_manufacturing.services.portal_reorders import reorder_for_order

    result["reorder_request"] = reorder_for_order(db, principal.org_id, principal.customer_id, row.order_id)
    result["messages"] = messages_for_order(db, principal.org_id, principal.customer_id, row.order_id)
    approvals = customer_approvals(db, principal, row)
    result["waiting_on_you"]["approvals"] = approvals
    if approvals:
        result["waiting_on_you"]["available"] = True
        result["waiting_on_you"]["reason"] = "Approval requests and responses"
    from app.features.contract_manufacturing.services.portal_timeline import order_timeline

    result["timeline"] = order_timeline(db, principal, row.order_id, result)
    return result


def shared_document(db, principal, order_id, document_id):
    payload = shared_order(db, principal, order_id)
    doc_id = identifier(document_id, "document_id")
    if not any(item["id"] == str(doc_id) for item in payload["documents"]["items"]):
        raise OrderError("Document not found", 404)
    row = (
        db.query(PortalDocument)
        .filter_by(
            org_id=principal.org_id,
            customer_id=principal.customer_id,
            order_id=identifier(order_id, "order_id"),
            id=doc_id,
            revoked_at=None,
        )
        .first()
    )
    if row is None:
        raise OrderError("Document not found", 404)
    return row


def revoke_publication(db, org_id, order_id):
    order = ContractOrderService(db, org_id).order(order_id, lock=True)
    row = (
        db.query(PortalPublication)
        .filter_by(org_id=org_id, order_id=order.id)
        .order_by(PortalPublication.revision.desc())
        .first()
    )
    if row is None:
        raise OrderError("Publication not found", 404)
    row.revoked_at = datetime.now(UTC)
    audit(db, org_id, "publication_revoked", row)
    return row
