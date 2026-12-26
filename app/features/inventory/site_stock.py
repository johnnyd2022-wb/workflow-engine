"""The stock list for someone whose role is limited to some sites (S2S-SITES-STAFF, docs/staff-site-role-foundations.md).

Only lots at their own sites, and only facts about the lot itself. What the full list also adds (the workflow,
batch and steps that made a lot, its inputs, planned batches, system findings, audit history) can describe
other sites, so none of it is here. A lot with no site is at nobody's site and is left out.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

from app.core.backend.pagination import encode_list_cursor
from app.core.db.models.execution import Execution
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.stock_location import StockLocation
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.services.lot_holds import open_holds
from app.core.utils.inventory_quantity import quantity_to_api_str
from app.core.utils.time import nz_date_words
from app.features.compliance_checks.checks.output_ready_date_check import get_operator_ready_instant_for_item
from app.features.contract_manufacturing.services.goods_as_input import refused_goods


def _iso(value):
    return value.isoformat() if value else None


def site_stock(
    session,
    scope,
    *,
    inventory_type=None,
    site_id: UUID | None = None,
    limit=None,
    cursor=None,
    for_batch: bool = False,
    execution_id: UUID | None = None,
) -> dict:
    """The body of ``GET /api/core/inventory`` for ``scope``, a selected-site ``StaffSiteScope``.

    ``for_batch``: the lots to pick from when recording a step, with what would stop each one. ``execution_id`` is
    that batch once it's saved: only lots where it is made, and none for a batch that isn't theirs.
    """
    org_id = scope.org_id
    site_ids = scope.site_ids if site_id is None else scope.site_ids & {site_id}
    if execution_id is not None:
        made_at = (
            session.query(Execution.site_id).filter(Execution.org_id == org_id, Execution.id == execution_id).scalar()
        )
        site_ids = site_ids & {made_at}
    repo = InventoryRepository(session)
    items = repo.list_inventory_items(
        org_id=org_id,
        inventory_type=inventory_type,
        site_ids=site_ids,
        limit=limit + 1 if limit is not None else None,
        cursor=cursor,
        non_empty_only=True,
    )
    more = limit is not None and len(items) > limit
    items = items[:limit] if more else items
    holds = open_holds(session, org_id, [item.id for item in items])
    areas = dict(
        session.query(StockLocation.id, StockLocation.name).filter(
            StockLocation.org_id == org_id,
            StockLocation.id.in_({item.location_id for item in items if item.location_id}),
        )
    )
    steps = {
        step.id: step
        for step in session.query(ExecutionStep)
        .join(Execution, ExecutionStep.execution_id == Execution.id)
        .filter(
            Execution.org_id == org_id,
            ExecutionStep.id.in_({item.source_execution_step_id for item in items if item.source_execution_step_id}),
        )
    }

    refused = refused_goods(session, org_id, [item.id for item in items], execution_id) if for_batch else {}
    now = datetime.now(UTC)

    def for_recording(item, ready):
        """What the picker warns about: goods it can't use, not ready yet, or past their date."""
        return {
            "input_block_reason": refused.get(item.id),
            "expired": item.expiry_date is not None and item.expiry_date < date.today(),
            "system_findings": [
                {"check_id": "output_ready_date", "reason": f"Can't be used until {nz_date_words(ready)}."}
            ]
            if ready is not None and now < ready
            else [],
        }

    def line(item):
        hold = holds.get(item.id)
        ready = get_operator_ready_instant_for_item(
            session, item, execution_step=steps.get(item.source_execution_step_id)
        )
        return {
            "id": str(item.id),
            "name": item.name,
            "quantity": quantity_to_api_str(item.quantity),
            "unit": item.unit,
            "inventory_type": item.inventory_type,
            "barcode": item.barcode,
            "supplier": item.supplier,
            "supplier_batch_number": item.supplier_batch_number,
            "purchase_date": _iso(item.purchase_date),
            "expiry_date": _iso(item.expiry_date),
            "created_at": _iso(item.created_at),
            "ready_date_display": _iso(ready),
            "site_id": str(item.site_id),
            "location_id": str(item.location_id) if item.location_id else None,
            "location_name": areas.get(item.location_id),
            "quality_hold": {"id": str(hold.id), "reason": hold.reason, "placed_at": hold.placed_at.isoformat()}
            if hold
            else None,
            "extra_data": {},
            "system_findings": [],
            "committed": [],
            **(for_recording(item, ready) if for_batch else {}),
        }

    body = {
        "inventory_items": [line(item) for item in items],
        **repo.inventory_list_totals(org_id, inventory_type, None, None, non_empty_only=True, site_ids=site_ids),
    }
    if limit is not None:
        body["has_more"] = more
        body["next_cursor"] = encode_list_cursor(items[-1].created_at, items[-1].id) if more else None
    return body
