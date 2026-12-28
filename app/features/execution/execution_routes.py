"""Execution pages and APIs. Register with register_routes(core_bp)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from flask import abort, current_app, g, jsonify, redirect, render_template, request
from pydantic import ValidationError

from app.core.backend.pagination import encode_list_cursor, parse_page_params
from app.core.backend.product_image_routes import workflow_image_url
from app.core.db import db_session
from app.core.db.models.execution import ExecutionStatus
from app.core.db.models.execution_evidence import EVIDENCE_STATUS_ACTIVE, ExecutionEvidence
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.db.repositories.product_image_repo import ProductImageRepository
from app.core.domain.execution_entry_timing import entry_timing
from app.core.domain.expiry_ready_date_rules import assert_expiry_after_ready_dates
from app.core.domain.expiry_rules import VALID_EXPIRY_UNITS, assert_warning_within_expiry
from app.core.domain.expiry_rules import duration_to_timedelta as expiry_duration_to_timedelta
from app.core.domain.inventory_quantity_guard import (
    InventoryQuantityWriteReason,
    allow_inventory_quantity_write,
)
from app.core.security.permissions import requires_auth
from app.core.security.staff_site_scope import selected_scope
from app.core.services.lot_holds import LotOnHoldError
from app.core.utils.internal_counters import inc_counter
from app.core.utils.log_action import log_action
from app.core.utils.packs import can_convert_for_lot, convert_for_lot, settle_take
from app.features.compliance_checks.checks.output_ready_date_check import is_inventory_item_ready_for_consumption
from app.features.execution.complete_step_payload import (
    MAX_COMPLETE_STEP_CONTENT_LENGTH,
    CompleteStepRequestBody,
    validate_json_blob,
)
from app.features.execution.complete_step_payload import (
    MAX_JSON_DEPTH as _STRIP_MAX_DEPTH,
)
from app.features.execution.evidence.evidence_service import (
    list_evidence_for_execution,
    list_evidence_for_executions_batch,
)
from app.features.execution.execution_data import EXECUTION_DATA_TRACE_KEYS, split_execution_data
from app.features.execution.site_production import (
    batch_for_recording,
    check_recorded,
    own_batch,
    owns_step,
    still_theirs,
)
from app.features.execution.step_outputs import (
    apply_whole_unit_rules,
    parse_output_batch_number,
    resolve_recorded_output,
)
from app.features.inventory.site_recording import chosen_site
from app.features.process_design.process_design_routes import (
    assert_flow_process_access,
    flow_process_id_from_request,
    workflow_for_recording,
)
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, JsonInput, read_json

logger = get_logger(__name__)


_ALLOWED_RETURN_PREFIX = "/core/flows"  # keep in sync with ALLOWED_PREFIX in batch-start-scripts.html
_RECORD_PICKER = "/core/record"  # keep in sync with RECORD_PICKER in batch-start-scripts.html


class CreateExecutionInput(JsonInput):
    process_id: UUID
    site_id: UUID | None = None


def _safe_flow_return_to(value, process_id) -> str:
    """
    Only allow same-app paths under /core/flows.
    Blocks open redirects, protocol-relative URLs, encoded bypasses, and path traversal.
    """
    from posixpath import normpath
    from urllib.parse import unquote, urlparse, urlunparse

    default = f"/core/flows?id={process_id}"
    if value is None or not str(value).strip():
        return default
    s0 = str(value).strip()
    # Encoded backslash (%5c) can normalize to "/" or "\" in clients — reject early.
    if "%5c" in s0.lower():
        return default
    # Decode percent-encoding (may reveal // or schemes hidden as %2F%2F…).
    # Tradeoff: decoding may transform inputs; we cap normalization at 2 passes on purpose.
    s = unquote(s0)
    if s != s0:
        s = unquote(s)
    if "\\" in s:
        return default
    low = s.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return default
    if "://" in s:
        return default
    if s.startswith("//"):
        return default
    if not s.startswith("/"):
        return default
    parsed = urlparse(s)
    # Only allow path-only relative URLs (no scheme like http:foo or file:).
    if parsed.scheme:
        return default
    if parsed.netloc:
        return default
    raw_path = parsed.path or "/"
    norm_path = normpath(raw_path)
    if norm_path in ("", "."):
        return default
    if not norm_path.startswith("/"):
        norm_path = "/" + norm_path
    if "\\" in norm_path:
        return default
    # Stay within process workspace routes (blocks /core/flows/../../admin → /admin), or the
    # Record a production step picker, which sends people here and wants them back.
    in_flows = norm_path == _ALLOWED_RETURN_PREFIX or norm_path.startswith(_ALLOWED_RETURN_PREFIX + "/")
    if not in_flows and norm_path != _RECORD_PICKER:
        return default
    if parsed.fragment:
        frag = unquote(parsed.fragment)
        if frag != parsed.fragment:
            frag = unquote(frag)
        frag_low = frag.lower().lstrip()
        if (
            frag_low.startswith("//")
            or "://" in frag_low
            or "\\" in frag_low
            or frag_low.startswith(("javascript:", "data:", "vbscript:"))
        ):
            return default
    safe = urlunparse(("", "", norm_path, "", parsed.query, parsed.fragment))
    return safe


def _prompt_value_violation(value: Any, constraint: Any) -> str | None:
    """Check a module-required execution-prompt value Core itself captured.

    Generic by design: the constraint names the prompt label and optional inclusive
    numeric bounds; which compliance rule asked for it stays with the module.
    """
    label = constraint.prompt_label
    if value is None or (isinstance(value, str) and not value.strip()):
        return constraint.message
    if constraint.minimum is None and constraint.maximum is None:
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return f'"{label}" must be a number.'
    if not number.is_finite():
        return f'"{label}" must be a number.'
    if (constraint.minimum is not None and number < constraint.minimum) or (
        constraint.maximum is not None and number > constraint.maximum
    ):
        return f'"{label}" must be between {constraint.minimum} and {constraint.maximum}.'
    return None


def _strip_trace_keys_recursive(obj: Any, depth: int = 0) -> Any:
    """
    Remove trace keys at any depth.

    **Contract:** Call only on trees that already passed ``validate_json_blob`` (same MAX_JSON_DEPTH).
    If depth exceeds the guard, something bypassed validation — fail loudly rather than return partly stripped data.
    """
    if depth > _STRIP_MAX_DEPTH:
        raise RuntimeError(
            "_strip_trace_keys_recursive exceeded MAX_JSON_DEPTH; "
            "execution_data must be validated with validate_json_blob before strip."
        )
    if isinstance(obj, dict):
        return {
            k: _strip_trace_keys_recursive(v, depth + 1) for k, v in obj.items() if k not in EXECUTION_DATA_TRACE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_trace_keys_recursive(x, depth + 1) for x in obj]
    return obj


def _strip_incoming_execution_trace_keys(execution_data: dict | None) -> dict:
    """
    Remove audit/trace keys from the client JSON payload before merge/persist (recursive).

    For HTTP: only call after ``validate_json_blob`` on the same object so depth/node invariants match.
    """
    if not execution_data:
        return {}
    cleaned = _strip_trace_keys_recursive(execution_data, 0)
    return cleaned if isinstance(cleaned, dict) else {}


def _product_available(feature: str) -> bool:
    return bool(current_app.extensions.get("product_availability", {}).get(feature, False))


def register_routes(bp):
    """Register execution routes on the existing Core endpoint namespace."""
    strip_incoming_execution_trace_keys = _strip_incoming_execution_trace_keys
    prompt_value_violation = _prompt_value_violation

    @bp.route("/core/executions/live", methods=["GET"])
    @requires_auth
    def executions_live_view():
        """Dedicated active batches experience (drill-in from Core product workflows tab)."""
        return render_template("core/core2.html", active_page="core", core2_focus="active_batches_live")

    @bp.route("/core/flows/executions/step", methods=["GET"])
    @requires_auth
    def execution_step_page():
        """
        Dedicated routeable execution step screen (replaces execute-step modal).

        Query params:
        - execution_id: required (UUID-like string)
        - process_id: required (UUID-like string)
        - return_to: optional URL for Back CTA
        """
        # Option B: reuse the existing batches/start screen as the canonical execute-step UI.
        # Keep this route as a compatibility alias.
        from urllib.parse import urlencode

        forwarded = {"id", "process_id", "execution_id", "step_id", "draft", "return_to"}
        if any(len(request.args.getlist(field)) > 1 for field in forwarded):
            abort(400)
        args = {name: value for name, value in request.args.items() if name in forwarded}
        process_id = args.get("process_id")

        # Map to the batches/start contract:
        # - process_id -> id
        # - keep execution_id, step_id, draft, return_to as-is
        if process_id and "id" not in args:
            args["id"] = process_id
        args.pop("process_id", None)

        dest = "/core/flows/batches/start"
        q = urlencode([(k, v) for k, v in args.items() if v is not None and v != ""])
        return redirect(dest + (("?" + q) if q else ""))

    @bp.route("/core/flows/batches/start", methods=["GET"])
    @requires_auth
    def flows_batches_start():
        """
        Canonical execute-step screen (Option B).

        Supports:
        - Draft start: ?draft=1&id=<process_id>&step_id=<step_id>
        - Existing execution: ?execution_id=<id>&id=<process_id>
        - Optional: return_to=<url>
        """
        process_id = flow_process_id_from_request()
        if process_id is None:
            abort(400)
        assert_flow_process_access(process_id)

        if any(
            len(request.args.getlist(field)) > 1 for field in ("id", "execution_id", "step_id", "draft", "return_to")
        ):
            abort(400)
        try:
            execution_id = UUID(request.args["execution_id"]) if request.args.get("execution_id") else None
            step_id = UUID(request.args["step_id"]) if request.args.get("step_id") else None
        except ValueError:
            abort(400)
        draft = request.args.get("draft")
        if draft not in (None, "", "0", "1", "false", "true", "False", "True"):
            abort(400)
        is_draft = str(draft or "").strip() in {"1", "true", "True"}
        if not execution_id and not is_draft:
            abort(400)
        if is_draft and not step_id:
            abort(400)

        return_to = _safe_flow_return_to(request.args.get("return_to"), process_id)
        if selected_scope() is not None:  # limited to some sites: the only page before this one they can open
            return_to = _RECORD_PICKER

        # One template for full and boosted loads: base_spa carries a boosted page's assets, and a
        # separate fragment dropped the section tabs and breadcrumb.
        return render_template(
            "processes/batch-start.html",
            active_page="core",
            process_id=str(process_id),
            execution_id=str(execution_id) if execution_id else None,
            step_id=str(step_id) if step_id else None,
            draft=is_draft,
            return_to=return_to,
        )

    @bp.route("/api/core/executions", methods=["POST"])
    @requires_auth
    def create_execution():
        """Create a new execution for a process"""
        org_id = UUID(g.org_id)
        try:
            data = read_json(CreateExecutionInput)
        except InvalidInputError as exc:
            return exc.response()

        site_id = getattr(g, "validated_site_id", None)
        scope = selected_scope()
        if scope is not None:
            try:
                site_id = chosen_site(db_session, scope, data.site_id)
            except ValueError as e:
                db_session.rollback()
                return jsonify({"error": str(e)}), 400

        repo = ExecutionRepository(db_session)
        try:
            execution = repo.create_execution(org_id=org_id, process_id=data.process_id, site_id=site_id)
            return (
                jsonify(
                    {
                        "id": str(execution.id),
                        "process_id": str(execution.process_id),
                        "status": execution.status.value,
                        "started_at": execution.started_at.isoformat() if execution.started_at else None,
                    }
                ),
                201,
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            # Log the full error for debugging but return generic message to client
            logger.exception("Error creating process")
            return jsonify({"error": "Failed to create process"}), 500

    @bp.route("/api/core/executions", methods=["GET"])
    @requires_auth
    def list_executions():
        """List executions, optionally filtered by process"""
        org_id = UUID(g.org_id)
        for field in ("process_id", "status", "count"):
            if len(request.args.getlist(field)) > 1:
                return InvalidInputError({field: "Use one value for this parameter."}).response()
        process_id_str = request.args.get("process_id")
        status_str = request.args.get("status")
        count = request.args.get("count")
        if count not in (None, "", "0", "1", "true", "false"):
            return InvalidInputError({"count": "Use true or false."}).response()

        process_id = None
        if process_id_str:
            try:
                process_id = UUID(process_id_str)
            except ValueError:
                return jsonify({"error": "Invalid process_id parameter"}), 400

        status = None
        if status_str:
            try:
                status = ExecutionStatus(status_str)
            except ValueError:
                return InvalidInputError({"status": "Choose an allowed execution status."}).response()

        repo = ExecutionRepository(db_session)

        # count=1 -> just the total (for a paginated caller's "N batches" header). No object
        # graph, no growth with history.
        if count in ("1", "true"):
            return jsonify({"count": repo.count_executions(org_id=org_id, process_id=process_id, status=status)}), 200

        try:
            page_limit, cursor = parse_page_params(request.args)
        except ValueError:
            return jsonify({"error": "Invalid limit or cursor parameter"}), 400
        executions = repo.list_executions(
            org_id=org_id,
            process_id=process_id,
            status=status,
            limit=(page_limit + 1 if page_limit is not None else None),
            cursor=cursor,
        )
        has_more = page_limit is not None and len(executions) > page_limit
        if has_more:
            executions = executions[:page_limit]

        image_versions = ProductImageRepository(db_session).workflow_image_versions(
            g.current_org_id, {execution.process_id for execution in executions}
        )

        # Batch-fetch all evidence for all executions in a single query
        executions_by_id = {str(e.id): e for e in executions}
        evidence_by_execution = list_evidence_for_executions_batch([e.id for e in executions], org_id, executions_by_id)

        # Batch-load execution event summaries
        from app.core.db.models.entity_event_summary import EntityEventSummary

        exec_ids_all = [e.id for e in executions]
        exec_summary_by_id: dict = {}
        if exec_ids_all:
            exec_ees = db_session.query(EntityEventSummary).filter(EntityEventSummary.entity_id.in_(exec_ids_all)).all()
            exec_summary_by_id = {str(r.entity_id): r.summary for r in exec_ees}

        # execution_steps is already joinedload'd by ExecutionRepository.list_executions
        # above, so the access below is in-memory, not a per-iteration query.
        result = []
        for execution in executions:
            execution_steps = execution.execution_steps or []  # nosemgrep: orm-relationship-access-in-loop
            execution_steps_sorted = sorted(execution_steps, key=lambda es: es.step_number)
            current_step = None
            ready_steps = [es for es in execution_steps_sorted if es.status.value == "ready"]
            completed_steps = [es for es in execution_steps if es.status.value == "completed"]

            if ready_steps:
                next_step = ready_steps[0]
                # Use 1-based position in execution (not raw step_number) so display is always "N of total"
                try:
                    display_index = 1 + next(i for i, es in enumerate(execution_steps_sorted) if es.id == next_step.id)
                except StopIteration:
                    display_index = next_step.step_number
                current_step = {
                    "step_number": display_index,
                    "step_id": str(next_step.step_id),
                    "name": next_step.step.name if next_step.step else None,
                }

            total_steps = execution.total_steps or len(execution_steps) if execution_steps else 0
            progress = (len(completed_steps) / total_steps * 100) if total_steps > 0 else 0

            # Extract completed_by from the last completed step (highest step_number = who finished the execution)
            completed_by = None
            for _es in reversed(execution_steps_sorted):
                if _es.execution_data and _es.execution_data.get("completed_by"):
                    completed_by = _es.execution_data["completed_by"]
                    break

            steps_payload = [
                {
                    "id": str(es.id),
                    "step_id": str(es.step_id),
                    "step_number": es.step_number,
                    "status": es.status.value,
                    "actual_inputs": es.actual_inputs or [],
                    "actual_outputs": es.actual_outputs or [],
                    "execution_data": es.execution_data or {},
                    "started_at": es.started_at.isoformat() if es.started_at else None,
                    "completed_at": es.completed_at.isoformat() if es.completed_at else None,
                    **entry_timing(es.completed_at, es.execution_data),
                    "step_name": es.step.name if es.step else None,
                    "step_inputs": es.step.inputs or [] if es.step else [],
                    "step_outputs": es.step.outputs or [] if es.step else [],
                }
                for es in execution_steps_sorted
            ]

            result.append(
                {
                    "id": str(execution.id),
                    "process_id": str(execution.process_id),
                    "status": execution.status.value,
                    "started_at": execution.started_at.isoformat() if execution.started_at else None,
                    "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
                    "product_image_url": workflow_image_url(execution.process_id, image_versions),
                    "current_step": current_step,
                    "progress": progress,
                    "total_steps": total_steps,
                    "execution_steps": steps_payload,
                    "evidence": evidence_by_execution.get(str(execution.id), []),
                    "completed_by": completed_by,
                    "created_at": execution.created_at.isoformat() if execution.created_at else None,
                    "event_summary": exec_summary_by_id.get(str(execution.id)),
                }
            )

        total_count = (
            len(result)
            if page_limit is None and cursor is None
            else repo.count_executions(org_id=org_id, process_id=process_id, status=status)
        )
        body = {"executions": result, "total_count": total_count}
        if page_limit is not None:
            body["has_more"] = has_more
            body["next_cursor"] = (
                encode_list_cursor(executions[-1].created_at, executions[-1].id) if has_more and executions else None
            )
        return jsonify(body), 200

    @bp.route("/api/core/executions/<execution_id>", methods=["GET"])
    @requires_auth
    def get_execution(execution_id: str):
        """Get an execution with its steps"""
        org_id = UUID(g.org_id)
        try:
            execution_uuid = UUID(execution_id)
        except ValueError:
            return jsonify({"error": "Invalid execution ID"}), 400

        scope = selected_scope()
        if scope is not None and own_batch(db_session, scope, execution_uuid) is None:
            return jsonify({"error": "Execution not found"}), 404

        repo = ExecutionRepository(db_session)
        execution = repo.get_execution_with_steps(execution_uuid, org_id)
        if not execution:
            return jsonify({"error": "Execution not found"}), 404
        if scope is not None:
            return jsonify(batch_for_recording(execution)), 200

        execution_steps = []
        for es in execution.execution_steps:
            execution_steps.append(
                {
                    "id": str(es.id),
                    "step_id": str(es.step_id),
                    "step_number": es.step_number,
                    "status": es.status.value,
                    "actual_inputs": es.actual_inputs or [],
                    "actual_outputs": es.actual_outputs or [],
                    "execution_data": es.execution_data or {},
                    "started_at": es.started_at.isoformat() if es.started_at else None,
                    "completed_at": es.completed_at.isoformat() if es.completed_at else None,
                    **entry_timing(es.completed_at, es.execution_data),
                    "step_name": es.step.name if es.step else None,
                    "step_inputs": es.step.inputs or [] if es.step else [],
                    "step_outputs": es.step.outputs or [] if es.step else [],
                }
            )

        evidence_list = list_evidence_for_execution(execution_uuid, org_id, execution=execution)
        image_versions = ProductImageRepository(db_session).workflow_image_versions(
            g.current_org_id, [execution.process_id]
        )

        return (
            jsonify(
                {
                    "id": str(execution.id),
                    "process_id": str(execution.process_id),
                    "product_image_url": workflow_image_url(execution.process_id, image_versions),
                    "status": execution.status.value,
                    "started_at": execution.started_at.isoformat() if execution.started_at else None,
                    "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
                    "execution_steps": execution_steps,
                    "evidence": evidence_list,
                }
            ),
            200,
        )

    @bp.route("/api/core/executions/<execution_id>/with-process", methods=["GET"])
    @requires_auth
    def get_execution_with_process(execution_id: str):
        """Single round-trip: execution (with steps + evidence) and full process definition."""
        org_id = UUID(g.org_id)
        try:
            execution_uuid = UUID(execution_id)
        except ValueError:
            return jsonify({"error": "Invalid execution ID"}), 400

        scope = selected_scope()
        if scope is not None and own_batch(db_session, scope, execution_uuid) is None:
            return jsonify({"error": "Execution not found"}), 404

        exec_repo = ExecutionRepository(db_session)
        execution = exec_repo.get_execution_with_steps(execution_uuid, org_id)
        if not execution:
            return jsonify({"error": "Execution not found"}), 404

        process_repo = ProcessRepository(db_session)
        process = process_repo.get_process_with_steps(execution.process_id, org_id)
        if not process:
            return jsonify({"error": "Process not found"}), 404
        shared = process_repo.shared_outputs(org_id, process.steps)
        if scope is not None:
            return jsonify(
                {
                    "meta": {"bundle": "execution_with_process", "minimal": False},
                    "execution": batch_for_recording(execution),
                    "process": {**workflow_for_recording(process), "shared_output_ids": shared},
                }
            ), 200

        execution_steps = []
        for es in execution.execution_steps:
            execution_steps.append(
                {
                    "id": str(es.id),
                    "step_id": str(es.step_id),
                    "step_number": es.step_number,
                    "status": es.status.value,
                    "actual_inputs": es.actual_inputs or [],
                    "actual_outputs": es.actual_outputs or [],
                    "execution_data": es.execution_data or {},
                    "started_at": es.started_at.isoformat() if es.started_at else None,
                    "completed_at": es.completed_at.isoformat() if es.completed_at else None,
                    **entry_timing(es.completed_at, es.execution_data),
                    "step_name": es.step.name if es.step else None,
                    "step_inputs": es.step.inputs or [] if es.step else [],
                    "step_outputs": es.step.outputs or [] if es.step else [],
                }
            )

        minimal = str(request.args.get("minimal") or "").strip().lower() in {"1", "true", "yes"}
        evidence_list = [] if minimal else list_evidence_for_execution(execution_uuid, org_id)

        execution_payload = {
            "id": str(execution.id),
            "process_id": str(execution.process_id),
            "status": execution.status.value,
            "started_at": execution.started_at.isoformat() if execution.started_at else None,
            "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
            "execution_steps": execution_steps,
            "evidence": evidence_list,
        }

        steps = []
        for step in process.steps:
            steps.append(
                {
                    "id": str(step.id),
                    "step_number": step.step_number,
                    "position": str(step.position) if getattr(step, "position", None) is not None else None,
                    "name": step.name,
                    "inputs": step.inputs or [],
                    "outputs": step.outputs or [],
                    "execution_prompts": step.execution_prompts or [],
                    "description": None if minimal else step.description,
                }
            )

        image_versions = ProductImageRepository(db_session).workflow_image_versions(g.current_org_id, [process.id])
        process_payload = {
            "id": str(process.id),
            "product_image_url": workflow_image_url(process.id, image_versions),
            "name": process.name,
            "description": None if minimal else process.description,
            "category": None if minimal else (process.category.value if process.category else None),
            "is_draft": None if minimal else process.is_draft,
            "created_at": None if minimal else (process.created_at.isoformat() if process.created_at else None),
            "steps": steps,
            "shared_output_ids": shared,
        }

        return jsonify(
            {
                "meta": {
                    "bundle": "execution_with_process",
                    "minimal": minimal,
                },
                "execution": execution_payload,
                "process": process_payload,
            }
        ), 200

    @bp.route("/api/core/executions/<execution_id>/steps/<execution_step_id>/complete", methods=["POST"])
    @requires_auth
    def complete_step(execution_id: str, execution_step_id: str):
        """Complete an execution step"""
        org_id = UUID(g.org_id)
        try:
            execution_uuid = UUID(execution_id)
            execution_step_uuid = UUID(execution_step_id)
        except ValueError:
            return jsonify({"error": "Invalid execution or step ID"}), 400

        content_length = request.content_length
        if content_length is not None and content_length > MAX_COMPLETE_STEP_CONTENT_LENGTH:
            return jsonify({"error": "Request body too large"}), 413

        raw_bytes = request.get_data(cache=True, as_text=False) or b""
        if len(raw_bytes) > MAX_COMPLETE_STEP_CONTENT_LENGTH:
            return jsonify({"error": "Request body too large"}), 413
        if not raw_bytes.strip():
            raw_body = {}
        else:
            if not request.is_json:
                return InvalidInputError({"_body": "Send an application/json request."}).response()
            try:
                raw_body = json.loads(raw_bytes.decode("utf-8"))
            except (ValueError, RecursionError):
                return InvalidInputError({"_body": "Send a valid JSON object."}).response()
            if not isinstance(raw_body, dict):
                return InvalidInputError({"_body": "Send a JSON object."}).response()

        try:
            parsed_body = CompleteStepRequestBody.model_validate(raw_body)
        except ValidationError as exc:
            errors = {}
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                location = error["loc"]
                field = location[0] if location and location[0] in CompleteStepRequestBody.model_fields else "_body"
                errors.setdefault(field, "Enter a valid value." if field != "_body" else "Unknown field.")
            return jsonify(error="Invalid request body", errors=errors), 400

        for field in ("actual_inputs", "actual_outputs", "execution_data"):
            try:
                validate_json_blob(getattr(parsed_body, field), path=f"$.{field}")
            except ValueError as error:
                return jsonify(error="Invalid request body", errors={field: str(error)}), 400

        actual_inputs = parsed_body.actual_inputs
        actual_outputs = parsed_body.actual_outputs
        try:
            execution_data = strip_incoming_execution_trace_keys(parsed_body.execution_data)
        except RuntimeError:
            logger.exception("execution_data trace-strip invariant violated (should follow validate_json_blob)")
            inc_counter("execution_data_strip_invariant_violations")
            return jsonify(
                {
                    "error": "Invalid request body",
                    "details": ["Payload failed sanitisation invariants"],
                }
            ), 400
        allow_consumption_override = parsed_body.allow_consumption_override
        occurred_at = parsed_body.occurred_at
        if occurred_at is not None:
            if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
                return jsonify({"error": "occurred_at must include a timezone"}), 400
            occurred_at = occurred_at.astimezone(UTC)
            if occurred_at > datetime.now(UTC) + timedelta(minutes=5):
                return jsonify({"error": "occurred_at cannot be in the future"}), 400

        # Limited to some sites: their own batch and step, before anything here can say one exists.
        scope = selected_scope()
        if scope is not None:
            if not owns_step(db_session, scope, execution_uuid, execution_step_uuid):
                return jsonify({"error": "Execution step not found"}), 404
            try:
                check_recorded(actual_inputs, actual_outputs, execution_data)
            except ValueError as error:
                return jsonify({"error": str(error)}), 400

        # Get current user from Flask g and always store in execution_data for accuracy
        # TODO: execution_data is becoming a structured contract with known fields:
        # - User metadata: completed_by, completed_by_email, completed_by_user_id
        # - Execution metadata: execution_prompts (user-entered), execution_errors, execution_warnings
        # Consider formalizing this as a schema/validator in the future to prevent drift
        user_email = getattr(g, "user_email", None)
        if user_email:
            execution_data["completed_by"] = user_email
            execution_data["completed_by_email"] = user_email
            # Also store user_id if available
            user_id = getattr(g, "user_id", None)
            if user_id:
                execution_data["completed_by_user_id"] = str(user_id)

        repo = ExecutionRepository(db_session)
        try:
            # Installed Compliant modules contribute normalized workflow rules through their
            # own platform registry. Core knows only how to verify its own operational facts
            # (such as an active evidence file), never which industry or framework requested
            # the constraint.
            if _product_available("compliant"):
                from app.features.compliant.platform.workflow_rules import completion_constraints

                policy_step = (
                    db_session.query(ExecutionStep)
                    .filter(
                        ExecutionStep.id == execution_step_uuid,
                        ExecutionStep.execution_id == execution_uuid,
                        ExecutionStep.org_id == org_id,
                    )
                    .one_or_none()
                )
                constraints = completion_constraints(
                    db_session, org_id, policy_step.step_id if policy_step is not None else None
                )
                for constraint in constraints:
                    if constraint.requirement != "prompt_value" or not constraint.prompt_label:
                        continue
                    violation = prompt_value_violation(execution_data.get(constraint.prompt_label), constraint)
                    if violation:
                        return jsonify({"error": violation, "code": constraint.code, "action": constraint.action}), 409
                evidence_constraints = [item for item in constraints if item.requirement == "active_evidence"]
                if evidence_constraints:
                    if policy_step is not None:
                        has_evidence = (
                            db_session.query(ExecutionEvidence.id)
                            .filter(
                                ExecutionEvidence.org_id == org_id,
                                ExecutionEvidence.execution_id == execution_uuid,
                                ExecutionEvidence.step_id == policy_step.step_id,
                                ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE,
                            )
                            .first()
                            is not None
                        )
                        if not has_evidence:
                            constraint = evidence_constraints[0]
                            return jsonify(
                                {
                                    "error": constraint.message,
                                    "code": constraint.code,
                                    "action": constraint.action,
                                }
                            ), 409

            # Single transaction: mark step complete + inventory + outputs commit together.
            # If validation fails after marking COMPLETED in-session, rollback so the step stays READY
            # and the client can retry (avoids "not in a state that can be completed" on the next attempt).
            execution_step = repo.complete_step(
                execution_id=execution_uuid,
                execution_step_id=execution_step_uuid,
                org_id=org_id,
                actual_inputs=actual_inputs,
                actual_outputs=actual_outputs,
                execution_data=execution_data,
                commit=False,
                completed_at_override=occurred_at,
            )

            if execution_step and scope is not None and not still_theirs(db_session, scope, execution_step.execution):
                db_session.rollback()
                execution_step = None
            if not execution_step:
                return jsonify({"error": "Execution step not found"}), 404

            db_session.flush()
            # Capture step outputs for audit (same transaction as completion)
            step_outputs_for_audit = None
            step_def = getattr(execution_step, "step", None)
            if step_def is not None:
                step_outputs_for_audit = list(step_def.outputs or []) if getattr(step_def, "outputs", None) else None

            # Initialize inventory repository once for reuse throughout this function
            inventory_repo = InventoryRepository(db_session)

            # Collect execution warnings for structured error reporting
            # FAILURE HANDLING POLICY:
            # - Errors: Block execution, persist to execution_data, return 400
            #   Examples: Invalid quantity format, unit incompatibility, missing required inventory
            # - Warnings: Allow execution to continue, persist to execution_data for audit
            #   Examples: Zero-quantity outputs (skipped), missing optional inventory items
            # This distinction ensures critical failures are caught early while non-critical issues
            # are recorded for review without blocking workflow progress.
            execution_warnings = []
            execution_errors = []

            # Consume inventory for variable inputs
            # Aggregate by inventory_item_id so the same item cannot be consumed more than available across multiple inputs
            # TRANSACTION INTEGRITY: This function must run in a single DB transaction; no commit until the end.
            # get_inventory_item_by_id_for_update holds row locks until commit/rollback.
            inventory_updates = []
            consumed_for_costing = []  # (inventory_item_id, quantity in the lot's unit) -> cost_flows
            if actual_inputs:
                consumption_by_item = {}
                for input_data in actual_inputs:
                    inventory_item_id = input_data.get("inventory_item_id")
                    if not inventory_item_id:
                        continue
                    key = str(inventory_item_id)
                    if key not in consumption_by_item:
                        consumption_by_item[key] = []
                    consumption_by_item[key].append(
                        (
                            input_data.get("quantity", 0),
                            input_data.get("unit", ""),
                            input_data.get("name", "Unknown"),
                        )
                    )

                for item_id_str, consumptions in consumption_by_item.items():
                    try:
                        inventory_item_id = UUID(item_id_str)
                    except (ValueError, TypeError):
                        execution_errors.append(f"Invalid inventory item id: {item_id_str}")
                        continue
                    try:
                        # Per-item FOR UPDATE lock with per-entry error accumulation
                        # (execution_errors above); batching would change lock-acquisition
                        # order and continue-on-error semantics for a small, bounded
                        # per-execution input list.
                        # nosemgrep: repository-get-in-for-loop
                        inventory_item = inventory_repo.get_inventory_item_by_id_for_update(inventory_item_id, org_id)
                        if not inventory_item:
                            execution_warnings.append(f"Inventory item {item_id_str} not found for input(s)")
                            continue

                        if not allow_consumption_override:
                            ready_ok, ready_err = is_inventory_item_ready_for_consumption(db_session, inventory_item)
                            if not ready_ok and ready_err:
                                execution_errors.append(ready_err)
                                continue

                        try:
                            current_quantity = Decimal(str(inventory_item.quantity))
                        except (InvalidOperation, ValueError, TypeError):
                            execution_errors.append(
                                f"Invalid quantity format for inventory item {item_id_str}: {inventory_item.quantity}"
                            )
                            continue

                        inventory_unit = inventory_item.unit or ""
                        total_converted = Decimal("0")
                        conversion_failed = False

                        for quantity_consumed, consumed_unit, input_name in consumptions:
                            if inventory_unit and not (consumed_unit or "").strip():
                                execution_errors.append(
                                    f"Input '{input_name}': unit required when inventory unit is {inventory_unit}"
                                )
                                conversion_failed = True
                                break
                            if consumed_unit and inventory_unit:
                                # A pack ("24 x 200 mL") lets a step use a lot of cases in bottles or mL.
                                if not can_convert_for_lot(consumed_unit, inventory_item):
                                    execution_errors.append(
                                        f"Cannot consume {quantity_consumed} {consumed_unit} from inventory "
                                        f"item {item_id_str} (unit: {inventory_unit}): units are incompatible"
                                    )
                                    conversion_failed = True
                                    break
                                try:
                                    qty_decimal = Decimal(str(quantity_consumed))
                                    converted = convert_for_lot(qty_decimal, consumed_unit, inventory_item)
                                except (ValueError, InvalidOperation) as conv_error:
                                    execution_errors.append(
                                        f"Failed to convert {quantity_consumed} {consumed_unit} to {inventory_unit}: {conv_error}"
                                    )
                                    conversion_failed = True
                                    break
                            else:
                                try:
                                    converted = Decimal(str(quantity_consumed))
                                except (InvalidOperation, ValueError, TypeError):
                                    execution_errors.append(
                                        f"Invalid quantity format for input '{input_name}': {quantity_consumed}"
                                    )
                                    conversion_failed = True
                                    break
                            total_converted += converted

                        if conversion_failed:
                            continue
                        # Multipacks: leave a whole number of bottles, so storage rounding of
                        # 1/24 of a case never strands the last one (packs.settle_take).
                        total_converted = settle_take(current_quantity, total_converted, inventory_item)
                        if total_converted > current_quantity:
                            execution_errors.append(
                                f"Total quantity requested for inventory item (batch) exceeds available: "
                                f"requested {total_converted} {inventory_unit or 'units'}, available {current_quantity} {inventory_unit or 'units'}"
                            )
                            continue

                        new_quantity = max(Decimal("0"), current_quantity - total_converted)
                        inventory_updates.append((inventory_item, new_quantity))
                        consumed_for_costing.append((inventory_item.id, total_converted))

                    except Exception as e:
                        logger.exception(f"Unexpected error consuming inventory {item_id_str}")
                        execution_errors.append(f"Failed to consume inventory {item_id_str}: {str(e)}")

            # FAILURE HANDLING: Block execution if critical errors occurred
            if execution_errors:
                db_session.rollback()
                return jsonify({"error": "Execution failed", "details": execution_errors}), 400

            # Create inventory items for outputs if specified
            # All non-terminal outputs are stored as intermediate products (WORK_IN_PROGRESS)
            # Terminal outputs are stored as FINAL_PRODUCT
            # This provides a live view of stock at any moment
            # TRANSACTION INTEGRITY: Collect all output creations, then commit atomically
            output_creations = []
            step_outputs_def = step_outputs_for_audit or []
            # A single-output legacy QA/R&D step is sample-only as a whole. Keep its stock
            # unsaleable without assigning the unkeyed row a definition or product identity.
            legacy_sample_step = (
                len(step_outputs_def) == 1
                and isinstance(step_outputs_def[0], dict)
                and not step_outputs_def[0].get("id")
                and (step_outputs_def[0].get("extra_data") or {}).get("sample_only")
            )
            if actual_outputs:
                recorded_outputs = list(actual_outputs)
                for index, output in enumerate(actual_outputs):
                    output_def, resolved_output_id, output_id_error = resolve_recorded_output(output, step_outputs_def)
                    if output_id_error:
                        execution_errors.append(output_id_error)
                        continue
                    output_quantity = output.get("quantity", 0)
                    output_name = output.get("name", "Unknown")

                    # QUANTITY PRECISION: Use Decimal for validation
                    try:
                        quantity_decimal = Decimal(str(output_quantity))
                        if quantity_decimal <= 0:
                            execution_warnings.append(
                                f"Skipping output '{output_name}' with zero or negative quantity: {output_quantity}"
                            )
                            continue
                    except (InvalidOperation, ValueError, TypeError):
                        execution_warnings.append(
                            f"Skipping output '{output_name}' with invalid quantity format: {output_quantity}"
                        )
                        continue

                    # Determine inventory type based on terminal step detection
                    # Use is_terminal_step field for deterministic detection
                    # Non-terminal steps produce intermediate products (work_in_progress)
                    # Terminal steps produce final products
                    inventory_type = InventoryType.WORK_IN_PROGRESS.value
                    if execution_step.is_terminal_step:
                        inventory_type = InventoryType.FINAL_PRODUCT.value

                    # sample_only override: a step's static output definition can force
                    # WORK_IN_PROGRESS regardless of terminal-step position, for outputs that
                    # must never be presented as saleable finished stock (e.g. process_templates'
                    # R&D/QA-sample templates, which are structurally single-step and therefore
                    # always terminal). Same extra_data-on-output-definition pattern custom_expiry
                    # uses below, checked here so it can override before extra_data is built.
                    output_def_extra = (output_def or {}).get("extra_data") or {}

                    if legacy_sample_step or output_def_extra.get("sample_only"):
                        inventory_type = InventoryType.WORK_IN_PROGRESS.value

                    # EXTRA_DATA DISCIPLINE: Store only source execution data (not derived data)
                    # extra_data schema:
                    # - execution_prompts: Source data from execution_step.execution_data (user-entered metadata)
                    # - execution_trace: All system/audit metadata for sourcemap traceability (completed_by, completed_at, errors, warnings)
                    # - variable_inputs: Source data from execution_step.actual_inputs (what was consumed)
                    # - variable_output: Source data from execution_step.actual_outputs (this specific output)
                    # NOTE: previous_steps_data is derived/read-only and should NEVER be persisted here
                    extra_data = {}
                    # Get execution_data from the execution_step (read from DB after refresh)
                    step_execution_data = execution_step.execution_data if execution_step.execution_data else {}
                    if step_execution_data:
                        execution_prompts, execution_trace = split_execution_data(
                            step_execution_data, completed_at=execution_step.completed_at
                        )
                        if execution_prompts:
                            extra_data["execution_prompts"] = execution_prompts
                        if execution_trace:
                            extra_data["execution_trace"] = execution_trace

                    # Store variable inputs used to produce this output
                    # Get actual_inputs from the execution_step (it was stored when the step was completed)
                    step_actual_inputs = execution_step.actual_inputs if execution_step.actual_inputs else []
                    if step_actual_inputs:
                        extra_data["variable_inputs"] = step_actual_inputs

                    extra_data["variable_output"] = dict(output)
                    if resolved_output_id is not None:
                        recorded_outputs[index] = {**output, "output_id": str(resolved_output_id)}
                        extra_data["variable_output"] = dict(recorded_outputs[index])
                    elif output_def is None:
                        extra_data["variable_output"]["output_id"] = None

                    # Custom expiry: if configured to be set at execution, validate and persist operator selection
                    ce_cfg = None
                    candidate = output_def_extra.get("custom_expiry")
                    if candidate and candidate.get("enabled"):
                        ce_cfg = candidate
                    if ce_cfg and ce_cfg.get("enabled"):
                        cfg_mode = (ce_cfg.get("mode") or "").strip()
                        if cfg_mode not in {"fixed_duration", "set_at_execution"}:
                            cfg_mode = ""
                        # Reject execution-time expiry payload when step is configured as fixed_duration
                        if cfg_mode == "fixed_duration" and output.get("custom_expiry_input"):
                            execution_errors.append(
                                f"Output '{output_name}' is configured for fixed expiry; custom expiry input is not allowed."
                            )
                        elif cfg_mode == "set_at_execution":
                            ce_in = output.get("custom_expiry_input")
                            if not isinstance(ce_in, dict) or not ce_in.get("mode"):
                                execution_errors.append(
                                    f"Output '{output_name}' requires expiry to be set during execution."
                                )
                            else:
                                in_mode = ce_in.get("mode")
                                # Validate units (reject invalid instead of normalizing)
                                du_raw = (ce_in.get("duration_unit") or "days").strip().lower()
                                wu_raw = (
                                    (ce_in.get("warning_unit") or ce_cfg.get("warning_unit") or "days").strip().lower()
                                )
                                if du_raw not in VALID_EXPIRY_UNITS:
                                    execution_errors.append(f"Output '{output_name}': invalid expiry duration unit.")
                                if wu_raw not in VALID_EXPIRY_UNITS:
                                    execution_errors.append(f"Output '{output_name}': invalid warning duration unit.")
                                # Warning fallback from step config
                                warn_val = ce_in.get("warning_value")
                                if warn_val is None:
                                    warn_val = ce_cfg.get("warning_value") or ce_cfg.get("warning_days")
                                if not warn_val and warn_val != 0:
                                    warn_val = 7
                                try:
                                    warn_val_int = int(warn_val)
                                    if warn_val_int < 0:
                                        execution_errors.append(
                                            f"Output '{output_name}': warning duration must not be negative."
                                        )
                                        warn_val_int = 7
                                except (TypeError, ValueError):
                                    warn_val_int = 7

                                if in_mode == "duration":
                                    dv = ce_in.get("duration_value")
                                    try:
                                        dv_int = int(dv) if dv is not None else 0
                                    except (TypeError, ValueError):
                                        dv_int = 0
                                    if dv_int <= 0:
                                        execution_errors.append(
                                            f"Output '{output_name}': expiry duration must be positive."
                                        )
                                    elif du_raw in VALID_EXPIRY_UNITS and wu_raw in VALID_EXPIRY_UNITS:
                                        duration_errors = assert_warning_within_expiry(
                                            output_name, dv_int, du_raw, warn_val_int, wu_raw
                                        )
                                        execution_errors.extend(duration_errors)
                                        if not duration_errors:
                                            extra_data["custom_expiry_actual"] = {
                                                "mode": "duration",
                                                "duration_value": dv_int,
                                                "duration_unit": du_raw,
                                                "warning_value": warn_val_int,
                                                "warning_unit": wu_raw,
                                            }
                                elif in_mode == "datetime":
                                    raw = ce_in.get("expiry_at")
                                    expiry_iso = None
                                    if isinstance(raw, str) and raw.strip():
                                        s = raw.strip()
                                        try:
                                            expiry_iso = datetime.fromisoformat(s.replace("Z", "+00:00")).isoformat()
                                        except Exception:
                                            expiry_iso = None
                                    if not expiry_iso:
                                        execution_errors.append(
                                            f"Output '{output_name}' has invalid expiry date/time. Choose a valid date/time."
                                        )
                                    elif wu_raw in VALID_EXPIRY_UNITS:
                                        extra_data["custom_expiry_actual"] = {
                                            "mode": "datetime",
                                            "expiry_at": expiry_iso,
                                            "warning_value": warn_val_int,
                                            "warning_unit": wu_raw,
                                        }
                                else:
                                    execution_errors.append(
                                        f"Output '{output_name}' has invalid expiry selection. Choose duration or date/time."
                                    )

                    # Ready date: if configured as set_at_execution, require and persist operator-set date
                    rd_cfg = None
                    candidate = output_def_extra.get("ready_date")
                    if (
                        candidate
                        and candidate.get("enabled")
                        and (candidate.get("mode") or "").strip() == "set_at_execution"
                    ):
                        rd_cfg = candidate
                    if rd_cfg:
                        rd_in = output.get("ready_date_input")
                        if not isinstance(rd_in, dict) or not rd_in.get("date"):
                            execution_errors.append(
                                f"Output '{output_name}' requires a date of availability to be set during execution."
                            )
                        else:
                            raw = rd_in.get("date")
                            ready_iso = None
                            # Validate ISO parseability; optional future: reject past dates if policy requires future-only.
                            if isinstance(raw, str) and raw.strip():
                                try:
                                    ready_iso = datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).isoformat()
                                except Exception:
                                    ready_iso = None
                            if not ready_iso:
                                execution_errors.append(
                                    f"Output '{output_name}' has invalid ready date. Choose a valid date."
                                )
                            else:
                                extra_data["ready_date_actual"] = {"date": ready_iso}

                    # When both expiry and ready date are set, expiry cannot be before ready date (shared invariant)
                    ready_iso_val = (extra_data.get("ready_date_actual") or {}).get("date")
                    if ready_iso_val:
                        expiry_iso_val = None
                        ce_actual = extra_data.get("custom_expiry_actual") or {}
                        if ce_actual.get("mode") == "datetime" and ce_actual.get("expiry_at"):
                            expiry_iso_val = ce_actual.get("expiry_at")
                        elif ce_actual.get("mode") == "duration" and execution_step.completed_at:
                            try:
                                dv = int(ce_actual.get("duration_value") or 0)
                                du = (ce_actual.get("duration_unit") or "days").strip().lower()
                                if du in VALID_EXPIRY_UNITS and dv > 0:
                                    delta = expiry_duration_to_timedelta(dv, du)
                                    expiry_dt = execution_step.completed_at + delta
                                    expiry_iso_val = expiry_dt.isoformat()
                            except (TypeError, ValueError):
                                pass
                        elif ce_cfg and (ce_cfg.get("mode") or "").strip() == "fixed_duration":
                            try:
                                dv = int(ce_cfg.get("duration_value") or 0)
                                du = (ce_cfg.get("duration_unit") or "days").strip().lower()
                                if du in VALID_EXPIRY_UNITS and dv > 0 and execution_step.completed_at:
                                    delta = expiry_duration_to_timedelta(dv, du)
                                    expiry_iso_val = (execution_step.completed_at + delta).isoformat()
                            except (TypeError, ValueError):
                                pass
                        if ready_iso_val and expiry_iso_val:
                            execution_errors.extend(
                                assert_expiry_after_ready_dates(output_name, ready_iso_val, expiry_iso_val)
                            )

                    # Optional: map this output to an untracked item (reconcile at completion)
                    untracked_item_id_raw = output.get("untracked_item_id")
                    untracked_item_id_uuid = None
                    if untracked_item_id_raw:
                        try:
                            untracked_item_id_uuid = UUID(untracked_item_id_raw)
                        except (ValueError, TypeError):
                            execution_warnings.append(
                                f"Invalid untracked_item_id for output '{output_name}'; skipping reconciliation."
                            )

                    parse_output_batch_number(output, output_name, extra_data, execution_warnings)

                    # Store creation parameters for atomic commit
                    source_step_name = step_def.name if step_def else None
                    output_creations.append(
                        {
                            "org_id": org_id,
                            "name": output_name,
                            "quantity": str(quantity_decimal),  # Convert Decimal to string for storage
                            "unit": output.get("unit", "units"),
                            "inventory_type": inventory_type,
                            "source_execution_id": execution_uuid,
                            "source_execution_step_id": execution_step_uuid,
                            "source_step_name": source_step_name,
                            "source_output_id": resolved_output_id,
                            "extra_data": extra_data if extra_data else None,
                            "untracked_item_id": untracked_item_id_uuid,
                            "quantity_decimal": quantity_decimal,
                            # This row's own part-filled remainder; apply_whole_unit_rules pops it.
                            "library_remainder_ml": output.get("library_remainder_ml"),
                        }
                    )
                # Keep the persisted rows aligned with the typed IDs on the produced lots.
                execution_step.actual_outputs = recorded_outputs

            # Whole bottles; remainders to Library stock (plan 1.2, app/features/execution/step_outputs.py)
            _step_process = getattr(getattr(execution_step, "step", None), "process", None)
            execution_errors.extend(apply_whole_unit_rules(output_creations, getattr(_step_process, "settings", None)))
            # Block inventory creation when output validation failed (e.g. custom_expiry warning > duration)
            if execution_errors:
                db_session.rollback()
                return jsonify({"error": "Execution failed", "details": execution_errors}), 400

            # FAILURE HANDLING: Persist warnings to execution_data for audit trail
            # Reassign (not in-place mutate) the JSONB dict: execution_data was already
            # flushed once above (db_session.flush()), so an in-place key add on the same
            # dict object is invisible to SQLAlchemy's dirty tracking (JSONB is not
            # MutableDict-wrapped) and would be silently dropped by the commit below.
            if execution_warnings:
                execution_step.execution_data = {
                    **(execution_step.execution_data or {}),
                    "execution_warnings": execution_warnings,
                }

            # TRANSACTION INTEGRITY: Commit all inventory operations atomically
            # This ensures inventory consumption and output creation are atomic per execution step
            try:
                # Apply inventory updates. Flush while still inside the guard: a step that only
                # consumes (no actual_outputs, e.g. a terminal "labelling" step consuming a
                # bottled-product item) never re-enters allow_inventory_quantity_write via
                # create_inventory_item below, so these dirty quantity changes would otherwise
                # sit unflushed until the plain db_session.commit() further down -- outside any
                # guard -- and autoflush's before_flush check would reject them right there.
                with allow_inventory_quantity_write(InventoryQuantityWriteReason.EXECUTION_STEP_INVENTORY):
                    for inventory_item, new_quantity in inventory_updates:
                        inventory_item.quantity = new_quantity
                    db_session.flush()

                from app.features.costing.flows import on_consumed, on_reconciled

                for consumed_item_id, consumed_quantity in consumed_for_costing:
                    on_consumed(
                        db_session,
                        org_id=org_id,
                        item_id=consumed_item_id,
                        quantity=consumed_quantity,
                        execution_id=execution_uuid,
                        execution_step_id=execution_step_uuid,
                        step_number=execution_step.step_number,
                    )

                # Create inventory items for outputs; when reconciling to untracked, reduce first then create only surplus
                from app.features.reconciliation.service import reconcile_output_to_untracked_reduce_only

                for output_position, output_params in enumerate(output_creations):
                    untracked_item_id = output_params.pop("untracked_item_id", None)
                    quantity_decimal = output_params.pop("quantity_decimal", None)
                    output_name = output_params.get("name", "Unknown")
                    output_unit = output_params.get("unit", "units")

                    if untracked_item_id is not None and quantity_decimal is not None:
                        rec_result = reconcile_output_to_untracked_reduce_only(
                            org_id=org_id,
                            session=db_session,
                            user_id=getattr(g, "user_id", None) and str(g.user_id),
                            user_email=user_email,
                            untracked_item_id=untracked_item_id,
                            output_quantity=quantity_decimal,
                            output_unit=output_unit,
                            output_name=output_name,
                            execution_id=execution_uuid,
                            execution_step_id=execution_step_uuid,
                            current_step_actual_inputs=actual_inputs,
                        )
                        if rec_result.get("error"):
                            execution_warnings.append(
                                f"Reconciliation for output '{output_name}': {rec_result['error']}"
                            )
                            continue
                        on_reconciled(
                            db_session,
                            org_id=org_id,
                            untracked_item_id=untracked_item_id,
                            quantity=rec_result.get("reconciled_amount"),
                            execution_id=execution_uuid,
                            execution_step_id=execution_step_uuid,
                            step_number=execution_step.step_number,
                            source_output_id=output_params.get("source_output_id"),
                            output_position=output_position,
                        )
                        surplus = quantity_decimal
                        try:
                            surplus = Decimal(rec_result["surplus"])
                        except (InvalidOperation, ValueError, TypeError):
                            surplus = quantity_decimal
                        if surplus <= 0 or abs(surplus) < Decimal("0.0001"):
                            continue
                        output_params["quantity"] = str(surplus)
                        extra = dict(output_params.get("extra_data") or {})
                        extra["reconciled_untracked_item_id"] = str(untracked_item_id)
                        extra["quantity_reconciled"] = rec_result.get("reconciled_amount", "")
                        extra["surplus_to_live"] = rec_result.get("surplus", "")
                        output_params["extra_data"] = extra

                    inventory_repo.create_inventory_item(**output_params, commit=False)

                # Single commit for all inventory operations
                db_session.commit()
            except LotOnHoldError as e:
                # GL-P02: a held lot was picked. Nothing is taken; say which lot and why.
                db_session.rollback()
                return jsonify({"error": str(e), "code": "lot_on_hold"}), 409
            except Exception as e:
                logger.exception("Failed to commit inventory operations atomically")
                db_session.rollback()
                return jsonify({"error": "Failed to update inventory", "details": str(e)}), 500

            # Audit: when completed step has custom output expiry config (non-blocking)
            try:
                if step_outputs_for_audit:
                    for out in step_outputs_for_audit:
                        if isinstance(out, dict):
                            ce = (out.get("extra_data") or {}).get("custom_expiry")
                            if ce and ce.get("enabled"):
                                user_id = getattr(g, "user_id", None)
                                log_action(
                                    "custom_output_expiry_used",
                                    "execution_step",
                                    execution_step.id,
                                    {
                                        "execution_id": str(execution_step.execution_id),
                                        "step_id": str(execution_step.step_id),
                                        "mode": ce.get("mode"),
                                        "duration_value": ce.get("duration_value"),
                                        "duration_unit": ce.get("duration_unit"),
                                        "warning_value": ce.get("warning_value"),
                                        "warning_unit": ce.get("warning_unit"),
                                        # Legacy fields (deprecated)
                                        "expiry_days": ce.get("expiry_days"),
                                        "rule_type": ce.get("rule_type", "custom_output_expiry"),
                                    },
                                    org_id,
                                    user_id,
                                )
                                break
            except Exception as audit_err:
                logger.warning(
                    "Audit log for custom_output_expiry_used failed: %s",
                    audit_err,
                    exc_info=True,
                    extra={"event": "custom_output_expiry_audit_failure"},
                )

            response_data = {
                "id": str(execution_step.id),
                "status": execution_step.status.value,
                "completed_at": execution_step.completed_at.isoformat() if execution_step.completed_at else None,
                "entered_at": (execution_step.execution_data or {}).get("entered_at"),
            }
            if execution_warnings:
                response_data["execution_warnings"] = execution_warnings
            return (jsonify(response_data), 200)
        except ValueError as e:
            db_session.rollback()
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            # Log the full error for debugging; return message and details for diagnosis
            logger.exception("Error completing execution step")
            err_detail = str(e) if e else "Unknown error"
            db_session.rollback()
            return jsonify({"error": "Failed to complete step", "details": err_detail}), 500

    @bp.route("/api/core/execution-metadata", methods=["GET"])
    @requires_auth
    def get_execution_metadata():
        """Get unique execution metadata values for search/tracing.
        Returns all unique key-value pairs from execution_data across all execution steps.
        """

        org_id = UUID(g.org_id)

        # Get all executions for this org
        execution_repo = ExecutionRepository(db_session)
        executions = execution_repo.list_executions(org_id)

        # Collect unique metadata key-value pairs
        metadata_map = {}  # key -> set of values
        metadata_items = []  # List of {key, value, execution_ids, inventory_item_ids}

        # Fields to exclude from metadata display
        exclude_fields = {"completed_by_email", "completed_by_user_id", "execution_errors"}

        # execution_steps is already joinedload'd by ExecutionRepository.list_executions
        # above, so every access below is in-memory, not a per-iteration query.
        for execution in executions:
            if not execution.execution_steps:  # nosemgrep: orm-relationship-access-in-loop
                continue
            for step in execution.execution_steps:  # nosemgrep: orm-relationship-access-in-loop
                if not step.execution_data:
                    continue
                for key, value in step.execution_data.items():
                    if key in exclude_fields:
                        continue
                    if value is None or value == "":
                        continue
                    # Convert value to string for consistency
                    str_value = str(value)
                    # Create a unique key for this metadata pair
                    pair_key = f"{key}::{str_value}"
                    if pair_key not in metadata_map:
                        metadata_map[pair_key] = {
                            "key": key,
                            "value": str_value,
                            "execution_ids": set(),
                            "execution_step_ids": set(),
                        }
                    metadata_map[pair_key]["execution_ids"].add(str(execution.id))
                    metadata_map[pair_key]["execution_step_ids"].add(str(step.id))

        # Batch-fetch all inventory items for all execution step IDs in one query.
        all_step_ids = {UUID(sid) for data in metadata_map.values() for sid in data["execution_step_ids"]}
        items_by_step: dict = {}
        if all_step_ids:
            step_items = (
                db_session.query(InventoryItem)
                .filter(InventoryItem.org_id == org_id)
                .filter(InventoryItem.source_execution_step_id.in_(all_step_ids))
                .all()
            )
            for inv_item in step_items:
                items_by_step.setdefault(inv_item.source_execution_step_id, []).append(str(inv_item.id))

        # Convert to list format
        for pair_key, data in metadata_map.items():
            inventory_item_ids = []
            for step_id in data["execution_step_ids"]:
                inventory_item_ids.extend(items_by_step.get(UUID(step_id), []))

            metadata_items.append(
                {
                    "key": data["key"],
                    "value": data["value"],
                    "display_key": data["key"].replace("_", " ").title(),
                    "execution_count": len(data["execution_ids"]),
                    "execution_ids": list(data["execution_ids"]),
                    "inventory_item_ids": inventory_item_ids,
                }
            )

        # Sort by key then value
        metadata_items.sort(key=lambda x: (x["key"].lower(), x["value"].lower()))

        return jsonify({"metadata": metadata_items}), 200
