"""API routes for evidence upload and download."""

from io import BytesIO
from pathlib import Path
from typing import Annotated
from uuid import UUID

from flask import g, jsonify, request, send_file
from pydantic import StringConstraints

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.core.security.staff_site_scope import selected_scope
from app.core.utils.log_action import log_action
from app.features.execution.evidence.evidence_service import (
    delete_evidence,
    get_evidence_for_download,
    list_evidence_for_execution,
    upload_evidence_from_temp,
)
from app.features.execution.evidence.evidence_validation import (
    get_allowed_mime_types,
    get_max_file_size_bytes,
    validate_file_streaming,
)
from app.features.execution.site_production import locked_own_batch, own_batch, own_evidence
from app.observability import get_logger
from app.utils.request_validation import CleanName, CleanText, InvalidInputError, JsonInput, read_form

logger = get_logger(__name__)


class EvidenceMetadataInput(JsonInput):
    execution_id: Annotated[CleanName, StringConstraints(max_length=36)]
    step_id: Annotated[CleanText, StringConstraints(max_length=36)] = ""


def register_routes(bp):
    @bp.route("/api/core/evidence/config", methods=["GET"])
    @requires_auth
    def evidence_config():
        """Return evidence upload limits (single source of truth for frontend)."""
        return jsonify(
            {
                "max_file_size_bytes": get_max_file_size_bytes(),
                "allowed_mime_types": get_allowed_mime_types(),
            }
        )

    @bp.route("/api/core/evidence/upload", methods=["POST"])
    @requires_auth
    def evidence_upload():
        """Upload an evidence file for an execution (optional step_id).
        Frontend may send multiple files in sequence; each is an independent record (no batch semantics)."""
        org_id = getattr(g, "org_id", None)
        if not org_id:
            return jsonify({"error": "Organisation context required"}), 400
        try:
            org_uuid = UUID(org_id) if isinstance(org_id, str) else org_id
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid organisation context"}), 400

        try:
            data = read_form(EvidenceMetadataInput)
        except InvalidInputError as exc:
            if "execution_id" in exc.errors:
                return jsonify(error="Enter a valid execution_id.", errors=exc.errors), 400
            return exc.response()
        execution_id = data.execution_id
        try:
            execution_uuid = UUID(execution_id)
        except ValueError:
            return InvalidInputError({"execution_id": "Invalid execution_id"}).response()
        try:
            step_uuid = UUID(data.step_id) if data.step_id else None
        except ValueError:
            return InvalidInputError({"step_id": "Invalid step_id"}).response()

        # Checked again under the lock below: reading the file can take as long as the connection does.
        scope = selected_scope()
        if scope is not None and own_batch(db_session, scope, execution_uuid) is None:
            return jsonify({"error": "Execution not found or access denied"}), 404

        ok, err, temp_path, content_type, original_filename, file_size = validate_file_streaming()
        if not ok:
            logger.warning("Evidence upload validate_file_streaming failed: %s", err)
            return InvalidInputError({"file": err}).response()

        # NOTE: `getattr(g, "user_email", None) or X if Y else Z` parses as
        # `(getattr(...) or X) if Y else Z` (the ternary binds looser than `or`), so a
        # prior "or fall back to g.user" clause here silently discarded a real
        # g.user_email whenever g.user was unset — which is always, since only
        # g.user_email/g.user_id/g.current_user are ever set (app/api/middleware/tenant_context.py).
        user_email = getattr(g, "user_email", None)
        uploaded_by = str(user_email) if user_email else None

        if scope is not None:
            try:
                batch, refusal = locked_own_batch(db_session, scope, execution_uuid), None
            except ValueError as exc:
                batch, refusal = None, str(exc)
            if batch is None:
                db_session.rollback()
                Path(temp_path).unlink(missing_ok=True)
                if refusal:
                    return jsonify({"error": refusal}), 400
                return jsonify({"error": "Execution not found or access denied"}), 404

        result, err_msg, status = upload_evidence_from_temp(
            org_id=org_uuid,
            execution_id=execution_uuid,
            temp_path=temp_path,
            file_name=original_filename,
            content_type=content_type,
            file_size=file_size,
            step_id=step_uuid,
            uploaded_by=uploaded_by,
        )
        if err_msg:
            logger.warning("Evidence upload_evidence returned error: %s status=%s", err_msg, status)
            return jsonify({"error": err_msg}), status

        logger.info("Evidence upload success: evidence_id=%s execution_id=%s", result.get("id"), execution_id)
        log_action(
            "upload",
            "evidence",
            result.get("id") and UUID(result["id"]),
            {"execution_id": execution_id, "file_name": original_filename, "file_size": result.get("file_size")},
            org_uuid,
            getattr(g, "user_id", None),
        )
        return jsonify(result), 201

    @bp.route("/api/core/evidence/<evidence_id>/download", methods=["GET"])
    @requires_auth
    def evidence_download(evidence_id: str):
        """Stream evidence file; verify org ownership."""
        org_id = getattr(g, "org_id", None)
        if not org_id:
            return jsonify({"error": "Organisation context required"}), 400
        try:
            org_uuid = UUID(org_id) if isinstance(org_id, str) else org_id
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid organisation context"}), 400
        try:
            eid = UUID(evidence_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid evidence ID"}), 400

        scope = selected_scope()
        if scope is not None and own_evidence(db_session, scope, eid) is None:
            return jsonify({"error": "Evidence not found or access denied"}), 404

        file_bytes, mime_type, file_name, err = get_evidence_for_download(eid, org_uuid)
        if err:
            if "not found" in err.lower() or "access denied" in err.lower():
                return jsonify({"error": err}), 404
            return jsonify({"error": err}), 400

        # inline=1 or view=1: open in browser (Content-Disposition: inline); otherwise force download
        inline = request.args.get("inline") or request.args.get("view")
        as_attachment = not (inline and str(inline).strip().lower() in ("1", "true", "yes"))

        return send_file(
            BytesIO(file_bytes),
            mimetype=mime_type or "application/octet-stream",
            as_attachment=as_attachment,
            download_name=file_name or "evidence",
        )

    @bp.route("/api/core/evidence/list", methods=["GET"])
    @requires_auth
    def evidence_list():
        """List evidence for an execution (query param: execution_id)."""
        org_id = getattr(g, "org_id", None)
        if not org_id:
            return jsonify({"error": "Organisation context required"}), 400
        try:
            org_uuid = UUID(org_id) if isinstance(org_id, str) else org_id
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid organisation context"}), 400
        execution_ids = request.args.getlist("execution_id")
        if len(execution_ids) != 1 or not execution_ids[0].strip():
            return InvalidInputError({"execution_id": "Send one execution_id."}).response()
        execution_id = execution_ids[0].strip()
        try:
            execution_uuid = UUID(execution_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid execution_id"}), 400
        scope = selected_scope()
        if scope is not None and own_batch(db_session, scope, execution_uuid) is None:
            return jsonify({"evidence": []})
        items = list_evidence_for_execution(execution_uuid, org_uuid)
        return jsonify({"evidence": items})

    @bp.route("/api/core/evidence/<evidence_id>", methods=["DELETE"])
    @requires_auth
    def evidence_delete(evidence_id: str):
        """Remove evidence for an execution (record and file). Use before completing the step."""
        org_id = getattr(g, "org_id", None)
        if not org_id:
            return jsonify({"error": "Organisation context required"}), 400
        try:
            org_uuid = UUID(org_id) if isinstance(org_id, str) else org_id
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid organisation context"}), 400
        try:
            eid = UUID(evidence_id)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid evidence ID"}), 400
        scope = selected_scope()
        if scope is not None:
            record = own_evidence(db_session, scope, eid)
            try:
                if record is None or locked_own_batch(db_session, scope, record.execution_id) is None:
                    db_session.rollback()
                    return jsonify({"error": "Evidence not found or access denied"}), 404
            except ValueError as exc:
                db_session.rollback()
                return jsonify({"error": str(exc)}), 400
        success, err_msg, status = delete_evidence(eid, org_uuid)
        if not success:
            return jsonify({"error": err_msg}), status
        return jsonify({"deleted": True}), 200
