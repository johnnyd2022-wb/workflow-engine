"""The evidence pack PDF: gathers the audit, its files and product photos. The download and the private links
an auditor opens (``app/features/audit_pack``) both come from here, so they are the same pack."""

from uuid import UUID

from app.core.db.models.execution_evidence import EVIDENCE_STATUS_ACTIVE, ExecutionEvidence
from app.features.compliant import product_images
from app.features.compliant import record_files as record_files_module
from app.features.compliant.np3_evidence_pdf import build_np3_evidence_register_pdf
from app.features.compliant.service import ComplianceService
from app.features.execution.evidence.evidence_service import get_evidence_for_download


def current_pack_pdf(session, org_id: UUID) -> bytes:
    """Today's pack. ``ValueError`` when the business has no national programme set."""
    audit = ComplianceService(session).np3_audit(org_id)
    audit["products"] = product_images.pack_products(session, org_id)
    return pack_pdf(session, org_id, audit)


def pack_pdf(session, org_id: UUID, audit: dict) -> bytes:
    uploaded_evidence = []
    evidence_rows = (
        session.query(ExecutionEvidence)
        .filter(
            ExecutionEvidence.org_id == org_id,
            ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE,
        )
        .order_by(ExecutionEvidence.created_at.asc(), ExecutionEvidence.id.asc())
        .all()
    )
    for evidence in evidence_rows:
        content, mime_type, file_name, error = get_evidence_for_download(evidence.id, org_id)
        uploaded_evidence.append(
            {
                "file_name": file_name or evidence.file_name,
                "mime_type": mime_type or evidence.mime_type,
                "checksum_sha256": evidence.checksum_sha256,
                "content": content,
                "error": error,
            }
        )
    record_files = {}
    for row in audit["rows"]:
        for item in (*row["history"], *row["log_entries"]):
            for attachment in item.get("files") or []:
                stored = record_files_module.get_file(session, org_id, UUID(str(item["id"])), UUID(attachment["id"]))
                record_files[attachment["id"]] = {
                    **attachment,
                    "content": record_files_module.read_content(stored) if stored else None,
                }
    return build_np3_evidence_register_pdf(
        audit,
        uploaded_evidence,
        record_files,
        product_images.pdf_images(session, org_id, audit["products"]),
    )
