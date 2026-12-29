"""Compliance evaluation and audit-pack assembly.

The service reads core data; it never changes inventory, executions, or CRM records.
Manual compliance records are append-only operational evidence.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db.models.execution import Execution
from app.core.db.models.execution_evidence import EVIDENCE_STATUS_ACTIVE, ExecutionEvidence
from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement, InventoryMovementType
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process
from app.core.db.models.step import Step
from app.core.db.models.user import User
from app.features.compliant import product_setup_history
from app.features.compliant.models import AlcoholProductProfile, ComplianceProfile, ComplianceRecord, ComplianceReport
from app.features.compliant.modules.nz_alcohol.catalogue import (
    NZ_ALCOHOL_FRAMEWORKS,
    capture_requirements,
    control_reference,
    framework_applies,
    framework_by_slug,
    framework_for_profile,
)
from app.features.compliant.modules.nz_alcohol.councils import TRADE_WASTE_CATALOGUES, council_catalogue
from app.features.compliant.modules.nz_alcohol.live_evidence import derive_np3_core_evidence
from app.features.compliant.modules.nz_alcohol.national_programmes import GUIDANCE
from app.features.compliant.modules.nz_alcohol.np3_audit import (
    PREPARATION_ITEMS,
    audit_categories,
    build_guided_steps,
    build_np3_audit_rows,
    prioritise_work_queue,
)
from app.features.compliant.product_profiles import ProductProfiles
from app.features.compliant.record_files import files_by_record
from app.features.compliant.record_state import RESOLVES, Settled, closing, is_closing, over_limit, settle
from app.features.crm.models.product_mapping import ProductMapping


def _iso(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, list):
        return [_iso(item) for item in value]
    if isinstance(value, dict):
        return {key: _iso(item) for key, item in value.items()}
    return value


def np3_audit_coverage(health: dict[str, Any]) -> dict[str, Any]:
    """Translate the NP3 register health into the Overview coverage contract.

    The generic framework catalogue is useful for configuration, but it cannot see
    tailored logs or evidence derived from Core. Overview must therefore use the
    same NP3 register result an operator sees after opening the NP3 workspace.
    """
    current_controls = int(health.get("ok") or 0)
    needs_attention = int(health.get("needs_attention") or 0)
    total_controls = current_controls + needs_attention
    return {
        "current_controls": current_controls,
        "total_controls": total_controls,
        "percent": round((current_controls / total_controls) * 100) if total_controls else 0,
        "label": "NP3 audit evidence status",
    }


def module_summary_health(coverage: dict[str, Any], *, overdue: int = 0) -> dict[str, int]:
    """Provide one comparable, operational health summary for every module card."""
    evidence_ready = int(coverage.get("current_controls") or 0)
    total_controls = int(coverage.get("total_controls") or 0)
    return {
        "score": int(coverage.get("percent") or 0),
        "current_controls": evidence_ready,
        "total_controls": total_controls,
        "evidence_ready": evidence_ready,
        "needs_attention": max(0, total_controls - evidence_ready),
        "overdue": overdue,
    }


def serialise_record(record: ComplianceRecord) -> dict[str, Any]:
    return _iso(
        {
            "id": record.id,
            "framework_slug": record.framework_slug,
            "control_id": record.control_id,
            "record_type": record.record_type,
            "status": record.status,
            "title": record.title,
            "period_start": record.period_start,
            "period_end": record.period_end,
            "due_date": record.due_date,
            "measured_value": record.measured_value,
            "limit_value": record.limit_value,
            "owner_user_id": record.owner_user_id,
            "evidence_reference": record.evidence_reference,
            "source_refs": record.source_refs or [],
            "details": record.details or {},
            "created_at": record.created_at,
        }
    )


def declared_litres(settled: Settled, records: list[ComplianceRecord]) -> Any:
    """The litres last declared to Customs, from one check's records.

    A completed declaration always comes before one that was left open or failed and then closed: closing says what was
    done about that record, not that its figure was accepted. With only closed ones, the newest is still compared, so
    closing never hides a difference. Nor does a review date passing: what was declared is still the last figure given.
    """
    declarations = [r for r in records if (r.details or {}).get("declared_litres_of_alcohol") is not None]
    standing = [r for r in declarations if r.status == "complete" and str(r.id) not in settled.closed]
    closed = [r for r in declarations if str(r.id) in settled.closed]
    newest = max(standing or closed, key=lambda r: r.created_at, default=None)
    return newest.details["declared_litres_of_alcohol"] if newest else None


def calculate_customs_reconciliation(
    profiles: dict[Any, Any],
    movements: list[tuple],
    profiled_product_count: int | None = None,
) -> dict[str, Any]:
    """Pure LAL calculation used by the live service and contract tests.

    ``movements`` are ``(movement, key)`` or ``(movement, key, label)``: ``key`` finds the
    movement's profile in ``profiles`` and ``label`` is what a person reads (default: the key).
    The live service keys on the lot's workflow output id (wb NAMEID-EXCISE), never its name.
    """
    production_lal = Decimal("0")
    wastage_lal = Decimal("0")
    unprofiled = 0
    unsupported_unit = 0
    unprofiled_items: set[str] = set()
    unsupported_items: set[str] = set()
    for movement, key, *rest in movements:
        item_name = rest[0] if rest else key
        if movement.movement_type not in {
            InventoryMovementType.PRODUCTION.value,
            InventoryMovementType.WASTAGE.value,
        }:
            continue
        product = profiles.get(key) if key is not None else None
        if product is None or product.abv_percent is None:
            unprofiled += 1
            unprofiled_items.add(item_name)
            continue
        quantity = Decimal(str(movement.quantity))
        unit = (movement.unit or "").lower()
        if unit == "ml":
            litres = quantity / Decimal("1000")
        elif unit == "l":
            litres = quantity
        else:
            unsupported_unit += 1
            unsupported_items.add(f"{item_name} ({movement.unit})")
            continue
        litres_of_alcohol = abs(litres) * Decimal(str(product.abv_percent)) / Decimal("100")
        if movement.movement_type == InventoryMovementType.PRODUCTION.value:
            production_lal += litres_of_alcohol
        else:
            wastage_lal += litres_of_alcohol
    return {
        "production_litres_of_alcohol": str(production_lal.quantize(Decimal("0.0001"))),
        "wastage_litres_of_alcohol": str(wastage_lal.quantize(Decimal("0.0001"))),
        "profiled_product_count": len(profiles) if profiled_product_count is None else profiled_product_count,
        "unprofiled_movement_count": unprofiled,
        "unsupported_unit_movement_count": unsupported_unit,
        "unprofiled_inventory_names": sorted(unprofiled_items),
        "unsupported_inventory_units": sorted(unsupported_items),
    }


def build_priority_actions(
    profile: ComplianceProfile | None,
    frameworks: list[dict[str, Any]],
    reconciliation: dict[str, Any],
    records: list[ComplianceRecord] | None = None,
) -> list[dict[str, Any]]:
    """Return the fewest high-value actions needed to improve evidence readiness.

    This is deliberately a work queue, not a synthetic compliance score: each item tells the
    operator the exact value unlocked and points to one small action in the product.
    """
    if profile is None or not profile.enabled:
        return [
            {
                "kind": "profile",
                "title": "Tell Compliance what you make",
                "description": "Choose your alcohol products to see only the frameworks that apply.",
                "value": "Unlock your personalised compliance plan in under a minute.",
            }
        ]

    actions: list[dict[str, Any]] = []
    if not (profile.settings or {}).get("alcohol_product_types"):
        actions.append(
            {
                "kind": "profile",
                "title": "Choose the alcohol products you make",
                "description": "This removes irrelevant requirements and keeps your plan specific to your operation.",
                "value": "Personalise the plan.",
            }
        )
    unmapped = reconciliation.get("unprofiled_inventory_names", [])
    if unmapped:
        actions.append(
            {
                "kind": "product",
                "title": f"Map {len(unmapped)} product{'s' if len(unmapped) != 1 else ''} already found in Production",
                "description": "Add ABV once and Compliance turns future production and wastage movements into live LAL evidence.",
                "value": "Unlock live Customs production evidence.",
                "suggestions": unmapped[:5],
            }
        )
    elif not reconciliation.get("profiled_product_count"):
        actions.append(
            {
                "kind": "product",
                "title": "Map your first alcohol product",
                "description": "Set its ABV and Compliance will start deriving LAL from Production movements.",
                "value": "Start the live Customs view.",
            }
        )

    # A due date is an operator-visible reminder, rather than a passive field buried
    # in a historic record. This makes recurring self-reviews reliably return to the
    # live work queue before they become overdue.
    today = date.today()
    due_soon = sorted(
        (
            record
            for record in (records or [])
            if record.status == "complete"
            and record.due_date
            and today <= record.due_date <= today + timedelta(days=30)
        ),
        key=lambda record: record.due_date,
    )
    for record in due_soon:
        actions.append(
            {
                "kind": "record",
                "state": "review",
                "title": f"Review due {record.due_date.strftime('%-d %b %Y')}: {record.title}",
                "description": "A scheduled evidence review is coming up. Confirm the proof is still accurate or add a replacement record.",
                "value": "Open the exact control and review its current proof.",
                "framework_slug": record.framework_slug,
                "control_id": record.control_id,
            }
        )

    controls = [
        (framework, control)
        for framework in frameworks
        for control in framework["controls"]
        if control["state"] in {"attention", "setup"}
        and control["control_id"] not in {"product-mapping", "reconciliation"}
    ]
    controls.sort(
        key=lambda item: (0 if item[1]["state"] == "attention" else 1, item[0]["name"], item[1]["control_id"])
    )
    for framework, control in controls:
        actions.append(
            {
                "kind": "record",
                "title": f"{framework['name']}: {control['control_id'].replace('-', ' ').title()}",
                "description": control["reason"],
                "value": control["description"],
                "framework_slug": framework["slug"],
                "control_id": control["control_id"],
                "capture": control.get("capture", {}),
                "state": control["state"],
            }
        )
    return actions[:6]


class ComplianceService:
    def __init__(self, session: Session):
        self.session = session

    def get_profile(self, org_id: UUID) -> ComplianceProfile | None:
        return self.session.query(ComplianceProfile).filter(ComplianceProfile.org_id == org_id).one_or_none()

    def upsert_profile(self, org_id: UUID, data: dict[str, Any]) -> ComplianceProfile:
        profile = self.get_profile(org_id)
        if profile is None:
            profile = ComplianceProfile(org_id=org_id)
            self.session.add(profile)
        for field in ("enabled", "industry_module", "council_name", "trade_waste_consent_reference"):
            if field in data:
                setattr(profile, field, data[field])
        if "settings" in data:
            profile.settings = data["settings"] or {}
        self.session.commit()
        return profile

    def add_record(self, org_id: UUID, user_id: UUID, data: dict[str, Any]) -> ComplianceRecord:
        record = ComplianceRecord(org_id=org_id, created_by_user_id=user_id, **data)
        self.session.add(record)
        self.session.commit()
        return record

    def close_record(self, org_id: UUID, user: User, record_id: UUID, note: str) -> ComplianceRecord | None:
        """Close an open or failed record: a new record says what was done, and the first stays as it was.

        ``None`` when there is no such record here; ``ValueError`` when it has nothing to close."""
        record = (
            self.session.query(ComplianceRecord)
            .filter(ComplianceRecord.id == record_id, ComplianceRecord.org_id == org_id)
            .with_for_update()  # two people closing it at once: the second is told
            .one_or_none()
        )
        if record is None:
            return None
        same_check = [r for r in self.records(org_id, record.framework_slug) if r.control_id == record.control_id]
        settled = settle(same_check, date.today())
        if str(record.id) in settled.closed:
            raise ValueError("This has already been closed. Reload the page to see how.")
        if not settled.closable(record):
            raise ValueError("There's nothing to close on this record")
        return self.add_record(
            org_id,
            user.id,
            {
                "framework_slug": record.framework_slug,
                "control_id": record.control_id,
                "record_type": record.record_type,
                "status": "complete",
                "title": f"Closed: {record.title}"[:255],
                "details": {
                    RESOLVES: str(record.id),
                    "resolution": note,
                    "closed_by": " ".join(part for part in (user.first_name, user.last_name) if part) or user.email,
                },
            },
        )

    def records_page(
        self, org_id: UUID, framework_slug: str | None, control_id: str | None, before: UUID | None, limit: int
    ) -> dict[str, Any]:
        """The newest ``limit`` records, or the next ones after the record ``before``. Records are never edited or
        removed, so going on from one can't skip or repeat any when others are added meanwhile.

        ``outstanding``, on the first page, is every older one that still needs a person, however far back it is.
        ``checks`` counts each check, so none is hidden by a busier one. Raises ``LookupError`` for an unknown
        ``before``.
        """
        records = [r for r in self.records(org_id, framework_slug) if control_id is None or r.control_id == control_id]
        # A closure is shown on the record it closed, so it isn't counted as another one.
        listed = [r for r in records if not is_closing(r)]
        start = 0
        if before is not None:
            start = next((place for place, r in enumerate(listed, 1) if r.id == before), 0)
            if not start:
                raise LookupError("There is no such record")
        end = start + limit
        rows = self.serialised_records(records, listed[start:] if before is None else listed[start:end])
        checks: dict[tuple, dict[str, Any]] = {}
        for record in listed:
            check = checks.setdefault(
                (record.framework_slug, record.control_id),
                {
                    "framework_slug": record.framework_slug,
                    "control_id": record.control_id,
                    "count": 0,
                    "latest": {"title": record.title, "created_at": _iso(record.created_at)},
                },
            )
            check["count"] += 1
        return {
            "records": rows[:limit],
            "total_count": len(listed),
            "has_more": end < len(listed),
            "outstanding": [row for row in rows[limit:] if row["closable"]],
            "checks": list(checks.values()),
        }

    def serialised_records(
        self, records: list[ComplianceRecord], show: list[ComplianceRecord] | None = None
    ) -> list[dict[str, Any]]:
        """``show`` (``None``: all of ``records``), each with how it was closed, or whether it still can be. That
        depends on the rest of its check, so ``records`` must hold all of them."""
        by_check: dict[tuple, list[ComplianceRecord]] = {}
        for record in records:
            by_check.setdefault((record.framework_slug, record.control_id), []).append(record)
        settled = {check: settle(rows, date.today()) for check, rows in by_check.items()}
        out = []
        for record in [r for r in records if not is_closing(r)] if show is None else show:
            state = settled[(record.framework_slug, record.control_id)]
            closed = closing(state, record)
            out.append(
                serialise_record(record)
                | {
                    "closed": _iso(closed) if closed else None,
                    "closable": state.closable(record),
                }
            )
        return out

    def product_profiles(self, org_id: UUID) -> list[AlcoholProductProfile]:
        return (
            self.session.query(AlcoholProductProfile)
            .filter(AlcoholProductProfile.org_id == org_id)
            .order_by(AlcoholProductProfile.inventory_name)
            .all()
        )

    def add_product_profile(self, org_id: UUID, data: dict[str, Any]) -> AlcoholProductProfile:
        profile = AlcoholProductProfile(org_id=org_id, **data)
        self.session.add(profile)
        product_setup_history.record_change(self.session, profile, before={})
        self.session.commit()
        return profile

    def records(self, org_id: UUID, framework_slug: str | None = None) -> list[ComplianceRecord]:
        query = self.session.query(ComplianceRecord).filter(ComplianceRecord.org_id == org_id)
        if framework_slug:
            query = query.filter(ComplianceRecord.framework_slug == framework_slug)
        return query.order_by(ComplianceRecord.created_at.desc(), ComplianceRecord.id.desc()).all()

    def invalid_core_source_references(self, org_id: UUID, source_refs: list[str]) -> list[str]:
        """Ensure a claimed Core link actually belongs to this tenant.

        External documents stay in ``evidence_reference``.  ``source_refs`` is deliberately
        stricter: it is a trustable link to a known core execution, evidence file or inventory
        movement, rather than unverified text that merely looks connected.
        """
        invalid: list[str] = []
        parsed_source_ids: set[UUID] = set()
        for source_ref in source_refs:
            try:
                source_id = UUID(source_ref)
            except (TypeError, ValueError):
                invalid.append(source_ref)
                continue
            parsed_source_ids.add(source_id)

        if not parsed_source_ids:
            return invalid

        # A record may join any Core evidence type. Fetch each finite source table once
        # rather than querying once per reference (audit packs can carry many references).
        valid_source_ids = {
            source_id
            for rows in (
                self.session.query(Execution.id)
                .filter(Execution.org_id == org_id, Execution.id.in_(parsed_source_ids))
                .all(),
                self.session.query(ExecutionEvidence.id)
                .filter(ExecutionEvidence.org_id == org_id, ExecutionEvidence.id.in_(parsed_source_ids))
                .all(),
                self.session.query(ExecutionStep.id)
                .filter(ExecutionStep.org_id == org_id, ExecutionStep.id.in_(parsed_source_ids))
                .all(),
                self.session.query(InventoryMovement.id)
                .filter(InventoryMovement.org_id == org_id, InventoryMovement.id.in_(parsed_source_ids))
                .all(),
                self.session.query(InventoryItem.id)
                .filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(parsed_source_ids))
                .all(),
            )
            for (source_id,) in rows
        }
        for source_ref in source_refs:
            try:
                source_id = UUID(source_ref)
            except (TypeError, ValueError):
                continue
            if source_id not in valid_source_ids:
                invalid.append(source_ref)
        return invalid

    def _core_movement_summary(self, org_id: UUID) -> dict[str, str]:
        rows = (
            self.session.query(InventoryMovement.movement_type, func.coalesce(func.sum(InventoryMovement.quantity), 0))
            .filter(InventoryMovement.org_id == org_id)
            .group_by(InventoryMovement.movement_type)
            .all()
        )
        return {str(kind): str(quantity) for kind, quantity in rows}

    def data_coverage(
        self,
        org_id: UUID,
        reconciliation: dict[str, Any] | None = None,
        records: list[ComplianceRecord] | None = None,
    ) -> dict[str, Any]:
        """Make the boundary of derived insight visible instead of implying omniscience.

        Accepts already-computed reconciliation/records so callers building a full overview
        or audit pack don't re-run the org-wide movement scan and records query a second time.
        """
        latest_movement = (
            self.session.query(func.max(InventoryMovement.created_at))
            .filter(InventoryMovement.org_id == org_id)
            .scalar()
        )
        profiles = self.product_profiles(org_id)
        live = reconciliation if reconciliation is not None else self.customs_reconciliation(org_id)
        if records is None:
            records = self.records(org_id)
        records = [record for record in records if not is_closing(record)]
        evidence_records = sum(1 for record in records if record.evidence_reference)
        linked_records = sum(1 for record in records if record.source_refs)
        gaps = live["unprofiled_movement_count"] + live["unsupported_unit_movement_count"]
        completed_prompt_steps = (
            self.session.query(ExecutionStep)
            .filter(
                ExecutionStep.org_id == org_id,
                ExecutionStep.status == ExecutionStepStatus.COMPLETED,
                ExecutionStep.execution_data.isnot(None),
            )
            .count()
        )
        active_evidence_files = (
            self.session.query(ExecutionEvidence)
            .filter(ExecutionEvidence.org_id == org_id, ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE)
            .count()
        )
        return _iso(
            {
                "inventory_movements_last_updated_at": latest_movement,
                "alcohol_product_profiles": len(profiles),
                "unresolved_live_data_gaps": gaps,
                "manual_evidence_records": len(records),
                "records_with_evidence_reference": evidence_records,
                "records_linked_to_core": linked_records,
                "completed_core_steps_with_captured_data": completed_prompt_steps,
                "active_core_evidence_files": active_evidence_files,
                "scope": "Customs production and wastage LAL is derived from Production inventory movements; other obligations are evidence-led until their data capture is connected.",
            }
        )

    def recent_core_proof(self, org_id: UUID) -> list[dict[str, Any]]:
        """Offer captured Core proof to reuse, avoiding a parallel compliance record system."""
        files = (
            self.session.query(ExecutionEvidence)
            .filter(ExecutionEvidence.org_id == org_id, ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE)
            .order_by(ExecutionEvidence.created_at.desc())
            .limit(8)
            .all()
        )
        file_candidates = [
            _iso(
                {
                    "id": record.id,
                    "execution_id": record.execution_id,
                    "kind": "file",
                    "title": record.file_name,
                    "created_at": record.created_at,
                }
            )
            for record in files
        ]
        steps = (
            self.session.query(ExecutionStep, Step.name)
            .join(Step, Step.id == ExecutionStep.step_id)
            .filter(
                ExecutionStep.org_id == org_id,
                ExecutionStep.status == ExecutionStepStatus.COMPLETED,
                ExecutionStep.execution_data.isnot(None),
            )
            .order_by(ExecutionStep.completed_at.desc())
            .limit(8)
            .all()
        )
        step_candidates = [
            _iso(
                {
                    "id": step.id,
                    "execution_id": step.execution_id,
                    "kind": "execution-step",
                    "title": f"Completed Production step: {step_name}",
                    "created_at": step.completed_at,
                }
            )
            for step, step_name in steps
        ]
        return (file_candidates + step_candidates)[:8]

    def search_core_sources(self, org_id: UUID, kind: str, query: str, offset: int) -> dict[str, Any]:
        """Page through selectable Core records, always scoped to the current tenant."""
        limit = 20
        pattern = f"%{query.replace('\\', r'\\').replace('%', r'\%').replace('_', r'\_')}%"
        if kind == "file":
            rows = (
                self.session.query(ExecutionEvidence)
                .filter(
                    ExecutionEvidence.org_id == org_id,
                    ExecutionEvidence.evidence_status == EVIDENCE_STATUS_ACTIVE,
                    ExecutionEvidence.file_name.ilike(pattern, escape="\\"),
                )
                .order_by(ExecutionEvidence.created_at.desc(), ExecutionEvidence.id.desc())
                .offset(offset)
                .limit(limit + 1)
                .all()
            )
            sources = [
                {"id": row.id, "kind": kind, "title": row.file_name, "created_at": row.created_at}
                for row in rows[:limit]
            ]
        elif kind == "execution-step":
            rows = (
                self.session.query(ExecutionStep, Step.name)
                .join(Step, Step.id == ExecutionStep.step_id)
                .filter(
                    ExecutionStep.org_id == org_id,
                    Step.org_id == org_id,
                    ExecutionStep.status == ExecutionStepStatus.COMPLETED,
                    Step.name.ilike(pattern, escape="\\"),
                )
                .order_by(ExecutionStep.completed_at.desc(), ExecutionStep.id.desc())
                .offset(offset)
                .limit(limit + 1)
                .all()
            )
            sources = [
                {"id": step.id, "kind": kind, "title": f"Completed Core step: {name}", "created_at": step.completed_at}
                for step, name in rows[:limit]
            ]
        elif kind == "execution":
            rows = (
                self.session.query(Execution, Process.name)
                .join(Process, Process.id == Execution.process_id)
                .filter(Execution.org_id == org_id, Process.org_id == org_id, Process.name.ilike(pattern, escape="\\"))
                .order_by(Execution.created_at.desc(), Execution.id.desc())
                .offset(offset)
                .limit(limit + 1)
                .all()
            )
            sources = [
                {"id": execution.id, "kind": kind, "title": f"Execution: {name}", "created_at": execution.created_at}
                for execution, name in rows[:limit]
            ]
        elif kind == "movement":
            rows = (
                self.session.query(InventoryMovement, InventoryItem.name)
                .join(InventoryItem, InventoryItem.id == InventoryMovement.inventory_item_id)
                .filter(
                    InventoryMovement.org_id == org_id,
                    InventoryItem.org_id == org_id,
                    InventoryItem.name.ilike(pattern, escape="\\"),
                )
                .order_by(InventoryMovement.created_at.desc(), InventoryMovement.id.desc())
                .offset(offset)
                .limit(limit + 1)
                .all()
            )
            sources = [
                {
                    "id": movement.id,
                    "kind": kind,
                    "title": f"{movement.movement_type.title()} · {name} · {movement.quantity} {movement.unit}",
                    "created_at": movement.created_at,
                }
                for movement, name in rows[:limit]
            ]
        else:
            raise ValueError("Unknown Core source type")
        return {"sources": _iso(sources), "has_more": len(rows) > limit}

    def customs_reconciliation(self, org_id: UUID) -> dict[str, Any]:
        """Calculate litres of alcohol from profiled production and wastage movements.

        Unprofiled or incompatible movements are stated explicitly. They are never
        treated as zero, because that would make an apparent reconciliation unreliable.
        """
        # Each movement's profile is its lot's output's (wb NAMEID-EXCISE), never a same-named one.
        profiles = ProductProfiles(self.session, org_id)
        rows = (
            self.session.query(InventoryMovement, InventoryItem.source_output_id, InventoryItem.name)
            .join(
                InventoryItem,
                (InventoryItem.id == InventoryMovement.inventory_item_id) & (InventoryItem.org_id == org_id),
            )
            .filter(InventoryMovement.org_id == org_id)
            .all()
        )
        movements = [
            (movement, output_id, profiles.label(profiles.for_output(output_id), output_id, name))
            for movement, output_id, name in rows
            if not profiles.is_not_alcohol(output_id)
        ]
        linked = {profile.id for profile in profiles.by_output.values()}
        return calculate_customs_reconciliation(profiles.by_output, movements, profiled_product_count=len(linked))

    def _control_state(
        self,
        profile: ComplianceProfile,
        framework: dict[str, Any],
        control_id: str,
        records: list[ComplianceRecord],
        reconciliation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Programmes share control ids, and one's proof says nothing about another's.
        relevant = [r for r in records if r.framework_slug == framework["slug"] and r.control_id == control_id]
        today = date.today()
        settled = settle(relevant, today)
        relevant = [record for record in relevant if not is_closing(record)]
        failed = next((record for record in settled.open if record.status in {"failed", "open"}), None)
        overdue = next(
            (record for record in (*settled.open, *settled.lapsed) if record.due_date and record.due_date < today), None
        )
        breached = next((record for record in settled.open if over_limit(record)), None)
        if failed or overdue or breached:
            reason = "Open or failed record"
            if overdue:
                reason = f"Overdue since {overdue.due_date.isoformat()}"
            elif breached:
                reason = "Recorded value exceeds configured limit"
            return {"control_id": control_id, "state": "attention", "reason": reason, "record_count": len(relevant)}

        # Licence scope, renewal and certified managers are proven by the licensing register.
        if framework["slug"] == "liquor-licence":
            from app.features.compliant.modules.nz_alcohol.licensing import derived_control_state

            derived = derived_control_state(self.session, profile.org_id, control_id, today)
            if derived is not None:
                return {"control_id": control_id, **derived, "record_count": len(relevant)}

        # The two controls below can prove their setup from trusted core/CRM data.
        if control_id == "product-mapping":
            mapping_count = len(self.product_profiles(profile.org_id))
            crm_mapping_count = (
                self.session.query(ProductMapping).filter(ProductMapping.org_id == profile.org_id).count()
            )
            if mapping_count:
                return {
                    "control_id": control_id,
                    "state": "compliant",
                    "reason": "Alcohol product profiles configured",
                    "record_count": mapping_count,
                }
            if crm_mapping_count or (profile.settings or {}).get("customs_product_mappings"):
                return {
                    "control_id": control_id,
                    "state": "setup",
                    "reason": "Sales mapping exists; add ABV product profiles for reconciliation",
                    "record_count": crm_mapping_count,
                }
        if control_id == "reconciliation":
            live = reconciliation if reconciliation is not None else self.customs_reconciliation(profile.org_id)
            if not live["profiled_product_count"]:
                return {
                    "control_id": control_id,
                    "state": "setup",
                    "reason": "Add alcohol product profiles before calculating litres of alcohol",
                    "record_count": len(relevant),
                }
            if live["unprofiled_movement_count"] or live["unsupported_unit_movement_count"]:
                return {
                    "control_id": control_id,
                    "state": "attention",
                    "reason": "Live Customs calculation has unprofiled or unsupported movements",
                    "record_count": len(relevant),
                }
            declared_raw = declared_litres(settled, relevant)
            if declared_raw is not None:
                try:
                    declared = Decimal(str(declared_raw))
                except InvalidOperation:
                    return {
                        "control_id": control_id,
                        "state": "attention",
                        "reason": "Declared LAL must be numeric",
                        "record_count": len(relevant),
                    }
                calculated = Decimal(live["production_litres_of_alcohol"]) - Decimal(live["wastage_litres_of_alcohol"])
                try:
                    tolerance = Decimal(str((profile.settings or {}).get("customs_lal_tolerance", "0.01")))
                except InvalidOperation:
                    tolerance = Decimal("0.01")
                variance = abs(calculated - declared)
                if variance > tolerance:
                    return {
                        "control_id": control_id,
                        "state": "attention",
                        "reason": f"Declared LAL differs from calculated LAL by {variance}",
                        "record_count": len(relevant),
                    }
        if control_id == "consent-profile" and profile.council_name and profile.trade_waste_consent_reference:
            return {
                "control_id": control_id,
                "state": "compliant",
                "reason": "Council consent profile configured",
                "record_count": 0,
            }
        if settled.current:
            return {
                "control_id": control_id,
                "state": "compliant",
                "reason": "Current evidence recorded",
                "record_count": len(relevant),
            }
        return {
            "control_id": control_id,
            "state": "setup",
            "reason": "Evidence or configuration required",
            "record_count": 0,
        }

    def evaluate(
        self,
        org_id: UUID,
        records: list[ComplianceRecord] | None = None,
        reconciliation: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        profile = self.get_profile(org_id)
        if profile is None or not profile.enabled:
            return []
        if records is None:
            records = self.records(org_id)
        frameworks: list[dict[str, Any]] = []
        for base_framework in NZ_ALCOHOL_FRAMEWORKS:
            framework = framework_for_profile(base_framework, profile.settings or {})
            applies_to = framework.get("applies_to", "all_alcohol")
            if not framework_applies(applies_to, profile.settings, profile.trade_waste_consent_reference):
                continue
            controls = []
            for control_id, description in framework["controls"]:
                control = self._control_state(profile, framework, control_id, records, reconciliation)
                control["description"] = description
                control["capture"] = capture_requirements(framework["slug"], control_id, profile.settings or {})
                control["source_reference"] = control_reference(framework["slug"], control_id)
                controls.append(control)
            states = {control["state"] for control in controls}
            state = "attention" if "attention" in states else "setup" if "setup" in states else "compliant"
            current_controls = sum(control["state"] == "compliant" for control in controls)
            frameworks.append(
                {
                    "slug": framework["slug"],
                    "name": framework["name"],
                    "version": framework["version"],
                    "source_title": framework["source_title"],
                    "source_url": framework["source_url"],
                    "applicable_product_types": list(applies_to) if isinstance(applies_to, tuple) else applies_to,
                    "state": state,
                    "controls": controls,
                    # This is evidence coverage, not a regulatory compliance score.
                    # It tells an operator how much of this selected module presently
                    # has a current proof record or a bounded Core observation.
                    "evidence_coverage": {
                        "current_controls": current_controls,
                        "total_controls": len(controls),
                        "percent": round((current_controls / len(controls)) * 100) if controls else 0,
                        "label": "Current operational evidence coverage",
                    },
                }
            )
        return frameworks

    def overview(self, org_id: UUID) -> dict[str, Any]:
        profile = self.get_profile(org_id)
        # Computed once and threaded through evaluate()/data_coverage() below: both would
        # otherwise re-run the org-wide movement scan and records query on every dashboard
        # load. profile.enabled is a precondition for evaluate() ever returning frameworks
        # (customs-alcohol always matches once enabled), so this mirrors the old `if frameworks`
        # gate without needing frameworks computed first.
        if profile is not None and profile.enabled:
            records = self.records(org_id)
            reconciliation = self.customs_reconciliation(org_id)
        else:
            records = []
            reconciliation = {}
        frameworks = self.evaluate(org_id, records=records, reconciliation=reconciliation)
        for framework in frameworks:
            overdue = sum(
                1 for control in framework["controls"] if str(control.get("reason") or "").startswith("Overdue since")
            )
            framework["summary_health"] = module_summary_health(framework["evidence_coverage"], overdue=overdue)
        # The tailored NP3 register considers structured logs and evidence derived
        # from Core. Project that exact health into the module summary rather than
        # showing the generic catalogue count beside a different NP3 audit count.
        programme = (profile.settings or {}).get("food_control_programme") if profile is not None else None
        if profile is not None and profile.enabled and programme in ("np1", "np2", "np3"):
            np3_health = self.np3_audit(org_id)["health"]
            for framework in frameworks:
                if framework["slug"] == f"{programme}-food-control":
                    framework["np3_audit_health"] = np3_health
                    framework["evidence_coverage"] = np3_audit_coverage(np3_health)
                    framework["summary_health"] = module_summary_health(
                        framework["evidence_coverage"], overdue=int(np3_health.get("overdue") or 0)
                    )
        counts = {"compliant": 0, "attention": 0, "setup": 0}
        for framework in frameworks:
            counts[framework["state"]] += 1
        return {
            "profile": None
            if profile is None
            else _iso(
                {
                    "enabled": profile.enabled,
                    "industry_module": profile.industry_module,
                    "council_name": profile.council_name,
                    "trade_waste_consent_reference": profile.trade_waste_consent_reference,
                    "settings": profile.settings or {},
                }
            ),
            "frameworks": frameworks,
            "counts": counts,
            "core_movement_summary": self._core_movement_summary(org_id) if frameworks else {},
            "customs_reconciliation": reconciliation,
            "data_coverage": self.data_coverage(org_id, reconciliation=reconciliation, records=records)
            if frameworks
            else {},
            "priority_actions": build_priority_actions(profile, frameworks, reconciliation, records=records),
            "evidence_readiness": {
                "current_controls": sum(framework["summary_health"]["evidence_ready"] for framework in frameworks),
                "total_controls": sum(framework["summary_health"]["total_controls"] for framework in frameworks),
                "label": "Current operational evidence, not a legal compliance score.",
            },
            "core_proof_candidates": self.recent_core_proof(org_id) if profile else [],
            "trade_waste_catalogues": [
                {key: value for key, value in catalogue.items() if key != "controls"} | {"slug": slug}
                for slug, catalogue in TRADE_WASTE_CATALOGUES.items()
            ],
            "selected_trade_waste_catalogue": council_catalogue((profile.settings or {}).get("trade_waste_council"))
            if profile
            else None,
            "disclaimer": "Operational evidence status only. Review requirements with the relevant regulator or adviser.",
        }

    def np3_audit(self, org_id: UUID) -> dict[str, Any]:
        """Return the upcoming-verification checklist and only its linked evidence."""
        profile = self.get_profile(org_id)
        settings = profile.settings or {} if profile else {}
        programme = settings.get("food_control_programme", "np3")
        if profile is not None and profile.enabled and programme not in ("np1", "np2", "np3"):
            raise ValueError("Select a national programme in Configuration to use the verification workspace")
        if programme not in ("np1", "np2", "np3"):
            programme = "np3"
        records = self.records(org_id, f"{programme}-food-control") if profile and profile.enabled else []
        derived_evidence, live_summary = (
            derive_np3_core_evidence(self.session, org_id) if profile and profile.enabled else ([], {})
        )
        staff = (
            [
                {
                    "id": str(user.id),
                    "name": " ".join(part for part in (user.first_name, user.last_name) if part) or user.email,
                    "created_at": user.created_at,
                }
                for user in self.session.query(User)
                .filter(User.org_id == org_id, User.is_active.is_(True))
                .order_by(User.first_name, User.last_name, User.email)
                .all()
            ]
            if profile and profile.enabled
            else []
        )
        rows = build_np3_audit_rows(records, derived_evidence, staff=staff, programme=programme)
        review_interval_months = settings.get("np3_review_interval_months", 6)
        check_review_intervals = settings.get("np3_check_review_intervals", {})
        for row in rows:
            row["default_review_interval_months"] = check_review_intervals.get(
                row["control_id"], review_interval_months
            )
        record_ids = {item["id"] for row in rows for item in (*row["history"], *row["log_entries"]) if item.get("id")}
        attached = files_by_record(self.session, org_id, list(record_ids))
        for row in rows:
            for item in (*row["history"], *row["log_entries"]):
                item["files"] = attached.get(item.get("id"), [])
        signer_ids = {
            event["created_by_user_id"] for row in rows for event in row["history"] if event["created_by_user_id"]
        }
        signers = (
            {
                user.id: " ".join(part for part in (user.first_name, user.last_name) if part) or user.email
                for user in self.session.query(User).filter(User.org_id == org_id, User.id.in_(signer_ids)).all()
            }
            if signer_ids
            else {}
        )
        for row in rows:
            for event in row["history"]:
                event["signed_off_by"] = signers.get(event.pop("created_by_user_id"), "Former team member")
        # Recap topics can appear in two navigation sections. They are one underlying
        # control, so health cards and notifications deliberately count them once.
        unique_rows = list({row["control_id"]: row for row in rows}.values())
        counts = {
            state: sum(1 for row in unique_rows if row["state"] == state) for state in ("ready", "attention", "missing")
        }
        today = date.today()
        overdue_rows = [row for row in unique_rows if row.get("review_due_date") and row["review_due_date"] < today]
        due_soon_rows = [
            row
            for row in unique_rows
            if row.get("review_due_date") and today <= row["review_due_date"] <= today + timedelta(days=30)
        ]
        guidance_actions = [row for row in unique_rows if row["guidance_update_required"]]
        remediation_rows = [row for row in unique_rows if row["open_remediation"]]
        work_queue = (
            [
                {
                    "kind": "missing-evidence",
                    "severity": "attention",
                    "control_id": row["control_id"],
                    "title": f"Add evidence: {row['topic']}",
                    "description": "This check has no current evidence. Open it to record proof or explain what needs attention.",
                }
                for row in unique_rows
                if row["state"] == "missing"
            ]
            + [
                {
                    "kind": "overdue-review",
                    "severity": "overdue",
                    "control_id": row["control_id"],
                    "title": f"Review overdue: {row['topic']}",
                    "description": "The scheduled NP3 sign-off is overdue. Review the evidence and create a fresh attestation.",
                    "due_date": row["review_due_date"],
                }
                for row in overdue_rows
            ]
            + [
                {
                    "kind": "guidance-update",
                    "severity": "attention",
                    "control_id": row["control_id"],
                    "title": f"Guidance changed: {row['topic']}",
                    "description": "The official NP3 guidance changed after the last sign-off. Reconfirm this check.",
                }
                for row in guidance_actions
            ]
            + [
                {
                    "kind": "open-remediation",
                    "severity": "attention",
                    "control_id": row["control_id"],
                    "title": f"Follow up an open record: {row['topic']}",
                    "description": "A logged deviation, incident or corrective action is still open.",
                }
                for row in remediation_rows
            ]
            + [
                {
                    "kind": "due-soon-review",
                    "severity": "due-soon",
                    "control_id": row["control_id"],
                    "title": f"Review due soon: {row['topic']}",
                    "description": "Review the current evidence before the scheduled sign-off date.",
                    "due_date": row["review_due_date"],
                }
                for row in due_soon_rows
            ]
        )
        category_by_control = {row["control_id"]: row["category_key"] for row in unique_rows}
        work_queue = prioritise_work_queue(
            [{**item, "category_key": category_by_control[item["control_id"]]} for item in work_queue]
        )
        return _iso(
            {
                "org_name": self.session.query(Organisation.name).filter(Organisation.id == org_id).scalar()
                or "Organisation",
                "programme": programme,
                "programme_label": GUIDANCE[programme]["label"],
                "programme_short": GUIDANCE[programme]["short"],
                "guidance_url": GUIDANCE[programme]["url"],
                "verification": {
                    "date": settings.get("np3_verification_date"),
                    "verifier": settings.get("np3_verifier_name"),
                    "location": settings.get("np3_verification_location"),
                },
                "default_review_interval_months": review_interval_months,
                "preparation_items": PREPARATION_ITEMS,
                "categories": [
                    {"key": f"section-{index}", "title": category}
                    for index, (category, _topics) in enumerate(audit_categories(programme))
                ],
                "rows": rows,
                "counts": counts,
                "staff": staff,
                "health": {
                    "ok": counts["ready"],
                    "needs_attention": counts["attention"] + counts["missing"],
                    "needs_evidence": counts["missing"],
                    "overdue": len(overdue_rows),
                    "due_soon": len(due_soon_rows),
                    "open_remediation": len(remediation_rows),
                },
                "work_queue": work_queue,
                "guided_steps": build_guided_steps(work_queue),
                "configuration_required": not bool(profile and profile.enabled),
                "core_evidence": (
                    self.data_coverage(org_id, records=records) | {"live_np3_evidence": live_summary}
                    if profile and profile.enabled
                    else {}
                ),
            }
        )

    def build_audit_pack(
        self,
        org_id: UUID,
        framework_slug: str,
        generated_by_user_id: UUID,
        period_start: date | None,
        period_end: date | None,
    ) -> dict[str, Any]:
        framework = framework_by_slug(framework_slug)
        if framework is None:
            raise ValueError("Unknown framework")
        profile = self.get_profile(org_id)
        if profile is None or not profile.enabled:
            raise ValueError("Compliance is not enabled for this organisation")
        # Reject an inapplicable-but-real framework before any query: applicability is a
        # pure function of the profile's settings and the static catalogue, so it costs
        # nothing to check first and it saves every caller of a known-inapplicable slug
        # from paying for the org-wide movement scan below.
        applies_to = framework.get("applies_to", "all_alcohol")
        if not framework_applies(applies_to, profile.settings, profile.trade_waste_consent_reference):
            raise ValueError("Framework is not applicable to this organisation's current profile")
        # How a record was closed comes with that record, whatever period the pack covers.
        records = self.serialised_records(self.records(org_id, framework_slug))
        start, end = _iso(period_start), _iso(period_end)
        records = [
            record
            for record in records
            if (not start or not record["period_end"] or record["period_end"] >= start)
            and (not end or not record["period_start"] or record["period_start"] <= end)
        ]
        # Computed once and reused below: evaluate() and data_coverage() would otherwise
        # each re-run the same org-wide movement scan and records query.
        all_records = self.records(org_id)
        reconciliation = self.customs_reconciliation(org_id)
        state = next(
            (
                item
                for item in self.evaluate(org_id, records=all_records, reconciliation=reconciliation)
                if item["slug"] == framework_slug
            ),
            None,
        )
        if state is None:
            # Unreachable given the framework_applies() gate above, which uses the same
            # predicate evaluate() filters on — kept as a guard, not an assertion, so any
            # future drift between the two fails as a clean 400 instead of a 500.
            raise ValueError("Framework is not applicable to this organisation's current profile")
        payload = _iso(
            {
                "title": f"{framework['name']} audit pack",
                "generated_at": datetime.now(UTC),
                "framework": state,
                "period_start": period_start,
                "period_end": period_end,
                "profile": {"council_name": profile.council_name, "consent": profile.trade_waste_consent_reference},
                "source_data": {
                    "inventory_movements": self._core_movement_summary(org_id),
                    "customs_reconciliation": reconciliation,
                    "data_coverage": self.data_coverage(org_id, reconciliation=reconciliation, records=all_records),
                },
                "records": records,
                "disclaimer": "This pack presents recorded evidence and derived operational checks; it is not a certification of legal compliance.",
            }
        )
        checksum = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        report = ComplianceReport(
            org_id=org_id,
            framework_slug=framework_slug,
            period_start=period_start,
            period_end=period_end,
            generated_by_user_id=generated_by_user_id,
            checksum_sha256=checksum,
            payload=payload,
        )
        self.session.add(report)
        self.session.commit()
        return {"report_id": str(report.id), "checksum_sha256": checksum, "payload": payload}


def nz_alcohol_active(session: Session, org_id) -> bool:
    """The org holds the Compliant subscription and runs the NZ Alcohol module (gates Sales -> Excise)."""
    from app.core.security.entitlements import org_has_feature
    from app.utils.config_loader import config

    if not org_id or not bool(config.compliant_enabled):
        return False
    org_uuid = org_id if isinstance(org_id, UUID) else UUID(str(org_id))
    if not org_has_feature(session, org_uuid, "compliant"):
        return False
    profile = ComplianceService(session).get_profile(org_uuid)
    return bool(profile and profile.enabled and profile.industry_module == "nz_alcohol")
