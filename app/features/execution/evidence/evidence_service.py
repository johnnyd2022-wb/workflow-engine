"""Business logic for evidence upload and retrieval."""

import os
from pathlib import Path
from uuid import UUID

from app.core.db import db_session
from app.core.db.models.execution_evidence import EVIDENCE_STATUS_ACTIVE, EVIDENCE_STATUS_PENDING
from app.core.db.repositories.evidence_repo import EvidenceRepository
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.features.execution.evidence.evidence_storage import (
    compute_checksum,
    delete_file,
    finalize_from_temp,
    prepare_final_path,
    read_file_path,
    verify_checksum_at_path,
)
from app.observability import get_logger, start_span

logger = get_logger(__name__)


def upload_evidence_from_temp(
    org_id: UUID,
    execution_id: UUID,
    temp_path: Path,
    file_name: str,
    content_type: str,
    file_size: int,
    step_id: UUID | None = None,
    uploaded_by: str | None = None,
) -> tuple[dict | None, str, int]:
    """
    Two-phase upload: validate execution, compute checksum from temp file, insert DB, commit, then
    atomically move temp to final path. No file at final path until after commit (no orphan files).
    Returns (response_dict, error_message, status_code).
    """
    with start_span(
        "evidence.upload",
        attributes={
            "org_id": str(org_id),
            "execution_id": str(execution_id),
            "step_id": str(step_id) if step_id else None,
            "file_size": int(file_size or 0),
        },
    ) as span:
        repo = ExecutionRepository(db_session)
        execution = repo.get_execution_with_steps(execution_id, org_id)
        if not execution:
            logger.warning(
                "Evidence upload_evidence_from_temp: execution not found execution_id=%s org_id=%s",
                execution_id,
                org_id,
            )
            if span is not None:
                span.set_attribute("result", "not_found")
            return None, "Execution not found or access denied", 404

        # step_id is a FK to the global steps table with no org scoping of its own
        # (ExecutionEvidence.step_id); validate it belongs to this org-scoped execution's
        # process before persisting it, matching the pattern InventoryRepository's
        # _assert_source_refs_belong_to_org applies to inventory provenance FKs.
        if step_id is not None:
            valid_step_ids = {es.step_id for es in execution.execution_steps if es.step_id}
            if step_id not in valid_step_ids:
                # Same access_denied event name as permissions.py / inventory_repo.py: a
                # step_id outside this execution's own process is exactly the kind of
                # cross-tenant FK probe _assert_source_refs_belong_to_org exists to catch
                # for inventory provenance references, so it gets the same trace.
                logger.warning(
                    "access_denied",
                    reason="step_id_not_in_execution_process",
                    feature="execution",
                    org_id=str(org_id),
                    execution_id=str(execution_id),
                    step_id=str(step_id),
                )
                if span is not None:
                    span.set_attribute("result", "invalid_step_id")
                return None, "step_id does not belong to this execution", 400

        try:
            checksum = compute_checksum(temp_path)
        except Exception as e:
            logger.exception("Evidence compute_checksum failed: %s", e)
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            if span is not None:
                span.set_attribute("result", "checksum_failed")
            return None, "Failed to process file", 500

        rel_path, filename = prepare_final_path(str(org_id), str(execution_id), content_type)
        evidence_repo = EvidenceRepository(db_session)
        # Transaction 1: metadata commit first, then storage (session already has active transaction)
        record = evidence_repo.create(
            org_id=org_id,
            execution_id=execution_id,
            step_id=step_id,
            file_name=file_name,
            storage_path=rel_path,
            mime_type=content_type,
            file_size=file_size,
            checksum_sha256=checksum,
            uploaded_by=uploaded_by,
            evidence_status=EVIDENCE_STATUS_PENDING,
        )
        try:
            db_session.commit()
        except Exception as e:
            logger.exception("Evidence upload_evidence_from_temp: create/commit failed: %s", e)
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            if span is not None:
                span.set_attribute("result", "db_commit_failed")
            return None, "Failed to save evidence record", 500

        full_path = None
        try:
            full_path = finalize_from_temp(temp_path, str(org_id), str(execution_id), filename)
        except Exception as e:
            logger.exception("Evidence finalize_from_temp failed (record already committed): %s", e)
            try:
                evidence_repo.delete_by_id(record.id, org_id)
                db_session.commit()
            except Exception:
                logger.exception("Cleanup record deletion failed")
                db_session.rollback()
            try:
                if temp_path.exists():
                    os.unlink(temp_path)
            except OSError:
                pass
            if span is not None:
                span.set_attribute("result", "finalize_failed")
            return None, "Failed to finalize file", 500

        if not verify_checksum_at_path(full_path, checksum):
            logger.error("Evidence verify_checksum_at_path failed after move: %s", full_path)
            try:
                evidence_repo.delete_by_id(record.id, org_id)
                db_session.commit()
            except Exception:
                logger.exception("Cleanup record deletion failed")
                db_session.rollback()
            try:
                if full_path.exists():
                    os.unlink(full_path)
            except OSError:
                pass
            if span is not None:
                span.set_attribute("result", "verify_failed")
            return None, "File verification failed after save", 500

        # Transaction 2: mark ACTIVE only after storage is finalized and verified
        try:
            evidence_repo.update_status(record.id, org_id, EVIDENCE_STATUS_ACTIVE)
            db_session.commit()
        except Exception as e:
            logger.exception("Evidence update_status to ACTIVE failed: %s", e)
            try:
                evidence_repo.delete_by_id(record.id, org_id)
                db_session.commit()
            except Exception:
                logger.exception("Cleanup record deletion failed")
                db_session.rollback()
            try:
                if full_path.exists():
                    os.unlink(full_path)
            except OSError:
                pass
            if span is not None:
                span.set_attribute("result", "activate_failed")
            return None, "Failed to activate evidence record", 500

        # Canonical shape so frontend never infers mapping (step_definition_id, execution_step_id, execution_id)
        step_definition_id = str(record.step_id) if record.step_id else None
        execution_step_id = None
        if execution.execution_steps and step_definition_id:
            step_map = {str(es.step_id): str(es.id) for es in execution.execution_steps if es.step_id}
            execution_step_id = step_map.get(step_definition_id)

        logger.info("Evidence upload_evidence_from_temp: success evidence_id=%s storage_path=%s", record.id, rel_path)
        if span is not None:
            span.set_attribute("evidence_id", str(record.id))
            span.set_attribute("result", "ok")
        return (
            {
                "id": str(record.id),
                "file_name": record.file_name,
                "mime_type": record.mime_type,
                "file_size": record.file_size,
                "step_definition_id": step_definition_id,
                "execution_step_id": execution_step_id,
                "execution_id": str(execution_id),
                "created_at": record.created_at.isoformat() if record.created_at else None,
            },
            "",
            201,
        )


def list_evidence_for_execution(execution_id: UUID, org_id: UUID, execution=None) -> list[dict]:
    """
    Return list of evidence metadata for an execution (org-scoped).
    Each item includes step_definition_id (steps.id) and execution_step_id (execution_steps.id)
    so the frontend can filter without duplicating step-id resolution logic.
    Pass execution if already loaded to avoid a redundant DB query.
    """
    evidence_repo = EvidenceRepository(db_session)
    records = evidence_repo.list_by_execution(execution_id, org_id)
    if execution is None:
        exec_repo = ExecutionRepository(db_session)
        execution = exec_repo.get_execution_with_steps(execution_id, org_id)
    step_id_to_exec_step_id = {}
    if execution and execution.execution_steps:
        for es in execution.execution_steps:
            if es.step_id:
                step_id_to_exec_step_id[str(es.step_id)] = str(es.id)

    # Canonical shape: id, file_name, mime_type, file_size, step_definition_id, execution_step_id, execution_id
    # step_id kept as alias for step_definition_id for backward compatibility
    out = []
    exec_id_str = str(execution_id)
    for r in records:
        step_definition_id = str(r.step_id) if r.step_id else None
        execution_step_id = step_id_to_exec_step_id.get(step_definition_id) if step_definition_id else None
        out.append(
            {
                "id": str(r.id),
                "file_name": r.file_name,
                "mime_type": r.mime_type,
                "file_size": r.file_size,
                "step_definition_id": step_definition_id,
                "execution_step_id": execution_step_id,
                "execution_id": exec_id_str,
                "step_id": step_definition_id,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return out


def list_evidence_for_executions_batch(
    execution_ids: list[UUID], org_id: UUID, executions_by_id: dict
) -> dict[str, list[dict]]:
    """
    Fetch evidence for multiple executions in one DB query.
    executions_by_id: {str(execution_id): Execution ORM object (with execution_steps loaded)}
    Returns: {str(execution_id): [evidence_dicts]}
    """
    evidence_repo = EvidenceRepository(db_session)
    records = evidence_repo.list_by_executions(execution_ids, org_id)

    step_mappings: dict[str, dict[str, str]] = {}
    for exec_id_str, execution in executions_by_id.items():
        mapping: dict[str, str] = {}
        if execution and execution.execution_steps:
            for es in execution.execution_steps:
                if es.step_id:
                    mapping[str(es.step_id)] = str(es.id)
        step_mappings[exec_id_str] = mapping

    result: dict[str, list[dict]] = {str(eid): [] for eid in execution_ids}
    for r in records:
        exec_id_str = str(r.execution_id)
        if exec_id_str not in result:
            continue
        step_definition_id = str(r.step_id) if r.step_id else None
        mapping = step_mappings.get(exec_id_str, {})
        execution_step_id = mapping.get(step_definition_id) if step_definition_id else None
        result[exec_id_str].append(
            {
                "id": str(r.id),
                "file_name": r.file_name,
                "mime_type": r.mime_type,
                "file_size": r.file_size,
                "step_definition_id": step_definition_id,
                "execution_step_id": execution_step_id,
                "execution_id": exec_id_str,
                "step_id": step_definition_id,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return result


def get_evidence_for_download(
    evidence_id: UUID, org_id: UUID
) -> tuple[bytes | None, str | None, str | None, str | None]:
    """
    Return (file_bytes, mime_type, file_name, error) for streaming.
    If error is set, file_bytes/mime_type/file_name may be None.
    """
    evidence_repo = EvidenceRepository(db_session)
    record = evidence_repo.get_by_id(evidence_id, org_id)
    if not record:
        return None, None, None, "Evidence not found or access denied"

    # storage_path is relative: org_id/execution_id/filename
    parts = record.storage_path.replace("\\", "/").split("/")
    if len(parts) < 3:
        return None, None, None, "Invalid storage path"
    filename = parts[-1]
    full_path = read_file_path(str(record.org_id), str(record.execution_id), filename)
    if not full_path or not full_path.exists():
        return None, None, None, "File not found on disk"
    try:
        file_bytes = full_path.read_bytes()
    except OSError as e:
        logger.exception("Evidence read failed: %s", e)
        return None, None, None, "Failed to read file"
    return file_bytes, record.mime_type, record.file_name, None


def delete_evidence(evidence_id: UUID, org_id: UUID) -> tuple[bool, str, int]:
    """
    Delete an evidence record, then its file. Caller must have org access.
    The file goes only once the record's deletion is saved: it can't be brought back, and the record can. If it can't
    be removed then, that is logged and it is left behind.
    Idempotent: if the record is already missing, returns success so retries get 200.
    Returns (success, error_message, status_code).
    """
    with start_span(
        "evidence.delete",
        attributes={
            "org_id": str(org_id),
            "evidence_id": str(evidence_id),
        },
    ) as span:
        evidence_repo = EvidenceRepository(db_session)
        record = evidence_repo.get_by_id(evidence_id, org_id, active_only=False)
        if not record:
            if span is not None:
                span.set_attribute("result", "already_deleted")
            return True, "", 200  # already gone: idempotent success
        parts = record.storage_path.replace("\\", "/").split("/")
        stored = (str(record.org_id), str(record.execution_id), parts[-1]) if len(parts) >= 3 else None
        try:
            evidence_repo.delete_by_id(evidence_id, org_id)
            db_session.commit()
        except Exception as e:
            logger.exception("Evidence delete_evidence failed: %s", e)
            db_session.rollback()
            if span is not None:
                span.set_attribute("result", "db_delete_failed")
            return False, "Failed to delete evidence record", 500
        if stored and not delete_file(*stored):
            logger.error("Evidence delete_evidence: file left behind for evidence_id=%s", evidence_id)
        logger.info("Evidence delete_evidence: removed evidence_id=%s", evidence_id)
        if span is not None:
            span.set_attribute("result", "ok")
        return True, "", 200
