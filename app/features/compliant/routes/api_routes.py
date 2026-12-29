"""Tenant-scoped JSON and audit-pack routes for Compliant."""

import calendar
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from uuid import UUID

from flask import Blueprint, Response, g, jsonify, render_template, send_file
from sqlalchemy.exc import IntegrityError

from app.core.backend.idempotency import idempotent_write
from app.core.db import db_session
from app.core.db.models.user import User, UserRole
from app.core.security.permissions import requires_auth, requires_role
from app.core.services.product_identity import output_labels
from app.core.utils.log_action import log_action
from app.core.utils.seen_edits import ChangedElsewhereError
from app.core.utils.time import nz_date_words, nz_midnight
from app.features.compliant import product_images, product_setup_history
from app.features.compliant import record_files as record_files_module
from app.features.compliant.models import ComplianceRecord, ComplianceReport
from app.features.compliant.modules.nz_alcohol import excise_tariff, not_alcohol, product_setup_edits
from app.features.compliant.modules.nz_alcohol.catalogue import capture_requirements, framework_by_slug
from app.features.compliant.modules.nz_alcohol.live_evidence import source_labels
from app.features.compliant.modules.nz_alcohol.national_programmes import GUIDANCE
from app.features.compliant.modules.nz_alcohol.np3_audit import evidence_playbook, np3_log_template
from app.features.compliant.modules.nz_alcohol.workflow_rules import (
    ABV_OUTPUT_MATCH,
    ABV_RULES_SETTING,
    matching_abv_rule,
    terminal_steps,
    validate_abv_output_ids,
    validate_abv_rules,
    validate_workflow_settings,
)
from app.features.compliant.np3_pack import pack_pdf
from app.features.compliant.platform.workflow_rules import workflow_context
from app.features.compliant.product_profiles import as_uuid, is_marked_not_alcohol
from app.features.compliant.record_state import RESOLVES, is_closing
from app.features.compliant.routes.validation_payloads import (
    ABVRulesInput,
    AlcoholProductInput,
    AttestationInput,
    CloseRecordInput,
    ComplianceProfileInput,
    ComplianceRecordInput,
    ExciseCreditAnswerInput,
    ExciseLeaveOutInput,
    ExciseLodgementInput,
    ExciseProductInput,
    ExciseRateInput,
    ExciseSettingsInput,
    NotAlcoholInput,
    NPLogInput,
    ReportInput,
    ReviewIntervalInput,
)
from app.features.compliant.service import ComplianceService, serialise_record
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, query_int, query_text, read_json

logger = get_logger(__name__)

api_bp = Blueprint("compliant_api", __name__)

# Settings owned by separate forms survive profile updates that omit them.
_SUBFEATURE_SETTINGS = (
    "excise_frequency",
    "excise_tracking_from",
    "stocktake_frequency",
    "stocktake_bulk_tolerance_percent",
    "np_registered_on",
    "np_registered_as",
)
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _local_day(moment: str | None) -> str:
    """The day a stored time falls on here, for a report someone reads."""
    return nz_date_words(datetime.fromisoformat(moment)) if moment else ""


def _csv_safe(value):
    """Neutralise formula/DDE injection in a CSV cell.

    ``title``/``evidence_reference`` are free text a caller controls (validated only for
    length, not content) that ends up opened by an auditor in Excel/Sheets/LibreOffice. A
    cell whose text begins with a formula-trigger character is prefixed with a leading
    apostrophe so spreadsheet software renders it as text instead of evaluating it.
    """
    text = "" if value is None else str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def _production_records_cell(refs: list[str], labels: dict[str, str], omitted: int = 0) -> str:
    """The CSV's "Production records" cell: readable labels in order, never a raw id, and a
    "+N more" when the audit listed only the most recent records."""
    named = sorted({labels[ref] for ref in refs if ref in labels}, key=str.casefold)
    missing = len({ref for ref in refs if ref not in labels})
    if missing:
        named.append(f"{missing} production record{'s' if missing != 1 else ''} unavailable")
    if omitted:
        named.append(f"+{omitted} more")
    return "; ".join(named)


_NP_PROGRAMMES = ("np1", "np2", "np3")


def _np_programme() -> str:
    """The org's national programme; the verification workspace serves NP1, NP2 and NP3 (plan 2.4b)."""
    profile = _service().get_profile(_org_id())
    programme = ((profile.settings or {}) if profile else {}).get("food_control_programme", "np3")
    return programme if programme in _NP_PROGRAMMES else "np3"


def _service() -> ComplianceService:
    return ComplianceService(db_session())


def _org_id() -> UUID:
    return UUID(g.org_id)


def _date(value, field: str):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be YYYY-MM-DD") from None


def _add_months(value: date, months: int) -> date:
    """Keep recurring reviews on a calendar cadence, including month ends."""
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(value.day, calendar.monthrange(year, month)[1]))


def _decimal(value, field: str) -> str | None:
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite():
            return str(number)
    except InvalidOperation:
        pass
    raise ValueError(f"{field} must be a finite number") from None


@api_bp.route("/api/compliant/overview", methods=["GET"])
@requires_auth
def overview():
    return jsonify(_service().overview(_org_id())), 200


@api_bp.route("/api/compliant/core-sources", methods=["GET"])
@requires_auth
def core_sources():
    """Search selectable Core proof without exposing another tenant's records."""
    try:
        kind = query_text("kind", max_length=14)
        query = query_text("q", max_length=100)
        offset = query_int("offset", default=0, minimum=0, maximum=10000)
    except InvalidInputError as exc:
        return exc.response()
    if kind not in {"file", "execution-step", "execution", "movement"}:
        return InvalidInputError({"kind": "Choose an allowed source type."}).response()
    return jsonify(_service().search_core_sources(_org_id(), kind, query, offset)), 200


@api_bp.route("/api/compliant/np3-audit", methods=["GET"])
@requires_auth
def np3_audit():
    try:
        export_format = query_text("format", default="json", max_length=4)
        if export_format not in {"", "json", "csv", "pdf"}:
            raise InvalidInputError({"format": "Choose json, csv or pdf."})
        audit = _service().np3_audit(_org_id())
        audit["products"] = product_images.pack_products(db_session, _org_id())
    except InvalidInputError as exc:
        return exc.response()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    if export_format in {"", "json"}:
        return jsonify(audit), 200

    if export_format == "pdf":
        return Response(
            pack_pdf(db_session, _org_id(), audit),
            mimetype="application/pdf",
            headers={"Content-Disposition": "attachment; filename=np3-verification-evidence.pdf"},
        )

    refs = [[ref for item in row["derived_evidence"] for ref in item["source_refs"]] for row in audit["rows"]]
    labels = source_labels(db_session, _org_id(), (ref for row_refs in refs for ref in row_refs))
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Category",
            "Verification topic",
            "Status",
            "Evidence records",
            "Evidence references",
            "Production records",
            "Last recorded",
        ]
    )
    for row, row_refs in zip(audit["rows"], refs, strict=True):
        writer.writerow(
            [
                _csv_safe(row["category"]),
                _csv_safe(row["topic"]),
                _csv_safe(row["state"]),
                _csv_safe("; ".join(row["evidence_titles"])),
                _csv_safe("; ".join(row["evidence_references"])),
                _csv_safe(
                    _production_records_cell(
                        row_refs, labels, sum(item.get("source_refs_omitted", 0) for item in row["derived_evidence"])
                    )
                ),
                _csv_safe(row["latest_recorded_at"] or ""),
            ]
        )
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=np3-verification-evidence.csv"},
    )


@api_bp.route("/api/compliant/np3-audit/checks/<control_id>", methods=["GET"])
@requires_auth
def np3_audit_check(control_id: str):
    """Return the one check a user chose to inspect in full."""
    try:
        audit = _service().np3_audit(_org_id())
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    row = next((item for item in audit["rows"] if item["control_id"] == control_id), None)
    if row is None:
        return jsonify({"error": "Unknown NP3 check"}), 404
    return jsonify({"check": row, "verification": audit["verification"], "available_staff": audit["staff"]}), 200


@api_bp.route("/api/compliant/np3-audit/checks/<control_id>/settings", methods=["PUT"])
@requires_auth
@requires_role(UserRole.ADMIN)
def update_np3_check_settings(control_id: str):
    if control_id not in dict((framework_by_slug(f"{_np_programme()}-food-control") or {}).get("controls", ())):
        return jsonify({"error": "Unknown NP3 check"}), 404
    try:
        data = read_json(ReviewIntervalInput)
    except InvalidInputError as exc:
        return exc.response()
    profile = _service().get_profile(_org_id())
    if profile is None or not profile.enabled:
        return jsonify({"error": "Configure Compliance before changing NP3 check settings"}), 409
    settings = dict(profile.settings or {})
    intervals = dict(settings.get("np3_check_review_intervals") or {})
    intervals[control_id] = data.review_interval_months
    settings["np3_check_review_intervals"] = intervals
    profile = _service().upsert_profile(_org_id(), {"settings": settings})
    log_action("update", "compliance_profile", profile.id, {"np3_check_review_interval": control_id})
    return jsonify({"review_interval_months": intervals[control_id]}), 200


@api_bp.route("/api/compliant/np3-audit/attestations", methods=["POST"])
@requires_auth
@idempotent_write("np3_attestation")  # GL-U03: a retried save adds the evidence once
def attest_np3_check():
    """Append a focused NP3 self-review without exposing the generic record register."""
    try:
        data = read_json(AttestationInput)
    except InvalidInputError as exc:
        return exc.response()
    control_id = data.control_id
    framework = framework_by_slug(f"{_np_programme()}-food-control") or {}
    controls = dict(framework.get("controls", ()))
    if control_id not in controls:
        return jsonify({"error": "Unknown NP3 check"}), 400
    how_we_meet = data.how_we_meet.strip()
    if not how_we_meet:
        return InvalidInputError({"how_we_meet": "Describe how you meet this requirement."}).response()
    if not data.confirmed:
        return jsonify({"error": "Confirm that you reviewed this check before signing it off"}), 400
    review_interval_months = data.review_interval_months
    evidence_reference = data.evidence_reference or None
    source_refs = data.source_refs
    profile = _service().get_profile(_org_id())
    if profile is None or not profile.enabled:
        return jsonify({"error": "Configure Compliance before signing off checks"}), 409
    if (profile.settings or {}).get("food_control_programme", "np3") not in _NP_PROGRAMMES:
        return jsonify({"error": "Select a national programme in Configuration before signing off checks"}), 409
    invalid_source_refs = _service().invalid_core_source_references(_org_id(), source_refs)
    if invalid_source_refs:
        logger.warning("access_denied", reason="source_ref_not_in_org", feature="compliant", org_id=str(_org_id()))
        return jsonify({"error": "Each Production record reference must be a record in this organisation"}), 400
    evidence_fields = data.evidence_fields
    allowed_evidence_fields = {field["key"] for field in evidence_playbook(control_id)["fields"]}
    if not set(evidence_fields).issubset(allowed_evidence_fields):
        return jsonify({"error": "Evidence fields do not match this NP3 check"}), 400
    today = date.today()
    record = _service().add_record(
        _org_id(),
        g.current_user.id,
        {
            "framework_slug": framework["slug"],
            "control_id": control_id,
            "record_type": "attestation",
            "status": "complete",
            "title": f"{GUIDANCE[_np_programme()]['short']} review: {controls[control_id]}",
            "due_date": _add_months(today, review_interval_months),
            "evidence_reference": evidence_reference,
            "source_refs": source_refs,
            "details": {
                "how_we_meet": how_we_meet,
                "review_interval_months": review_interval_months,
                "np3_guidance_version": framework.get("version"),
                "attestation_confirmed": True,
                "evidence_fields": evidence_fields,
            },
        },
    )
    log_action("create", "compliance_record", record.id, {"framework": framework["slug"], "control": control_id})
    return jsonify({"record": serialise_record(record)}), 201


@api_bp.route("/api/compliant/np3-audit/checks/<control_id>/logs", methods=["POST"])
@requires_auth
@idempotent_write("np3_log")  # GL-U03: a retried save adds the evidence once
def add_np3_check_log(control_id: str):
    """Append a control-specific operational log entry from the check workspace."""
    template = np3_log_template(control_id)
    framework = framework_by_slug(f"{_np_programme()}-food-control") or {}
    controls = dict(framework.get("controls", ()))
    if control_id not in controls or template is None:
        return jsonify({"error": "This NP3 check does not have a built-in log"}), 404
    try:
        fields = read_json(NPLogInput).fields
    except InvalidInputError as exc:
        return exc.response()
    template_fields = {field["key"]: field for field in template["fields"]}
    if not set(fields).issubset(template_fields):
        return jsonify({"error": "Log fields do not match this NP3 check"}), 400
    normalised: dict[str, str] = {}
    for key, definition in template_fields.items():
        raw_value = fields.get(key, "")
        if raw_value is None:
            raw_value = ""
        value = raw_value.strip()
        if definition.get("required") and not value:
            return jsonify({"error": f"{definition['label']} is required"}), 400
        if definition.get("type") == "date" and value:
            try:
                date.fromisoformat(value)
            except ValueError:
                return jsonify({"error": f"{definition['label']} must be YYYY-MM-DD"}), 400
        if definition.get("type") == "select" and value:
            allowed = {option[0] for option in definition.get("options", ())}
            if value not in allowed:
                return jsonify({"error": f"{definition['label']} has an invalid option"}), 400
        if value:
            normalised[key] = value
    employee_id = normalised.get("employee_user_id")
    owner_user_id = None
    if employee_id:
        try:
            owner_user_id = UUID(employee_id)
        except ValueError:
            return jsonify({"error": "Employee must be a user in this organisation"}), 400
        employee = (
            db_session()
            .query(User)
            .filter(User.id == owner_user_id, User.org_id == _org_id(), User.is_active.is_(True))
            .one_or_none()
        )
        if employee is None:
            return jsonify({"error": "Employee must be an active user in this organisation"}), 400
    profile = _service().get_profile(_org_id())
    if (
        profile is None
        or not profile.enabled
        or (profile.settings or {}).get("food_control_programme", "np3") not in _NP_PROGRAMMES
    ):
        return jsonify({"error": "Configure a national programme before adding a log entry"}), 409
    status = "open" if normalised.get("result") == "action-required" else "complete"
    if status == "open" and not (normalised.get("corrective_action") or normalised.get("cause_and_action")):
        return jsonify({"error": "Describe the corrective action when follow-up is required"}), 400
    event_date = _date(normalised.get("event_date"), "event_date") or date.today()
    if status == "open" and event_date.year == date.max.year and event_date.month == 12:
        return InvalidInputError({"fields.event_date": "Choose a date that allows a follow-up next month."}).response()
    record = _service().add_record(
        _org_id(),
        g.current_user.id,
        {
            "framework_slug": framework["slug"],
            "control_id": control_id,
            "record_type": template["record_type"],
            "status": status,
            "title": f"{GUIDANCE[_np_programme()]['short']} log: {template['title']}",
            "period_start": event_date,
            "due_date": _add_months(event_date, 1) if status == "open" else None,
            "owner_user_id": owner_user_id,
            "details": {
                "np3_log_type": template["key"],
                "log_fields": normalised,
                "np3_guidance_version": framework.get("version"),
            },
        },
    )
    log_action(
        "create",
        "compliance_record",
        record.id,
        {"framework": framework["slug"], "control": control_id, "log": template["key"]},
    )
    return jsonify({"record": serialise_record(record)}), 201


def _np3_record(record_id: str) -> ComplianceRecord | None:
    """The org's own NP attestation or log entry, or None (also for another org's id)."""
    try:
        rid = UUID(record_id)
    except ValueError:
        return None
    record = (
        db_session.query(ComplianceRecord)
        .filter(ComplianceRecord.id == rid, ComplianceRecord.org_id == _org_id())
        .one_or_none()
    )
    if record is None or record.framework_slug not in {f"{programme}-food-control" for programme in _NP_PROGRAMMES}:
        return None
    if is_closing(record):  # not shown as a record of its own, so a file on it would never be seen
        return None
    is_log = bool((record.details or {}).get("np3_log_type"))
    return record if record.record_type == "attestation" or is_log else None


@api_bp.route("/api/compliant/np3-audit/records/<record_id>/files", methods=["POST"])
@requires_auth
def attach_np3_record_file(record_id: str):
    """Attach a PDF or image to an NP attestation or log entry the org already recorded."""
    record = _np3_record(record_id)
    if record is None:
        return jsonify({"error": "Record not found"}), 404
    if record_files_module.file_count(db_session, _org_id(), record.id) >= record_files_module.MAX_FILES_PER_RECORD:
        return (
            jsonify({"error": f"At most {record_files_module.MAX_FILES_PER_RECORD} files can be attached to a record"}),
            409,
        )
    temp_path, mime, name, _size, error = record_files_module.receive_upload()
    if temp_path is None:
        return jsonify({"error": error}), 400
    row = record_files_module.attach_file(db_session, _org_id(), record, g.current_user.id, temp_path, mime, name)
    log_action("create", "compliance_record_file", row.id, {"record_id": str(record.id), "mime_type": mime})
    attached = record_files_module.files_by_record(db_session, _org_id(), [record.id])[record.id]
    return jsonify({"file": next(item for item in attached if item["id"] == str(row.id))}), 201


@api_bp.route("/api/compliant/np3-audit/records/<record_id>/files/<file_id>", methods=["GET"])
@requires_auth
def download_np3_record_file(record_id: str, file_id: str):
    record = _np3_record(record_id)
    try:
        fid = UUID(file_id)
    except ValueError:
        fid = None
    row = record_files_module.get_file(db_session, _org_id(), record.id, fid) if record and fid else None
    content = record_files_module.read_content(row) if row else None
    if row is None or content is None:
        return jsonify({"error": "File not found"}), 404
    response = send_file(
        BytesIO(content), mimetype=row.mime_type, as_attachment=True, download_name=row.file_name, max_age=0
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@api_bp.route("/api/compliant/capture-context", methods=["GET"])
@requires_auth
def capture_context():
    """Return module-contributed workflow extensions in Core's generic contract.

    ``?step_id=`` (the step definition being executed) adds any rules that apply only to
    that step; without it, only rules that apply to every step are returned.
    """
    try:
        raw_step_id = query_text("step_id", max_length=36)
    except InvalidInputError as exc:
        return exc.response()
    step_id = None
    if raw_step_id:
        try:
            step_id = UUID(raw_step_id)
        except ValueError:
            return jsonify({"error": "step_id must be a UUID"}), 400
    return jsonify(workflow_context(db_session(), _org_id(), step_id)), 200


def _abv_rules_payload(org_id: UUID) -> dict:
    """Every workflow's final-step outputs, and which ABV rule (if any) covers each one."""
    profile = _service().get_profile(org_id)
    rules = list(((profile.settings or {}) if profile else {}).get(ABV_RULES_SETTING) or [])
    labels = output_labels(db_session(), org_id)
    candidates = []
    for process, step in terminal_steps(db_session(), org_id):
        for output in step.outputs or []:
            name = str((output or {}).get("name") or "").strip() if isinstance(output, dict) else ""
            if not name:
                continue
            output_id = as_uuid(output.get("id"))
            rule = matching_abv_rule(name, rules, output_id)
            candidates.append(
                {
                    "process_id": str(process.id),
                    "process_name": process.name,
                    "is_draft": bool(process.is_draft),
                    "step_id": str(step.id),
                    "step_name": step.name,
                    "output_id": str(output_id) if output_id else None,
                    "output_name": name,
                    "output_label": labels.get(str(output.get("id")), name),
                    "matched_rule": rule,
                }
            )
    return {"rules": rules, "candidates": candidates, "enabled": bool(profile and profile.enabled)}


@api_bp.route("/api/compliant/nz-alcohol/abv-rules", methods=["GET"])
@requires_auth
def get_abv_rules():
    return jsonify(_abv_rules_payload(_org_id())), 200


@api_bp.route("/api/compliant/nz-alcohol/abv-rules", methods=["PUT"])
@requires_auth
@requires_role(UserRole.ADMIN)
def update_abv_rules():
    """Replace only the ABV product rules; every other profile setting is left untouched."""
    try:
        rules = read_json(ABVRulesInput).rules
    except InvalidInputError as exc:
        return exc.response()
    error = validate_abv_rules(rules)
    if error:
        return jsonify({"error": error}), 400
    profile = _service().get_profile(_org_id())
    if profile is None:
        return jsonify({"error": "Configure Compliance before adding ABV rules"}), 409
    error = validate_abv_output_ids(
        db_session(), _org_id(), rules, (profile.settings or {}).get(ABV_RULES_SETTING) or []
    )
    if error:
        return jsonify({"error": error}), 400
    cleaned = [
        {"match_type": ABV_OUTPUT_MATCH, "output_id": str(as_uuid(rule["output_id"]))}
        if rule["match_type"] == ABV_OUTPUT_MATCH
        else {"pattern": rule["pattern"].strip(), "match_type": rule["match_type"]}
        for rule in rules
    ]
    _service().upsert_profile(_org_id(), {"settings": {**(profile.settings or {}), ABV_RULES_SETTING: cleaned}})
    log_action("update", "compliance_profile", profile.id, {ABV_RULES_SETTING: len(cleaned)})
    return jsonify(_abv_rules_payload(_org_id())), 200


@api_bp.route("/api/compliant/profile", methods=["PUT"])
@requires_auth
@requires_role(UserRole.ADMIN)
def update_profile():
    try:
        data = read_json(ComplianceProfileInput).model_dump(mode="json", exclude_unset=True)
    except InvalidInputError as exc:
        return exc.response()
    preserve_abv_rules = data.pop("preserve_abv_rules", False)
    settings = data.get("settings")
    if settings is not None:
        check_intervals = settings.get("np3_check_review_intervals")
        if check_intervals is not None:
            controls = dict((framework_by_slug(f"{_np_programme()}-food-control") or {}).get("controls", ()))
            if not set(check_intervals).issubset(controls):
                return jsonify({"error": "np3_check_review_intervals must contain valid NP3 checks and intervals"}), 400
        workflow_settings_error = validate_workflow_settings(settings)
        if workflow_settings_error:
            return jsonify({"error": workflow_settings_error}), 400
    if settings is not None:
        # Settings owned by their own screens (ABV rules, excise) survive a save of the
        # main configuration form. Replay clients can still replace the ABV rules by
        # omitting them from a full profile snapshot.
        existing = getattr(_service().get_profile(_org_id()), "settings", None) or {}
        if ABV_RULES_SETTING in settings:
            error = validate_abv_output_ids(
                db_session(), _org_id(), settings[ABV_RULES_SETTING], existing.get(ABV_RULES_SETTING) or []
            )
            if error:
                return jsonify({"error": error}), 400
            for rule in settings[ABV_RULES_SETTING]:
                if rule["match_type"] == ABV_OUTPUT_MATCH:
                    rule["output_id"] = str(as_uuid(rule["output_id"]))
        for key in _SUBFEATURE_SETTINGS:
            if key not in settings and key in existing:
                settings[key] = existing[key]
        if preserve_abv_rules and ABV_RULES_SETTING not in settings and ABV_RULES_SETTING in existing:
            settings[ABV_RULES_SETTING] = existing[ABV_RULES_SETTING]
        data = {**data, "settings": settings}
    profile = _service().upsert_profile(_org_id(), data)
    log_action("update", "compliance_profile", profile.id, {"enabled": profile.enabled})
    return jsonify({"profile": _service().overview(_org_id())["profile"]}), 200


@api_bp.route("/api/compliant/alcohol-products", methods=["GET"])
@requires_auth
def list_alcohol_products():
    products = _service().product_profiles(_org_id())
    return jsonify(
        {
            "products": [
                {
                    "id": str(product.id),
                    "inventory_name": product.inventory_name,
                    "output_id": str(product.output_id) if product.output_id else None,
                    "needs_output": product.output_id is None,
                    "product_type": product.product_type,
                    "abv_percent": str(product.abv_percent) if product.abv_percent is not None else None,
                    "pack_volume_ml": str(product.pack_volume_ml) if product.pack_volume_ml is not None else None,
                    "customs_product_code": product.customs_product_code,
                    "is_active": product.is_active,
                }
                for product in products
            ]
        }
    ), 200


@api_bp.route("/api/compliant/alcohol-products", methods=["POST"])
@requires_auth
@requires_role(UserRole.ADMIN)
def create_alcohol_product():
    try:
        data = read_json(AlcoholProductInput).model_dump()
    except InvalidInputError as exc:
        return exc.response()
    # The profile is its workflow output (wb NAMEID-EXCISE); the label is the output's, never typed.
    org_id = _org_id()
    outputs = [o for o in product_images.final_outputs(db_session, org_id) if o["output_id"] == data["output_id"]]
    if len(outputs) != 1:
        return InvalidInputError({"output_id": "Choose one of your workflows' final outputs."}).response()
    if is_marked_not_alcohol(db_session, org_id, data["output_id"]):
        return jsonify({"error": "That product is marked as not alcohol. Undo that in Customs settings first."}), 409
    data["customs_product_code"] = data["customs_product_code"] or None
    data["inventory_name"] = _profile_label(org_id, outputs[0])
    data["process_id"] = outputs[0]["process_id"]
    try:
        product = _service().add_product_profile(org_id, data)
    except IntegrityError as exc:
        db_session.rollback()
        if "uq_compliance_alcohol_product_org_output" in str(exc):
            return jsonify({"error": "That workflow output already has a profile"}), 409
        if "uq_compliance_alcohol_product_org_name" in str(exc):
            return jsonify({"error": "The product label was just taken. Reload and try again."}), 409
        raise
    log_action("create", "compliance_alcohol_product_profile", product.id, {"product_type": data["product_type"]})
    return jsonify(
        {
            "product": {
                "id": str(product.id),
                "inventory_name": product.inventory_name,
                "output_id": str(product.output_id),
            }
        }
    ), 201


@api_bp.route("/api/compliant/records", methods=["GET"])
@requires_auth
def list_records():
    try:
        framework_slug = query_text("framework", max_length=80) or None
        control_id = query_text("control", max_length=160) or None
        before = query_text("before", max_length=36) or None
        limit = query_int("limit", default=200, minimum=1, maximum=200)
    except InvalidInputError as exc:
        return exc.response()
    if framework_slug and framework_by_slug(framework_slug) is None:
        return jsonify({"error": "Unknown framework"}), 400
    try:
        page = _service().records_page(_org_id(), framework_slug, control_id, UUID(before) if before else None, limit)
    except (LookupError, ValueError):
        return InvalidInputError({"before": "Send the id of a record in this list."}).response()
    return jsonify(page), 200


@api_bp.route("/api/compliant/records/<record_id>/close", methods=["POST"])
@requires_auth
@idempotent_write("compliance_record_close")
def close_record(record_id: str):
    """Close an open or failed record by saying what was done. It stays in the history."""
    try:
        rid = UUID(record_id)
    except ValueError:
        return jsonify({"error": "Record not found"}), 404
    try:
        note = read_json(CloseRecordInput).note.strip()
    except InvalidInputError as exc:
        return exc.response()
    if not note:
        return InvalidInputError({"note": "Say what was done."}).response()
    try:
        record = _service().close_record(_org_id(), g.current_user, rid, note)
    except ValueError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc)}), 409
    if record is None:
        return jsonify({"error": "Record not found"}), 404
    log_action("close", "compliance_record", rid, {"closed_by_record": str(record.id), "control": record.control_id})
    return jsonify({"record": serialise_record(record)}), 201


@api_bp.route("/api/compliant/records", methods=["POST"])
@requires_auth
@idempotent_write("compliance_record")  # GL-U03: a retried save adds the evidence once
def create_record():
    try:
        data = read_json(ComplianceRecordInput)
    except InvalidInputError as exc:
        return exc.response()
    framework_slug = data.framework_slug
    framework = framework_by_slug(framework_slug)
    if framework is None:
        return jsonify({"error": "Unknown framework"}), 400
    control_ids = {control_id for control_id, _ in framework["controls"]}
    control_id = data.control_id
    if control_id not in control_ids:
        return jsonify({"error": "Unknown control for framework"}), 400
    record_data = data.model_dump(exclude={"declared_litres_of_alcohol"})
    details = record_data["details"]
    if RESOLVES in details:
        return jsonify({"error": "Close a record from the record itself"}), 400
    if data.declared_litres_of_alcohol is not None:
        details["declared_litres_of_alcohol"] = str(data.declared_litres_of_alcohol)
    if "declared_litres_of_alcohol" in details:
        try:
            _decimal(details["declared_litres_of_alcohol"], "declared_litres_of_alcohol")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    record_data["evidence_reference"] = data.evidence_reference or None
    if (
        record_data["period_start"]
        and record_data["period_end"]
        and record_data["period_end"] < record_data["period_start"]
    ):
        return jsonify({"error": "period_end cannot be before period_start"}), 400
    profile = _service().get_profile(_org_id())
    if profile is None or not profile.enabled:
        return jsonify({"error": "Configure Compliance before adding records"}), 409
    requirements = capture_requirements(framework_slug, control_id, profile.settings or {})
    if requirements.get("record_types") and record_data["record_type"] not in requirements["record_types"]:
        allowed = ", ".join(requirements["record_types"])
        return jsonify({"error": f"This control requires a {allowed} record"}), 400
    if requirements.get("period") and (not record_data["period_start"] or not record_data["period_end"]):
        return jsonify({"error": "This control requires both period start and period end"}), 400
    if requirements.get("due_date") and not record_data["due_date"]:
        return jsonify({"error": "This control requires a review or expiry date"}), 400
    if requirements.get("evidence") and not record_data["evidence_reference"]:
        return jsonify({"error": "This control requires an evidence reference"}), 400
    if requirements.get("source_refs") and not record_data["source_refs"]:
        return jsonify({"error": "This control requires a linked Production record reference"}), 400
    invalid_source_refs = _service().invalid_core_source_references(_org_id(), record_data["source_refs"])
    if invalid_source_refs:
        # A source_ref that parses as a UUID but doesn't resolve inside this org is a
        # tenant-boundary probe (or a stale reference) the route turns into an ordinary
        # 400 -- without this it leaves no trace. Same `access_denied` event name
        # app/core/security/permissions.py and inventory_repo.py use, so one query
        # covers all three.
        logger.warning(
            "access_denied",
            reason="source_ref_not_in_org",
            feature="compliant",
            org_id=str(_org_id()),
            invalid_source_refs=invalid_source_refs,
        )
        return jsonify({"error": "Each Production record reference must be a record in this organisation"}), 400
    missing_fields = [
        field for field in requirements.get("fields", ()) if not record_data.get(field) and not details.get(field)
    ]
    if missing_fields:
        return jsonify({"error": f"This control requires: {', '.join(missing_fields)}"}), 400
    record = _service().add_record(_org_id(), g.current_user.id, record_data)
    log_action("create", "compliance_record", record.id, {"framework": framework_slug, "control": control_id})
    return jsonify({"record": serialise_record(record)}), 201


@api_bp.route("/api/compliant/reports/<framework_slug>", methods=["POST"])
@requires_auth
def create_report(framework_slug: str):
    try:
        data = read_json(ReportInput)
        if data.period_start and data.period_end and data.period_start > data.period_end:
            raise InvalidInputError({"period_end": "Choose a date on or after the period start."})
        report = _service().build_audit_pack(
            _org_id(),
            framework_slug,
            g.current_user.id,
            data.period_start,
            data.period_end,
        )
    except InvalidInputError as exc:
        return exc.response()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    log_action("create", "compliance_report", UUID(report["report_id"]), {"framework": framework_slug})
    return jsonify({"report": report, "view_url": f"/api/compliant/reports/{report['report_id']}?format=html"}), 201


@api_bp.route("/api/compliant/reports/<report_id>", methods=["GET"])
@requires_auth
def get_report(report_id: str):
    try:
        report_uuid = UUID(report_id)
    except ValueError:
        return jsonify({"error": "Invalid report id"}), 400
    report = (
        db_session()
        .query(ComplianceReport)
        .filter(ComplianceReport.id == report_uuid, ComplianceReport.org_id == _org_id())
        .one_or_none()
    )
    if report is None:
        # A rejected org-scoped report lookup is a tenant-boundary probe (or a stale/
        # mistyped id) the route turns into a generic 404 -- must not distinguish
        # "doesn't exist" from "exists in another org" in status code or body (spec), so
        # the log doesn't try to either. Same `access_denied` event name as
        # permissions.py/inventory_repo.py, so one query covers all three.
        logger.warning(
            "access_denied",
            reason="report_not_found_or_cross_org",
            feature="compliant",
            org_id=str(_org_id()),
            report_id=str(report_uuid),
        )
        return jsonify({"error": "Report not found"}), 404
    try:
        output = query_text("format", default="json", max_length=4).lower() or "json"
        if output not in {"json", "html", "csv"}:
            raise InvalidInputError({"format": "Choose json, html or csv."})
    except InvalidInputError as exc:
        return exc.response()
    if output == "html":
        return render_template("compliant/audit_pack.html", report=report, local_day=_local_day)
    if output == "csv":
        stream = StringIO()
        writer = csv.writer(stream)
        writer.writerow(
            [
                "framework",
                "control",
                "record type",
                "status",
                "title",
                "period start",
                "period end",
                "due date",
                "evidence reference",
                "closed on",
                "closed by",
                "what was done",
            ]
        )
        for record in report.payload.get("records", []):
            closed = record.get("closed") or {}
            writer.writerow(
                [
                    report.framework_slug,
                    record.get("control_id"),
                    record.get("record_type"),
                    record.get("status"),
                    _csv_safe(record.get("title")),
                    record.get("period_start"),
                    record.get("period_end"),
                    record.get("due_date"),
                    _csv_safe(record.get("evidence_reference")),
                    _local_day(closed.get("at")),
                    _csv_safe(closed.get("by")),
                    _csv_safe(closed.get("note")),
                ]
            )
        return Response(
            stream.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{report.framework_slug}-audit-pack.csv"'},
        )
    return jsonify({"id": str(report.id), "checksum_sha256": report.checksum_sha256, "payload": report.payload}), 200


# ------------------------------------------------------------------
# Excise (plan 2.1): per-period lines from removals, lodgement, rates, products
# ------------------------------------------------------------------


def _excise_cfg():
    from app.features.compliant.modules.nz_alcohol import excise

    return excise, excise.settings_for(_service().get_profile(_org_id()))


def _parse_iso(value, field):
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a date like 2026-10-01") from None


@api_bp.route("/api/compliant/nz-alcohol/excise", methods=["GET"])
@requires_auth
def get_excise_period():
    """One period's entry; with several sites, one CCA licence's (``cca``, else the first)."""
    excise, cfg = _excise_cfg()
    try:
        raw_day = query_text("period", max_length=10)
        day = _parse_iso(raw_day, "period") if raw_day else None
        licence_id = _cca_param(query_text("cca", max_length=36))
        if day is None:
            # The last day of the latest finished period: its first may be in an entry lodged before a change of frequency.
            day = excise.period_for(date.today(), cfg["frequency"])[0] - timedelta(days=1)
        current = excise.draft(db_session, _org_id(), day, cfg["frequency"], licence_id=licence_id)
    except InvalidInputError as exc:
        return exc.response()
    except OverflowError:
        return InvalidInputError({"period": "Choose a date within a valid excise period."}).response()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"settings": cfg, "draft": _as_shown(current)}), 200


def _as_shown(draft: dict) -> dict:
    """An entry as the page shows it. What is added here is never part of the entry, so it is never lodged."""
    return _with_setup_changes(_with_product_images(draft))


def _with_setup_changes(draft: dict) -> dict:
    """Beside each line of an entry being prepared, what somebody changed in that product's setup since the line's
    period began. A lodged entry is left as it is: its figures are its own."""
    if draft["status"] == "lodged" or not draft.get("entry"):
        return draft
    lines, left_out = draft["entry"]["lines"], draft.get("not_alcohol") or []

    def began(row) -> str:
        return (row.get("late") or {}).get("belongs_to") or draft["period_start"]

    first = min([draft["period_start"], *(began(line) for line in lines)])
    found = product_setup_history.changes(db_session, _org_id(), since=nz_midnight(date.fromisoformat(first)))

    def noted(row):
        start = nz_midnight(date.fromisoformat(began(row)))
        rows = found.get(as_uuid(row.get("output_id")), [])
        return {**row, "setup_changes": [c for c in rows if datetime.fromisoformat(c["at"]) >= start]}

    return {
        **draft,
        "entry": {**draft["entry"], "lines": [noted(line) for line in lines]},
        "not_alcohol": [noted(row) for row in left_out],
    }


def _with_product_images(draft: dict) -> dict:
    """Add Core's photo URL to a period read, resolved from each removal's lot id (IMG-COMPLIANT).

    A line shows a photo only when every lot in it resolves to the same one; each removal, return
    and transfer shows its own lot's. Rows without a lot id (periods lodged before lot ids were kept)
    get the placeholder. Everything is copied: a lodged period's rows are the stored snapshot's own
    dicts, and the snapshot must never hold a URL.
    """
    lines, returns, transfers = draft.get("lines") or [], draft.get("returns") or [], draft.get("cca_transfers") or []
    item_ids = [r.get("item_id") for line in lines for r in line.get("removals") or []]
    item_ids += [r.get("item_id") for r in (*returns, *transfers)]
    images = product_images.lot_images(db_session, _org_id(), item_ids)

    def lot_url(row):
        image = images.get(str(row.get("item_id")))
        return image[1] if image else None

    shown_lines = []
    for line in lines:
        removals = [{**r, "product_image_url": lot_url(r)} for r in line.get("removals") or []]
        url = product_images.shared_image([r.get("item_id") for r in removals], images)
        shown_lines.append({**line, "removals": removals, "product_image_url": url})
    return {
        **draft,
        "lines": shown_lines,
        "returns": [{**r, "product_image_url": lot_url(r)} for r in returns],
        "cca_transfers": [{**r, "product_image_url": lot_url(r)} for r in transfers],
    }


def _cca_param(value):
    if not value:
        return None
    try:
        return UUID(str(value))
    except ValueError:
        raise ValueError("cca must be a CCA licence id") from None


@api_bp.route("/api/compliant/nz-alcohol/excise/periods", methods=["GET"])
@requires_auth
def list_excise_periods():
    """Recent entries and older tracked gaps, with links to other licences that have entries waiting."""
    excise, cfg = _excise_cfg()
    try:
        licence_id = _cca_param(query_text("cca", max_length=36))
    except InvalidInputError as exc:
        return exc.response()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    periods, choices, licence_id = excise.period_picker(db_session, _org_id(), cfg, licence_id, date.today())
    rows = []
    for s0, e0, rec in periods:
        rows.append(
            {
                "period_start": s0.isoformat(),
                "period_end": (e0 - timedelta(days=1)).isoformat(),
                "label": excise.period_label(s0, e0),
                "due": excise.entry_due(e0).isoformat(),
                "open": date.today() < e0,
                "status": "lodged" if rec else "not lodged",
                "lodged_on": rec.lodged_on.isoformat() if rec else None,
                "nil_return": bool(rec.nil_return) if rec else None,
                "total_lal": (rec.snapshot or {}).get("total_lal") if rec else None,
                "total": ((rec.snapshot or {}).get("entry") or {}).get("total") if rec else None,
            }
        )
    return jsonify(
        {
            "settings": cfg,
            "periods": rows,
            "total_count": len(rows),
            "ccas": choices,
            "cca": str(licence_id) if licence_id else None,
        }
    ), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/position", methods=["GET"])
@requires_auth
def get_excise_position():
    """Where the org stands with Customs: the year's duty, this period, stocktake, remissions, setup."""
    from app.features.compliant.modules.nz_alcohol import excise

    profile = _service().get_profile(_org_id())
    return jsonify(excise.position(db_session, _org_id(), profile)), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/settings", methods=["PUT"])
@requires_auth
def update_excise_settings():
    excise, _cfg = _excise_cfg()
    try:
        data = read_json(ExciseSettingsInput)
    except InvalidInputError as exc:
        return exc.response()
    frequency = data.frequency
    tracking = data.tracking_from.isoformat() if data.tracking_from else None
    profile = _service().get_profile(_org_id())
    if profile is None:
        return jsonify({"error": "Configure Compliant before setting up excise"}), 409
    settings = {**(profile.settings or {}), "excise_frequency": frequency, "excise_tracking_from": tracking}
    _service().upsert_profile(_org_id(), {"settings": settings})
    log_action(
        "update", "compliance_profile", profile.id, {"excise_frequency": frequency, "excise_tracking_from": tracking}
    )
    return jsonify({"settings": excise.settings_for(_service().get_profile(_org_id()))}), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/lodge", methods=["POST"])
@requires_auth
def lodge_excise_period():
    excise, cfg = _excise_cfg()
    try:
        data = read_json(ExciseLodgementInput)
        start = data.period_start
        lodged_on = data.lodged_on or date.today()
        licence_id = data.cca
        if data.period_end is None:  # a page opened before it sent the last day it shows
            raise ValueError(excise.ENTRY_CHANGED)
        record = excise.lodge(
            db_session,
            _org_id(),
            start,
            cfg["frequency"],
            lodged_on,
            data.entry_reference,
            g.current_user.id,
            licence_id=licence_id,
            period_end=data.period_end,
        )
        db_session.commit()
    except InvalidInputError as exc:
        return exc.response()
    except ValueError as e:
        db_session.rollback()
        return jsonify({"error": str(e)}), 400
    except IntegrityError:
        db_session.rollback()
        return jsonify({"error": "That period is already recorded as lodged."}), 409
    log_action(
        "lodge_excise",
        "organisation",
        _org_id(),
        {
            "period_start": record.period_start.isoformat(),
            "cca": str(record.licence_id) if record.licence_id else None,
            "nil_return": record.nil_return,
            "total_lal": (record.snapshot or {}).get("total_lal"),
        },
    )
    lodged = excise.draft(db_session, _org_id(), start, cfg["frequency"], licence_id=licence_id)
    return jsonify({"draft": _as_shown(lodged)}), 201


@api_bp.route("/api/compliant/nz-alcohol/excise/left-out", methods=["POST"])
@requires_auth
def leave_out_late_sale():
    """Leave one late sale out of an entry not yet lodged, because its duty was paid another way (say why).

    Its units count as declared from then on. Undo it with the matching DELETE. It also answers a sale in the entry's
    `to_check`: an earlier entry has it already, or with `owed` it doesn't and its duty is charged. Without
    `period_start` it is about a sale in the position's `on_no_entry`, and `draft` is null."""
    from app.features.compliant.modules.nz_alcohol import late_removals

    excise, cfg = _excise_cfg()
    try:
        data = read_json(ExciseLeaveOutInput)
        row = late_removals.leave_out(
            db_session,
            _org_id(),
            data.period_start,
            cfg["frequency"],
            record=data.record,
            belongs_to=data.belongs_to,
            quantity=data.quantity,
            reason=data.reason,
            user_id=g.current_user.id,
            licence_id=data.cca,
            owed=data.owed,
        )
        details = {**_left_out_details(row), "reason": row.reason, "owed": data.owed}
        row_id = row.id
        db_session.commit()
    except InvalidInputError as exc:
        return exc.response()
    except late_removals.NotOnEntryError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc)}), 409
    except ValueError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc)}), 400
    log_action("create", "excise_left_out_removal", row_id, details)
    if data.period_start is None:
        return jsonify({"draft": None}), 201
    current = excise.draft(db_session, _org_id(), data.period_start, cfg["frequency"], licence_id=data.cca)
    return jsonify({"draft": _as_shown(current)}), 201


@api_bp.route("/api/compliant/nz-alcohol/excise/left-out/<left_out_id>", methods=["DELETE"])
@requires_auth
def put_back_late_sale(left_out_id: str):
    """Put a late sale that was left out back, so the next entry lodged owes its duty. Both decisions stay on record."""
    from app.features.compliant.modules.nz_alcohol import late_removals

    try:
        row_id = UUID(left_out_id)
    except ValueError:
        return jsonify({"error": "That sale wasn't found."}), 404
    row = late_removals.put_back(db_session, _org_id(), row_id, g.current_user.id)
    if row is None:
        db_session.rollback()
        return jsonify({"error": "That sale wasn't found."}), 404
    details = _left_out_details(row)
    db_session.commit()
    log_action("delete", "excise_left_out_removal", row_id, details)
    return jsonify({"put_back": True}), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/credits", methods=["POST"])
@requires_auth
def answer_excise_credit():
    """Say whether a possible duty credit was claimed back from Customs. Unclaimed, its bottles owe no duty again.

    It can be changed at any time, and every answer stays on record. Lodged entries don't change: a sale they left
    out as duty paid is owed on the next entry if its credit turns out to have been claimed."""
    from app.features.compliant.modules.nz_alcohol import duty_paid

    try:
        data = read_json(ExciseCreditAnswerInput)
        row = duty_paid.answer(db_session, _org_id(), data.record, data.claimed, g.current_user.id)
        row_id = row.id
        db_session.commit()
    except InvalidInputError as exc:
        return exc.response()
    except duty_paid.CreditNotFoundError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc)}), 409
    log_action("create", "excise_credit_answer", row_id, {"record": data.record, "claimed": data.claimed})
    return jsonify({"record": data.record, "claimed": data.claimed}), 201


def _left_out_details(row) -> dict:
    return {
        "belongs_to": row.belongs_to.isoformat(),
        "cca": str(row.licence_id) if row.licence_id else None,
        **{key: row.removal.get(key) for key in ("record", "reference", "quantity", "duty")},
    }


@api_bp.route("/api/compliant/nz-alcohol/excise/rates", methods=["GET"])
@requires_auth
def list_excise_rates():
    from app.features.compliant.models.excise import ExciseRate

    rows = (
        db_session.query(ExciseRate)
        .filter(ExciseRate.org_id == _org_id())
        .order_by(ExciseRate.tariff_item.asc(), ExciseRate.effective_from.desc())
        .all()
    )
    kept = product_setup_history.changes(db_session, _org_id()) if rows else {}
    return jsonify(
        {
            "rates": [
                {
                    "id": str(r.id),
                    "tariff_item": r.tariff_item,
                    "description": r.description,
                    "rate_per_lal": f"{Decimal(str(r.rate_per_lal)).normalize():f}",
                    "basis": excise_tariff.basis_for_item(r.tariff_item),
                    "effective_from": r.effective_from.isoformat(),
                    "added_at": r.created_at.isoformat(),
                    # Null for one added before this was recorded (WB EXCISE-RATE-NO-WHO).
                    "added_by": next((change["by"] for change in kept.get(r.id, [])), None),
                }
                for r in rows
            ]
        }
    ), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/rates", methods=["POST"])
@requires_auth
def add_excise_rate():
    from app.features.compliant.models.excise import ExciseRate

    try:
        data = read_json(ExciseRateInput)
    except InvalidInputError as exc:
        return exc.response()
    rate = ExciseRate(
        org_id=_org_id(),
        tariff_item=excise_tariff.item_code(data.tariff_item),
        rate_per_lal=data.rate_per_lal,
        effective_from=data.effective_from,
        description=data.description or None,
    )
    db_session.add(rate)
    try:
        db_session.flush()
        added = {"rate": {"before": "", "after": str(data.rate_per_lal)}}
        product_setup_history.record(db_session, rate.org_id, rate.id, added)
        db_session.commit()
    except IntegrityError:
        db_session.rollback()
        return jsonify({"error": "A rate for that tariff item already starts on that date"}), 409
    return list_excise_rates()


@api_bp.route("/api/compliant/nz-alcohol/excise/categories", methods=["GET"])
@requires_auth
def list_excise_categories():
    """The built-in Customs guide: product types, their excise items and today's rates."""
    return jsonify(
        {
            "categories": excise_tariff.catalogue(date.today()),
            "source": excise_tariff.SOURCE,
            "guide": excise_tariff.guide_status(date.today()),
        }
    ), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/products", methods=["GET"])
@requires_auth
def list_excise_products(saved_profile_id=None):
    """Customs products: one row per final or historical stock output, with its excise setup.

    A product is its workflow output, by id (wb NAMEID-EXCISE): two workflows that each make a
    "Gin" are two rows, labelled "Workflow – Gin". A profile nobody has linked to an output is
    listed with ``needs_output`` and the outputs it can be; it describes no stock until then.
    """
    org_id = g.current_org_id
    profiles = _service().product_profiles(org_id)
    outputs = product_images.customs_outputs(db_session, org_id)
    image_urls = product_images.workflow_image_urls(db_session, org_id, (o["process_id"] for o in outputs))
    marks = not_alcohol.marks(db_session, org_id)
    history = product_setup_history.changes(db_session, org_id)
    rows = []
    for p, output, choices in product_images.customs_product_rows(outputs, profiles):
        linked = output["process_id"] if output else None
        output_id = output["output_id"] if output else p.output_id
        rows.append(
            {
                # What people read: the output's label, else the profile's own. Never an id.
                "name": output["label"] if output else p.inventory_name,
                "inventory_name": p.inventory_name if p else None,
                "profile_id": str(p.id) if p else None,
                "unit": output["unit"] if output else None,
                "workflow": output["workflow"] if output else None,
                "process_id": str(linked) if linked else None,
                "output_id": str(output_id) if output_id else None,
                "needs_output": p is not None and p.output_id is None,
                "workflows": [
                    {
                        "process_id": str(o["process_id"]) if o["process_id"] else None,
                        "output_id": str(o["output_id"]),
                        "label": o["label"],
                    }
                    for o in choices
                ],
                "product_image_url": image_urls.get(linked),
                "configured": p is not None,
                # Who marked it "Not alcohol" and when, or null (WB EXCISE-NOT-ALCOHOL).
                "not_alcohol": marks.get(output_id),
                # Who changed the setup, when, and from what to what, newest first (WB EXCISE-SETUP-NO-HISTORY).
                "history": sorted(
                    history.get(output_id, []) + (history.get(p.id, []) if p else []),
                    key=lambda change: change["at"],
                    reverse=True,
                ),
                "pack_volume_ml": f"{Decimal(str(p.pack_volume_ml)).normalize():f}"
                if p is not None and p.pack_volume_ml
                else None,
                "tariff_item": p.customs_product_code if p is not None else None,
                "excise_category": p.excise_category if p is not None else None,
                "abv_fallback": f"{Decimal(str(p.abv_percent)).normalize():f}"
                if p is not None and p.abv_percent is not None
                else None,
            }
        )
    body = {"products": rows}
    if saved_profile_id is not None:
        body["saved_profile_id"] = str(saved_profile_id)
    return jsonify(body), 200


@api_bp.route("/api/compliant/nz-alcohol/excise/products/not-alcohol", methods=["PUT"])
@requires_auth
def set_excise_product_not_alcohol():
    """Mark one product as not alcohol, or undo it, by its workflow output's id (WB EXCISE-NOT-ALCOHOL).

    Its removals then owe nothing and don't stop an entry, and each entry still lists them. Refused while its
    setup or a batch says it has alcohol in it; asks for ``confirmed`` when a lodged entry declared it."""
    try:
        data = read_json(NotAlcoholInput)
    except InvalidInputError as exc:
        return exc.response()
    org_id = g.current_org_id
    if not data.not_alcohol:
        changed = not_alcohol.unmark(db_session, org_id, data.output_id)
    else:
        if data.output_id not in {o["output_id"] for o in product_images.customs_outputs(db_session, org_id)}:
            return InvalidInputError({"output_id": "Choose one of your products."}).response()
        changed = not is_marked_not_alcohol(db_session, org_id, data.output_id)
        try:
            not_alcohol.mark(db_session, org_id, data.output_id, g.current_user.id, confirmed=data.confirmed)
        except not_alcohol.DeclaredBeforeError as exc:
            db_session.rollback()
            return jsonify({"error": str(exc), "needs_confirmation": True}), 409
        except not_alcohol.MarkRefusedError as exc:
            db_session.rollback()
            return jsonify({"error": str(exc), "needs_confirmation": False}), 409
    db_session.commit()
    if changed:
        log_action(
            "create" if data.not_alcohol else "delete",
            "compliance_not_alcohol_product",
            data.output_id,
            {"not_alcohol": data.not_alcohol, "confirmed_after_lodging": data.confirmed},
        )
    return jsonify({"not_alcohol": data.not_alcohol}), 200


def _profile_label(org_id, output: dict, exclude=None) -> str:
    """A profile's display label for ``output``, unique in the org (the table keeps labels unique)."""
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    query = db_session.query(AlcoholProductProfile.inventory_name).filter(AlcoholProductProfile.org_id == org_id)
    if exclude is not None:
        query = query.filter(AlcoholProductProfile.id != exclude)
    taken = {name.casefold() for (name,) in query.all()}
    label = output["name"][:255]
    if label.casefold() in taken:
        label = output["label"]
        if label.casefold() == output["name"].casefold() and output["workflow"]:
            label = f"{output['workflow']} – {label}"
        label = label[:255]
    base, number = label, 2
    while label.casefold() in taken:
        suffix = f" · {number}"
        label = base[: 255 - len(suffix)] + suffix
        number += 1
    return label


@api_bp.route("/api/compliant/nz-alcohol/excise/products", methods=["PUT"])
@requires_auth
def save_excise_product():
    """Save one product's Customs setup. The product is a workflow output, by id (wb NAMEID-EXCISE):
    ``profile_id`` edits a saved one, ``output_id`` (or a single-output workflow's ``process_id``)
    says which output it is. ``name`` is never used to find or create a profile. Only the setup fields sent
    are changed; ``seen`` is what they showed, so an old page can't undo a colleague's change."""
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    try:
        data = read_json(ExciseProductInput)
    except InvalidInputError as exc:
        return exc.response()
    category = data.excise_category or None
    if category is not None and excise_tariff.category(category) is None:
        return jsonify({"error": "Unknown product type"}), 400
    org_id = g.current_org_id
    query = db_session.query(AlcoholProductProfile).filter(AlcoholProductProfile.org_id == org_id)
    profile = None
    if data.profile_id:
        profile = (
            query.filter(AlcoholProductProfile.id == data.profile_id)
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        if profile is None:
            return InvalidInputError({"profile_id": "Choose one of your Customs product profiles."}).response()

    selection = None
    if data.output_id is not None or data.process_id is not None:
        candidates = [
            o
            for o in product_images.customs_outputs(db_session, org_id)
            if o["output_id"] is not None
            and (data.output_id is None or o["output_id"] == data.output_id)
            and (data.process_id is None or o["process_id"] == data.process_id)
        ]
        if len(candidates) == 1:
            selection = candidates[0]
        elif not candidates and profile is not None and data.output_id == profile.output_id and data.process_id is None:
            # Setup can still be edited after its workflow and all of its lots are gone.
            pass
        else:
            return InvalidInputError({"output_id": "Choose a workflow output that makes this product."}).response()
    if profile is None:
        if selection is None:
            return InvalidInputError({"output_id": "Choose the workflow output this product is."}).response()
        profile = (
            query.filter(AlcoholProductProfile.output_id == selection["output_id"])
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
    elif selection is not None and profile.output_id not in (None, selection["output_id"]):
        # A linked profile is its output: re-pointing it would move its setup onto other stock.
        return InvalidInputError({"output_id": "This product is already linked to its workflow output."}).response()
    if selection is not None and (profile is None or profile.output_id is None):
        taken = query.filter(AlcoholProductProfile.output_id == selection["output_id"]).one_or_none()
        if taken is not None and taken is not profile:
            return InvalidInputError({"output_id": "That workflow output already has its Customs setup."}).response()

    if is_marked_not_alcohol(db_session, org_id, selection["output_id"] if selection else profile.output_id):
        return jsonify({"error": "This product is marked as not alcohol. Undo that first."}), 409

    changes = data.model_dump(include=set(product_setup_edits.FIELDS) & data.model_fields_set)
    try:
        product_setup_edits.check(profile, changes, data.seen)
    except ChangedElsewhereError as exc:
        db_session.rollback()
        return exc.response()

    created = profile is None
    before = product_setup_history.values(profile)
    if created:
        profile = AlcoholProductProfile(
            org_id=org_id,
            inventory_name=_profile_label(org_id, selection),
            product_type=data.product_type or "spirits",
        )
        db_session.add(profile)
    previous_link = (profile.process_id, profile.output_id)
    for field, value in changes.items():
        setattr(profile, product_setup_edits.FIELDS[field][0], value or None if isinstance(value, str) else value)
    if selection:
        if selection["process_id"] is not None or profile.output_id is None:
            profile.process_id = selection["process_id"]
        profile.output_id = selection["output_id"]
    profile.is_active = True
    try:
        product_setup_history.record_change(db_session, profile, before)
        db_session.commit()
    except IntegrityError as exc:
        db_session.rollback()
        if "uq_compliance_alcohol_product_org_name" in str(exc):
            return jsonify({"error": "The product label was just taken. Reload and try again."}), 409
        return jsonify({"error": "That workflow output already has its Customs setup. Reload and try again."}), 409
    if previous_link != (profile.process_id, profile.output_id):
        log_action(
            "create" if created else "update",
            "compliance_alcohol_product_profile",
            profile.id,
            {
                "previous_process_id": str(previous_link[0]) if previous_link[0] else None,
                "previous_output_id": str(previous_link[1]) if previous_link[1] else None,
                "process_id": str(profile.process_id) if profile.process_id else None,
                "output_id": str(profile.output_id) if profile.output_id else None,
            },
        )
    return list_excise_products(saved_profile_id=profile.id)
