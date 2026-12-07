"""Live NP3 evidence projected from Core's operational DAG.

This module deliberately produces *observations*, not persisted compliance records.  Core
continues to own executions, inventory, files and lineage; Compliant contributes the
domain interpretation and retains the Core IDs used for every audit-register row.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.execution import Execution
from app.core.db.models.execution_evidence import EVIDENCE_STATUS_ACTIVE, ExecutionEvidence
from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.process import Process
from app.core.db.models.step import Step
from app.features.execution.record_step import batch_label
from app.features.traceability.dagtraversal import DAGTracer


def _limited_ids(values: Iterable[UUID | str | None], limit: int = 25) -> list[str]:
    """Return stable, bounded source IDs for UI/CSV and avoid unbounded audit payloads."""
    return sorted({str(value) for value in values if value is not None})[:limit]


def source_labels(session: Session, org_id: UUID, source_refs: Iterable[str]) -> dict[str, str]:
    """Resolve the audit's bounded list of Core references for a human-readable export."""
    ids = {UUID(ref) for ref in source_refs}
    if not ids:
        return {}

    lots = session.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(ids)).all()
    files = (
        session.query(ExecutionEvidence.id, ExecutionEvidence.file_name)
        .filter(
            ExecutionEvidence.org_id == org_id,
            ExecutionEvidence.id.in_(ids),
            ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE,
        )
        .all()
    )
    steps = (
        session.query(ExecutionStep.id, ExecutionStep.execution_id, Step.name)
        .join(Step, Step.id == ExecutionStep.step_id)
        .filter(ExecutionStep.org_id == org_id, ExecutionStep.id.in_(ids), Step.org_id == org_id)
        .all()
    )
    batch_ids = ids | {execution_id for _, execution_id, _ in steps}
    batches = (
        session.query(Execution, Process.name)
        .join(Process, Process.id == Execution.process_id)
        .filter(Execution.org_id == org_id, Execution.id.in_(batch_ids), Process.org_id == org_id)
        .all()
    )
    batch_steps = defaultdict(list)
    if batches:
        recorded_steps = (
            session.query(ExecutionStep)
            .filter(ExecutionStep.org_id == org_id, ExecutionStep.execution_id.in_([batch.id for batch, _ in batches]))
            .order_by(ExecutionStep.step_number)
            .all()
        )
        for step in recorded_steps:
            batch_steps[step.execution_id].append(step)

    labels = {str(file_id): name for file_id, name in files}
    for lot in lots:
        batch_number = lot.supplier_batch_number or (lot.extra_data or {}).get("batch_number")
        labels[str(lot.id)] = f"{lot.name} · Batch {batch_number}" if batch_number is not None else lot.name
    batch_labels = {}
    for execution, process_name in batches:
        code = batch_label(batch_steps[execution.id])
        day = (execution.completed_at or execution.started_at).date()
        batch_labels[execution.id] = f"{process_name} · Batch {code}" if code else f"{process_name} · {day:%Y-%m-%d}"
        if execution.id in ids:
            labels[str(execution.id)] = batch_labels[execution.id]
    for step_id, execution_id, name in steps:
        if execution_id in batch_labels:
            labels[str(step_id)] = f"{batch_labels[execution_id]} · {name}"
    return labels


def _observation(
    control_id: str,
    title: str,
    source_kind: str,
    source_refs: list[str],
    observed_at: Any,
    detail: str,
) -> dict[str, Any]:
    destinations = {
        "core-dag": ("/core/sourcemap?show=check-needed", "Open source map trace"),
        "core-execution": ("/core/executions/live", "Open live executions"),
        "core-evidence-file": ("/core/executions/live", "Open execution evidence"),
        "core-inventory": ("/core/inventory/view", "Open inventory records"),
    }
    workspace_url, workspace_label = destinations[source_kind]
    return {
        "control_id": control_id,
        "title": title,
        "source_kind": source_kind,
        "source_refs": source_refs,
        "observed_at": observed_at,
        "detail": detail,
        # Stable human destinations make the live dashboard useful to an auditor without
        # requiring them to interpret internal UUIDs. IDs remain available as provenance.
        "workspace_url": workspace_url,
        "workspace_label": workspace_label,
    }


def derive_np3_core_evidence(session: Session, org_id: UUID) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Project the Core facts that can honestly support NP3 controls today.

    The traceability observation starts at manufactured final-product inventory and walks
    backwards through the actual execution DAG.  This is intentionally different from
    merely counting executions: it proves that Core has a connected product-to-input
    lineage slice and gives the register stable entity IDs for drill-down.
    """
    observations: list[dict[str, Any]] = []

    final_products = (
        session.query(InventoryItem)
        .join(ExecutionStep, ExecutionStep.id == InventoryItem.source_execution_step_id)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            InventoryItem.source_execution_step_id.isnot(None),
            ExecutionStep.org_id == org_id,
            ExecutionStep.status == ExecutionStepStatus.COMPLETED,
        )
        .order_by(InventoryItem.created_at.desc())
        .limit(100)
        .all()
    )
    dag_edges = 0
    if final_products:
        trace = DAGTracer(org_id=org_id, session=session).traverse(
            start_nodes=[item.id for item in final_products],
            direction="backward",
            include_quantity_filter=False,
        )
        dag_edges = trace.metadata.edges_count
        # A final product with a producing step is a useful source pointer; a connected
        # DAG edge is the stronger traceability fact.  Keep the distinction visible in
        # the description rather than inventing a pass from disconnected data.
        refs = _limited_ids(
            [item.id for item in final_products]
            + [item.source_execution_step_id for item in final_products]
            + [edge["execution_id"] for edge in trace.edges if edge.get("execution_id")]
        )
        if trace.edges:
            observations.append(
                _observation(
                    "trace-and-recall",
                    f"Production trace across {len(final_products)} final-product batch(es)",
                    "core-dag",
                    refs,
                    max((item.updated_at for item in final_products), default=None),
                    f"{len(trace.nodes)} inventory nodes and {len(trace.edges)} lineage edges are connected in Production.",
                )
            )

    completed_steps = (
        session.query(ExecutionStep)
        .filter(
            ExecutionStep.org_id == org_id,
            ExecutionStep.status == ExecutionStepStatus.COMPLETED,
        )
        .order_by(ExecutionStep.completed_at.desc())
        .limit(100)
        .all()
    )
    recorded_steps = [
        step for step in completed_steps if step.actual_inputs or step.actual_outputs or step.execution_data
    ]
    if recorded_steps:
        observations.append(
            _observation(
                "documentation-record-keeping",
                f"{len(recorded_steps)} completed Production step record(s) with operational data",
                "core-execution",
                _limited_ids(step.id for step in recorded_steps),
                max((step.completed_at for step in recorded_steps), default=None),
                "Completed step inputs, outputs or execution prompts are retained in Production.",
            )
        )

    active_files = (
        session.query(ExecutionEvidence)
        .filter(
            ExecutionEvidence.org_id == org_id,
            ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE,
        )
        .order_by(ExecutionEvidence.created_at.desc())
        .limit(100)
        .all()
    )
    if active_files:
        observations.append(
            _observation(
                "documentation-record-keeping",
                f"{len(active_files)} active Production evidence file(s)",
                "core-evidence-file",
                _limited_ids(file.id for file in active_files),
                max((file.created_at for file in active_files), default=None),
                "Files remain stored and integrity-checked by Production evidence storage.",
            )
        )

    raw_materials = (
        session.query(InventoryItem)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value,
        )
        .order_by(InventoryItem.updated_at.desc())
        .limit(250)
        .all()
    )
    supplied_materials = [item for item in raw_materials if (item.supplier or "").strip()]
    if supplied_materials:
        observations.append(
            _observation(
                "suppliers-and-purchasing",
                f"{len(supplied_materials)} raw-material record(s) identify a supplier",
                "core-inventory",
                _limited_ids(item.id for item in supplied_materials),
                max((item.updated_at for item in supplied_materials), default=None),
                "Production inventory records preserve the supplier attached to each material entry.",
            )
        )
    received_materials = [
        item
        for item in supplied_materials
        if (item.supplier_batch_number or "").strip() and item.purchase_date is not None
    ]
    if received_materials:
        observations.append(
            _observation(
                "receiving-food",
                f"{len(received_materials)} received raw-material record(s) include supplier, batch and date",
                "core-inventory",
                _limited_ids(item.id for item in received_materials),
                max((item.updated_at for item in received_materials), default=None),
                "Production inventory records preserve supplier, supplier batch and purchase date for these entries.",
            )
        )

    summary = {
        "dag_traced_final_products": len(final_products),
        "dag_lineage_edges": dag_edges,
        "completed_steps_with_operational_data": len(recorded_steps),
        "active_evidence_files": len(active_files),
        "supplier_identified_materials": len(supplied_materials),
        "received_materials_with_batch_and_date": len(received_materials),
        "derived_observations": len(observations),
    }
    return observations, summary
