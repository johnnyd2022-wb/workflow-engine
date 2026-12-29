"""Staff API. Every endpoint is also explicitly classified in access_policy.POLICY."""

from functools import wraps
from uuid import UUID

from flask import Blueprint, g, jsonify, render_template
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session
from app.core.security.permissions import has_permission, requires_auth
from app.features.contract_manufacturing.routes.request_payloads import (
    CustomerInput,
    EditCustomerInput,
    read_contract_body,
)
from app.features.contract_manufacturing.services import dispatches, order_facts
from app.features.contract_manufacturing.services.orders import (
    DUTY_RESPONSIBILITIES,
    MATERIALS_SOURCES,
    ORDER_STATUSES,
    ContractOrderService,
    OrderError,
    object_body,
    serialize_customer,
    serialize_line,
    serialize_order,
)
from app.utils.request_validation import InvalidInputError, query_text, read_json

bp = Blueprint(
    "contracts",
    __name__,
    template_folder="../frontend/templates",
    static_folder="../frontend/static",
    static_url_path="/contracts/static",
)


def service():
    return ContractOrderService(db_session(), UUID(g.org_id))


def _orders_out(rows):
    """Orders with their ready dates from the planner (GL-P07 B5)."""
    from app.features.planning.promise import dates_for_orders

    rows = list(rows)
    dates = dates_for_orders(db_session(), UUID(g.org_id), rows)
    return [serialize_order(row, production_access(), dates.get(str(row.id))) for row in rows]


def _order_out(row):
    return _orders_out([row])[0]


def _progress(order):
    """What the order page shows; None once an order is off or before it is confirmed."""
    if order.status not in ("confirmed", "completed"):
        return None
    facts = order_facts.facts_for(db_session(), UUID(g.org_id), [order])[order.id]
    return {
        "milestones": order_facts.milestones_dto(facts),
        "quantities": {str(line.id): order_facts.quantities_dto(facts, line.id) for line in order.lines},
        "uses_customer_materials": facts.uses_customer_materials,
        "materials": order_facts.materials_dto(facts),
    }


def sync_planner():
    """Confirmed order lines are planner demand; keep it in step after the save commits."""
    from app.features.planning.contract_sync import sync_after_order_change

    sync_after_order_change(db_session(), UUID(g.org_id), g.current_user.id)


def production_access():
    return has_permission(g.current_user, "production.view")


def guard_recipe_write(data):
    lines = data.get("lines", []) if isinstance(data, dict) else []
    if isinstance(lines, list):
        candidates = [data, *lines]
    else:
        candidates = [data]
    if not production_access() and any(
        isinstance(line, dict)
        and any(key in line for key in ("spec_reference", "process_id", "process_version_id", "source_output_id"))
        for line in candidates
    ):
        raise OrderError("Production access is required to change specification or recipe references", 403)


def handled(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except InvalidInputError as error:
            db_session.rollback()
            return error.response()
        except OrderError as error:
            db_session.rollback()
            return jsonify({"error": str(error)}), error.status
        except IntegrityError:
            db_session.rollback()
            return jsonify(
                {"error": "This reference or association already exists, or its records are unavailable."}
            ), 409

    return wrapped


@bp.get("/api/core/contract-customers")
@requires_auth
@handled
def list_customers():
    return jsonify({"customers": [serialize_customer(row) for row in service().customers()]})


@bp.post("/api/core/contract-customers")
@requires_auth
@handled
def create_customer():
    row = service().save_customer(read_json(CustomerInput).model_dump(exclude_unset=True))
    db_session.commit()
    return jsonify({"customer": serialize_customer(row)}), 201


@bp.patch("/api/core/contract-customers/<uuid:customer_id>")
@requires_auth
@handled
def update_customer(customer_id):
    row = service().save_customer(read_json(EditCustomerInput).model_dump(exclude_unset=True), customer_id)
    db_session.commit()
    return jsonify({"customer": serialize_customer(row)})


@bp.get("/api/core/contract-orders")
@requires_auth
@handled
def list_orders():
    customer_id = query_text("customer_id", max_length=38) or None
    status = query_text("status", max_length=12) or None
    return jsonify({"orders": _orders_out(service().orders(customer_id=customer_id, status=status))})


@bp.post("/api/core/contract-orders")
@requires_auth
@handled
def create_order():
    data = read_contract_body()
    guard_recipe_write(data)
    row = service().create_order(data)
    db_session.commit()
    sync_planner()
    return jsonify({"order": _order_out(row)}), 201


@bp.get("/api/core/contract-orders/<uuid:order_id>")
@requires_auth
@handled
def get_order(order_id):
    return jsonify({"order": _order_out(service().order(order_id))})


@bp.patch("/api/core/contract-orders/<uuid:order_id>")
@requires_auth
@handled
def update_order(order_id):
    row = service().update_order(order_id, read_contract_body())
    db_session.commit()
    sync_planner()
    return jsonify({"order": _order_out(row)})


@bp.post("/api/core/contract-orders/<uuid:order_id>/lines")
@requires_auth
@handled
def create_line(order_id):
    data = read_contract_body()
    guard_recipe_write(data)
    row = service().add_line(order_id, data)
    db_session.commit()
    sync_planner()
    return jsonify({"line": serialize_line(row, production_access())}), 201


@bp.patch("/api/core/contract-orders/<uuid:order_id>/lines/<uuid:line_id>")
@requires_auth
@handled
def update_line(order_id, line_id):
    data = read_contract_body()
    guard_recipe_write(data)
    row = service().update_line(order_id, line_id, data)
    db_session.commit()
    sync_planner()
    return jsonify({"line": serialize_line(row, production_access())})


@bp.post("/api/core/contract-orders/<uuid:order_id>/lines/<uuid:line_id>/batches")
@requires_auth
@handled
def link_batch(order_id, line_id):
    data = read_contract_body()
    object_body(data, {"execution_id"})
    row = service().link_batch(order_id, line_id, data.get("execution_id"))
    db_session.commit()
    return jsonify({"execution_id": str(row.execution_id), "line_id": str(row.line_id)}), 201


@bp.delete("/api/core/contract-orders/<uuid:order_id>/lines/<uuid:line_id>/batches/<uuid:execution_id>")
@requires_auth
@handled
def unlink_batch(order_id, line_id, execution_id):
    service().unlink_batch(order_id, line_id, execution_id)
    db_session.commit()
    return "", 204


# --- dispatch (GL-P08 part 2): every departure is a CCA transfer or a removal for duty ----------


@bp.get("/api/core/contract-orders/<uuid:order_id>/dispatches")
@requires_auth
@handled
def list_dispatches(order_id):
    db = db_session()
    org = UUID(g.org_id)
    can_dispatch = has_permission(g.current_user, "inventory.adjust")
    return jsonify(
        {
            "dispatches": dispatches.dispatches(db, org, order_id),
            "dispatchable": dispatches.dispatchable(db, org, order_id) if can_dispatch else [],
        }
    )


@bp.post("/api/core/contract-orders/<uuid:order_id>/dispatches")
@requires_auth
@handled
def dispatch_order(order_id):
    row = dispatches.dispatch(db_session(), UUID(g.org_id), order_id, read_contract_body(), g.current_user.id)
    db_session.commit()
    return jsonify(dispatches.dispatch_dict(row)), 201


@bp.put("/api/core/contract-orders/<uuid:order_id>/dispatches/<uuid:dispatch_id>/receipt")
@requires_auth
@handled
def record_dispatch_receipt(order_id, dispatch_id):
    row = dispatches.record_receipt(db_session(), UUID(g.org_id), order_id, dispatch_id, read_contract_body())
    db_session.commit()
    return jsonify(dispatches.dispatch_dict(row)), 200


def page_context():
    svc = service()
    return dict(
        active_page="contracts",
        duty_choices=DUTY_RESPONSIBILITIES,
        materials_choices=MATERIALS_SOURCES,
        status_choices=ORDER_STATUSES,
        crm_contacts=svc.crm_choices() if has_permission(g.current_user, "sales.view") else [],
        recipe_outputs=svc.recipe_choices() if production_access() else [],
        available_batches=svc.batch_choices() if has_permission(g.current_user, "production.record") else [],
    )


@bp.get("/core/contracts")
@requires_auth
@handled
def home():
    orders = service().orders()
    customers = service().customers() if has_permission(g.current_user, "sales.view") else []
    return render_template(
        "contracts/home.html",
        orders=_orders_out(orders),
        customers=[serialize_customer(row) for row in customers],
        **page_context(),
    )


@bp.get("/core/contracts/<uuid:order_id>")
@requires_auth
@handled
def order_page(order_id):
    order = service().order(order_id)
    return render_template("contracts/order.html", order=_order_out(order), progress=_progress(order), **page_context())
