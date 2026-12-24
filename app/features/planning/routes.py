"""Production demand workspace; no automatic execution or stock changes."""

from datetime import date, timedelta
from uuid import UUID

from flask import Blueprint, g, jsonify, render_template, request

from app.core.db import db_session
from app.core.db.models.audit_log import AuditLog
from app.core.security.permissions import requires_auth, requires_org_scope
from app.core.utils.unit_conversion import is_count_unit
from app.features.planning import batch_service as batches
from app.features.planning import demand_service as service
from app.features.planning import live
from app.features.planning.request_payloads import PlanningDemandInput, PlanningLotInput
from app.utils.request_validation import InvalidInputError, query_text, read_json, read_service_json

planning_bp = Blueprint(
    "planning",
    __name__,
    template_folder="frontend/templates",
    static_folder="frontend/static",
    static_url_path="/planning/static",
)
planning_bp.record_once(live.register_live_replan)
planning_bp.after_app_request(live.after_request)


def _org_id():
    return UUID(str(g.current_org_id))


def _audit(action, row, db=db_session):
    # Demand and actor evidence commit together.
    db.add(
        AuditLog(
            org_id=_org_id(),
            user_id=g.current_user.id,
            action=action,
            entity="planning_demand",
            entity_id=row.id,
            meta_data={"source_output_id": str(row.source_output_id)},
        )
    )


@planning_bp.get("/core/planner")
@requires_auth
@requires_org_scope
def planner_page():
    return render_template("planning/demand.html", active_page="planner")


@planning_bp.get("/api/core/planner/demands")
@requires_auth
@requires_org_scope
def get_demands():
    return jsonify(
        {
            "demands": service.list_demands(db_session, _org_id()),
            "outputs": [
                {**output, "counted": is_count_unit(output["unit"])}
                for output in service.output_catalog(db_session, _org_id())
            ],
        }
    )


@planning_bp.post("/api/core/planner/demands")
@requires_auth
@requires_org_scope
def add_demand():
    try:
        data = read_json(PlanningDemandInput).model_dump(mode="json")
        row = service.create_demand(db_session, _org_id(), data)
        _audit("planning_demand_created", row)
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(service.demand_dict(row)), 201


@planning_bp.post("/api/core/planner/demands/<uuid:demand_id>/cancel")
@requires_auth
@requires_org_scope
def cancel_demand(demand_id):
    try:
        row = service.cancel_demand(db_session, _org_id(), demand_id)
        if row is None:
            return jsonify({"error": "Demand not found"}), 404
        _audit("planning_demand_cancelled", row)
        _sync_inputs("demand_cancelled")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(service.demand_dict(row))


def _replan(trigger, db=db_session):
    """Re-plan after a change, in the same transaction; audited per change it makes. Returns how many batches
    it changed. ``db``: the request's session, or the one ``live`` re-plans in after it."""
    from app.features.planning.input_sync import replan_with_inputs

    return _audit_sync(replan_with_inputs(db, _org_id(), today=date.today(), trigger=trigger), trigger, db)


def _sync_inputs(trigger):
    """What the plan now needs from other workflows, after batches were planned or cancelled."""
    from app.features.planning.input_sync import sync_input_demand

    _audit_sync(sync_input_demand(db_session, _org_id(), trigger=trigger), trigger)


def _audit_sync(result, trigger, db=db_session):
    for action, row in result["changes"]:
        _audit(action, row, db)
    for event in result["events"]:
        db.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action=f"planning_batch_auto_{event.kind}",
                entity="planning_batch",
                entity_id=event.batch_id,
                meta_data={"reason": event.reason, "trigger": trigger},
            )
        )
    return len(result["events"])


def _planning_error(exc):
    db_session.rollback()
    if isinstance(exc, InvalidInputError):
        return exc.response()
    status = 409 if isinstance(exc, batches.PlanningConflictError) else 400
    return jsonify({"error": str(exc)}), status


def _batch_audit(action, row):
    db_session.add(
        AuditLog(
            org_id=_org_id(),
            user_id=g.current_user.id,
            action=action,
            entity="planning_batch",
            entity_id=row.id,
            meta_data={"demand_id": str(row.demand_id), "revision": row.revision},
        )
    )


@planning_bp.get("/core/planner/board")
@requires_auth
@requires_org_scope
def planner_board():
    return render_template("planning/board.html", active_page="planner")


@planning_bp.get("/api/core/planner/workflows")
@requires_auth
@requires_org_scope
def planning_workflows():
    from app.core.db.models.site import Site
    from app.features.planning.material_adapter import lot_catalog
    from app.features.sites.service import serialise

    lots, truncated = lot_catalog(db_session, _org_id())

    sites = (
        db_session.query(Site)
        .filter(Site.org_id == _org_id(), Site.is_active.is_(True))
        .order_by(Site.is_default.desc(), Site.name)
        .all()
    )
    return jsonify(
        {
            "workflows": batches.workflow_catalog(db_session, _org_id()),
            "sites": [serialise(site) for site in sites] if g.current_org.multiple_sites_enabled else [],
            "material_lots": lots,
            "material_lots_truncated": truncated,
        }
    )


@planning_bp.post("/api/core/planner/workflows/<uuid:process_id>/settings")
@requires_auth
@requires_org_scope
def save_planning_workflow(process_id):
    try:
        row = batches.save_setting(db_session, _org_id(), process_id, read_service_json())
        db_session.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action="planning_settings_saved",
                entity="planning_workflow_setting",
                entity_id=row.id,
                meta_data={"revision": row.revision},
            )
        )
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(batches.setting_dict(row))


@planning_bp.post("/api/core/planner/demands/<uuid:demand_id>/plan")
@requires_auth
@requires_org_scope
def plan_production_demand(demand_id):
    try:
        rows, changed = batches.plan_demand(db_session, _org_id(), demand_id, read_service_json(), today=date.today())
        if rows is None:
            return jsonify({"error": "Demand not found"}), 404
        if changed:
            for row in rows:
                _batch_audit("planning_batch_created", row)
            _sync_inputs("batches_planned")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return _plan_response(rows, changed)


def _plan_response(rows, changed, **extra):
    from app.features.planning.stock import AVAILABILITY_RULE, STOCK_RULE

    # The stock it was netted against was counted by the planner's usable rule (X3).
    body = {
        "batches": [batches.batch_dict(row) for row in rows],
        "availability_rule": AVAILABILITY_RULE,
        "stock_rule": STOCK_RULE,
        **extra,
    }
    if not rows:
        # Stock on hand, resting lots ready by the due date and batches already planned meet it.
        body.update(covered=True, message="Covered by stock on hand")
    return jsonify(body), 201 if changed else 200


@planning_bp.post("/api/core/planner/demand/sync")
@requires_auth
@requires_org_scope
def sync_planning_demand():
    """Bring contract-order demand up to date. The planner page calls it on load."""
    from app.features.planning import contract_sync

    try:
        result = contract_sync.sync_contract_demand(db_session, _org_id())
        for action, row in result["changes"]:
            _audit(action, row)
        _replan("demand_synced")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(contract_sync.summary(result))


def _site_arg(value):
    return batches.resolve_planning_site(db_session, g.current_org, value or None)


@planning_bp.get("/api/core/planner/lot-links")
@requires_auth
@requires_org_scope
def review_lot_links():
    from app.features.planning import lot_links

    try:
        site = _site_arg(query_text("site_id", max_length=38))
        return jsonify(lot_links.review(db_session, _org_id(), site))
    except ValueError as exc:
        return _planning_error(exc)


@planning_bp.post("/api/core/planner/lot-links/<uuid:lot_id>")
@requires_auth
@requires_org_scope
def save_lot_link(lot_id):
    from app.features.planning import lot_links

    try:
        data = read_json(PlanningLotInput)
        if not lot_links.set_link(db_session, _org_id(), lot_id, data):
            db_session.rollback()
            return jsonify({"error": "Finished lot not found at this site"}), 404
        db_session.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action="planning_lot_link_changed",
                entity="inventory_item",
                entity_id=lot_id,
                meta_data=data.model_dump(mode="json"),
            )
        )
        db_session.commit()
        return jsonify(
            {"lot_id": str(lot_id), "source_output_id": str(data.source_output_id) if data.source_output_id else None}
        )
    except ValueError as exc:
        return _planning_error(exc)


@planning_bp.get("/api/core/planner/cover")
@requires_auth
@requires_org_scope
def get_stock_cover():
    from app.features.planning import forecast_service

    try:
        weeks = forecast_service.window_weeks(query_text("weeks", max_length=2) or None)
        site = _site_arg(query_text("site_id", max_length=38))
        result = forecast_service.cover(db_session, _org_id(), site, today=date.today(), weeks=weeks)
    except ValueError as exc:
        return _planning_error(exc)
    # Which site this is, and the others to choose from when the business runs several.
    result["site_id"] = str(site.id) if site else None
    result["sites"] = _planning_sites()
    return jsonify(result)


def _planning_sites():
    from app.core.db.models.site import Site

    if not g.current_org.multiple_sites_enabled:
        return []
    rows = (
        db_session.query(Site)
        .filter(Site.org_id == _org_id(), Site.is_active.is_(True))
        .order_by(Site.is_default.desc(), Site.name)
        .all()
    )
    return [{"id": str(row.id), "name": row.name, "is_default": bool(row.is_default)} for row in rows]


@planning_bp.post("/api/core/planner/targets")
@requires_auth
@requires_org_scope
def save_stock_target():
    from app.features.planning import forecast_service

    try:
        data = read_service_json()
        site = _site_arg(data.get("site_id"))
        row = forecast_service.save_target(db_session, _org_id(), site, data)
        db_session.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action="planning_stock_target_saved" if row else "planning_stock_target_cleared",
                entity="planning_stock_target",
                entity_id=row.id if row else None,
                meta_data={
                    "source_output_id": str(data["source_output_id"]),
                    "weeks_of_cover": str(row.weeks_of_cover) if row else None,
                },
            )
        )
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify({"target": {"weeks_of_cover": format(row.weeks_of_cover.normalize(), "f")} if row else None})


@planning_bp.post("/api/core/planner/cover/plan")
@requires_auth
@requires_org_scope
def plan_stock_cover():
    """'Plan it' on a stock-cover suggestion: one forecast demand, planned in the same request."""
    from app.features.planning import forecast_service

    try:
        demand, rows, changed = forecast_service.plan_forecast(
            db_session,
            _org_id(),
            read_service_json(),
            request.headers.get("Idempotency-Key"),
            today=date.today(),
        )
        if changed:
            _audit("planning_demand_created", demand)
            for row in rows:
                _batch_audit("planning_batch_created", row)
            _sync_inputs("batches_planned")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return _plan_response(rows, changed, demand=service.demand_dict(demand))


def _parse_query_date(name, value):
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise InvalidInputError({name: "Enter a date in YYYY-MM-DD format."}) from None


def _query_date(name, default=None):
    value = query_text(name, default=default.isoformat() if default else "", max_length=10)
    return _parse_query_date(name, value)


@planning_bp.get("/api/core/planner/batches")
@requires_auth
@requires_org_scope
def get_planning_batches():
    try:
        start = _query_date("start", default=date.today())
        raw_end = query_text("end", max_length=10)
        end = _parse_query_date("end", raw_end) if raw_end else start + timedelta(days=6)
        result = batches.list_batches(db_session, _org_id(), start, end)
    except OverflowError:
        return InvalidInputError({"start": "Choose a start date with room for the planning period."}).response()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(result)


@planning_bp.post("/api/core/planner/batches/<uuid:batch_id>/action")
@requires_auth
@requires_org_scope
def change_planning_batch(batch_id):
    try:
        data = read_service_json()
        row, changed = batches.update_batch(db_session, _org_id(), batch_id, data, today=date.today())
        if row is None:
            return jsonify({"error": "Batch not found"}), 404
        if changed:
            _batch_audit("planning_batch_" + data["action"], row)
            _replan("batch_" + data["action"])
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(batches.batch_dict(row))


@planning_bp.post("/api/core/planner/batches/<uuid:batch_id>/start")
@requires_auth
@requires_org_scope
def start_planning_batch(batch_id):
    from app.features.planning import start_service

    try:
        result, changed = start_service.start_batch(
            db_session, _org_id(), batch_id, read_service_json(), request.headers.get("Idempotency-Key")
        )
        if result is None:
            return jsonify({"error": "Batch not found"}), 404
        if changed:
            db_session.add(
                AuditLog(
                    org_id=_org_id(),
                    user_id=g.current_user.id,
                    action="planning_batch_started",
                    entity="planning_batch",
                    entity_id=batch_id,
                    meta_data={"execution_id": result["execution_id"]},
                )
            )
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(result), 201 if changed else 200


@planning_bp.get("/api/core/planner/material-assessments")
@requires_auth
@requires_org_scope
def get_material_assessment():
    from app.features.planning.material_adapter import latest

    return jsonify({"assessment": latest(db_session, _org_id())})


@planning_bp.post("/api/core/planner/material-assessments")
@requires_auth
@requires_org_scope
def assess_materials():
    from app.features.planning.material_adapter import assess, latest

    try:
        row = assess(db_session, _org_id(), read_service_json(), today=date.today())
        db_session.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action="planning_materials_observed",
                entity="planning_material_assessment",
                entity_id=row.id,
                meta_data={"sequence": row.sequence},
            )
        )
        db_session.commit()
    except (ValueError, OverflowError) as exc:
        return _planning_error(exc)
    return jsonify({"assessment": latest(db_session, _org_id(), assessment_id=row.id)}), 201


@planning_bp.get("/api/core/planner/capacity")
@requires_auth
@requires_org_scope
def get_capacity():
    from app.features.planning.capacity_service import review

    try:
        start = _query_date("start")
        end = _query_date("end")
        return jsonify(review(db_session, _org_id(), start, end))
    except ValueError as exc:
        return _planning_error(exc)


@planning_bp.post("/api/core/planner/capacity/sites/<uuid:site_id>")
@requires_auth
@requires_org_scope
def save_capacity(site_id):
    from app.features.planning.capacity_service import save_setting, setting_dict

    try:
        row = save_setting(db_session, _org_id(), site_id, read_service_json())
        db_session.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action="planning_capacity_settings_saved",
                entity="planning_capacity_setting",
                entity_id=row.id,
                meta_data={"site_id": str(row.site_id), "revision": row.revision},
            )
        )
        _replan("capacity_saved")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify({"setting": setting_dict(row)})


@planning_bp.post("/api/core/planner/capacity/sites/<uuid:site_id>/closed-days")
@requires_auth
@requires_org_scope
def save_closed_day(site_id):
    """Close a site for a day with a reason, or open it again by sending no reason."""
    from app.features.planning.capacity_service import save_closed_day as save
    from app.features.planning.capacity_service import setting_dict

    try:
        data = read_service_json()
        row = save(db_session, _org_id(), site_id, data, today=date.today())
        db_session.add(
            AuditLog(
                org_id=_org_id(),
                user_id=g.current_user.id,
                action="planning_site_day_closed" if data["reason"] is not None else "planning_site_day_opened",
                entity="planning_capacity_setting",
                entity_id=row.id,
                meta_data={"site_id": str(row.site_id), "day": data["day"], "reason": data["reason"]},
            )
        )
        moved = _replan("site_day_changed")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify({"setting": setting_dict(row), "moved": moved})


@planning_bp.post("/api/core/planner/replan")
@requires_auth
@requires_org_scope
def replan_now():
    """The board and Planner call this as they load: stock and sales change elsewhere."""
    from app.features.planning.sales_sync import sync_sales_demand

    try:
        changed = _audit_sync(sync_sales_demand(db_session, _org_id(), today=date.today()), "page_load")
        changed += _replan("page_load")
        db_session.commit()
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify({"changed": changed})


@planning_bp.get("/api/core/planner/replan-events")
@requires_auth
@requires_org_scope
def get_replan_events():
    """What the planner changed by itself in the last two weeks, newest first."""
    from datetime import UTC, datetime

    from app.features.planning.batch_models import PlanningBatch, PlanningReplanEvent
    from app.features.planning.models import PlanningDemand

    since = datetime.now(UTC) - timedelta(days=14)
    rows = (
        db_session.query(PlanningReplanEvent, PlanningBatch, PlanningDemand)
        .join(
            PlanningBatch,
            (PlanningBatch.org_id == PlanningReplanEvent.org_id) & (PlanningBatch.id == PlanningReplanEvent.batch_id),
        )
        .join(
            PlanningDemand,
            (PlanningDemand.org_id == PlanningBatch.org_id) & (PlanningDemand.id == PlanningBatch.demand_id),
        )
        .filter(PlanningReplanEvent.org_id == _org_id(), PlanningReplanEvent.created_at >= since)
        .order_by(PlanningReplanEvent.created_at.desc(), PlanningReplanEvent.id)
        .limit(50)
        .all()
    )
    return jsonify(
        {
            "events": [
                {
                    "id": str(event.id),
                    "batch_id": str(event.batch_id),
                    "kind": event.kind,
                    "from_date": event.from_date.isoformat() if event.from_date else None,
                    "to_date": event.to_date.isoformat() if event.to_date else None,
                    "reason": event.reason,
                    "reference": demand.reference,
                    "batch_number": batch.batch_number,
                    "at": event.created_at.isoformat(),
                }
                for event, batch, demand in rows
            ]
        }
    )


@planning_bp.get("/api/core/planner/promise")
@requires_auth
@requires_org_scope
def get_promise():
    """When could a new order for n be ready? (GL-P07 B5)"""
    from app.features.planning.promise import promise

    try:
        data = {
            "source_output_id": query_text("source_output_id", max_length=38),
            "quantity": query_text("quantity", max_length=40),
            "site_id": query_text("site_id", max_length=38) or None,
        }
        result = promise(db_session, _org_id(), data, today=date.today())
    except ValueError as exc:
        return _planning_error(exc)
    return jsonify(result)
