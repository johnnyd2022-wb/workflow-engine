"""Recording production for someone whose role is limited to some sites (S2S-SITES-STAFF,
docs/staff-site-role-foundations.md).

They can start a batch at one of their sites and record the steps of any batch there. Where a batch is made is
decided when it starts and never changes, so the stored site answers for the batch, its steps and its evidence. A
batch at another site, or at none, is answered exactly as one that doesn't exist.

The ``locked_`` functions hold the organisation for the rest of the transaction, so a role change either waits for
the write or is seen by it. ``still_theirs`` is the same check for completing a step, which must lock the step before
the organisation.
"""

from __future__ import annotations

from uuid import UUID

from app.core.db.models.execution import Execution
from app.core.db.models.execution_evidence import ExecutionEvidence
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.site_operations import resolve_site
from app.core.security.staff_site_scope import StaffSiteScope, load_staff_site_scope
from app.features.inventory.site_recording import current_scope

# What the recording screen sends for one line. Anything else names a lot past the site check: an untracked lot to
# reconcile, or a lot id under another name.
_INPUT_FIELDS = frozenset({"name", "inventory_item_id", "quantity", "unit"})
_OUTPUT_FIELDS = frozenset(
    {
        "name",
        "quantity",
        "unit",
        "output_id",
        "library_remainder_ml",
        "batch_number",
        "custom_expiry_input",
        "ready_date_input",
    }
)


def own_batch(session, scope: StaffSiteScope, execution_id: UUID) -> Execution | None:
    """The batch when it is made at one of the person's sites, else None."""
    batch = (
        session.query(Execution).filter(Execution.org_id == scope.org_id, Execution.id == execution_id).one_or_none()
    )
    return batch if batch is not None and scope.permits(batch.site_id) else None


def owns_step(session, scope: StaffSiteScope, execution_id: UUID, execution_step_id: UUID) -> bool:
    """True when the step belongs to that batch and the batch is theirs."""
    return own_batch(session, scope, execution_id) is not None and (
        session.query(ExecutionStep.id)
        .filter(
            ExecutionStep.org_id == scope.org_id,
            ExecutionStep.execution_id == execution_id,
            ExecutionStep.id == execution_step_id,
        )
        .first()
        is not None
    )


def own_evidence(session, scope: StaffSiteScope, evidence_id: UUID) -> ExecutionEvidence | None:
    """The file when it belongs to one of their batches, else None."""
    record = (
        session.query(ExecutionEvidence)
        .filter(ExecutionEvidence.org_id == scope.org_id, ExecutionEvidence.id == evidence_id)
        .one_or_none()
    )
    return record if record is not None and own_batch(session, scope, record.execution_id) is not None else None


def locked_own_batch(session, scope: StaffSiteScope, execution_id: UUID) -> Execution | None:
    """``own_batch`` for a write: their sites as they are now, held steady. An archived site takes no more records."""
    batch = own_batch(session, current_scope(session, scope), execution_id)
    if batch is not None:
        resolve_site(session, scope.org_id, batch.site_id)
    return batch


def still_theirs(session, scope: StaffSiteScope, execution: Execution) -> bool:
    """After ``ExecutionRepository.complete_step``, which leaves the organisation locked: is the batch still theirs?"""
    if not load_staff_site_scope(session, scope.org_id, scope.user_id).permits(execution.site_id):
        return False
    resolve_site(session, scope.org_id, execution.site_id)  # refuses when sites are off
    return True


def check_recorded(actual_inputs: list, actual_outputs: list, execution_data: dict) -> None:
    """Refuse anything a recording can carry that the site check doesn't cover."""
    for entries, allowed in ((actual_inputs, _INPUT_FIELDS), (actual_outputs, _OUTPUT_FIELDS)):
        if any(not isinstance(entry, dict) or set(entry) - allowed for entry in entries):
            raise ValueError("Your role can only record what a step used and made at your site.")
    if "evidence_ids" in execution_data:  # files belong to the step they were uploaded to
        raise ValueError("Your role can only record what a step used and made at your site.")


def batch_for_recording(execution: Execution) -> dict:
    """What the recording screen needs of a batch: which step is next. Not what earlier steps used, made or said."""
    return {
        "id": str(execution.id),
        "process_id": str(execution.process_id),
        "product_image_url": None,
        "status": execution.status.value,
        "started_at": execution.started_at.isoformat() if execution.started_at else None,
        "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
        "execution_steps": [
            {
                "id": str(step.id),
                "step_id": str(step.step_id),
                "step_number": step.step_number,
                "status": step.status.value,
                "started_at": step.started_at.isoformat() if step.started_at else None,
                "completed_at": step.completed_at.isoformat() if step.completed_at else None,
                "step_name": step.step.name if step.step else None,
            }
            for step in execution.execution_steps
        ],
    }
