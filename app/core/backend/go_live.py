"""Go live with a stocktake instead of reconstructing history (plan item 1.3).

A new producer records their next batches as normal. What they already hold is entered
once, as **opening stock** counted on a go-live date:

- finished goods, one row per workflow's final output (whole units for bottles), with
  the org's own batch ID and, if known, bottling date and ABV;
- spirit (or beer, wine...) still in tank or barrel, as opening work in progress that a
  later step can take as an input, so nobody rebuilds past production;
- raw materials through the existing add-stock screens.

Opening stock is written with its own reason (``OPENING_BALANCE``), carries
``extra_data.opening_stock`` and the as-of date, and is not a traceability gap. Xero sales
dated before the go-live date are left out of batch matching (see
``SalesTraceabilityService``).

Finished goods are counted against a product's identity, the workflow output
(``source_output_id``), never its name (wb NAMEID-FIFO): sales draw stock by that id, so a
lot without one can't be sold. Each final output gets its own row, even when two workflows
name their product alike. A row posted without an id is never matched by its name: it is
recorded without one and waits on this page for the owner to say which product it is.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from flask import Blueprint, g, jsonify, render_template
from pydantic import Field, StringConstraints

from app.core.db import db_session
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process
from app.core.db.models.step import Step
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason
from app.core.domain.library_stock import library_output_id
from app.core.security.permissions import requires_auth
from app.core.services.product_identity import is_product_output, product_outputs
from app.core.utils.log_action import log_action
from app.core.utils.unit_conversion import is_count_unit, whole_count_error
from app.observability import get_logger
from app.utils.request_validation import CleanName, CleanText, InvalidInputError, JsonInput, read_json

logger = get_logger(__name__)

_OPENING_TYPES = {
    "final_product": InventoryType.FINAL_PRODUCT.value,
    "work_in_progress": InventoryType.WORK_IN_PROGRESS.value,
}
_MAX_ITEMS = 200


class GoLiveDateInput(JsonInput):
    go_live_date: date


class OpeningStockRow(JsonInput):
    name: Annotated[CleanName, StringConstraints(max_length=255)]
    inventory_type: Literal["final_product", "work_in_progress"] = "final_product"
    unit: Annotated[CleanText, StringConstraints(max_length=50)] | None = None
    quantity: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=4)]
    abv_percent: Annotated[Decimal, Field(ge=0, le=100, decimal_places=4)] | Literal[""] | None = None
    bottled_on: date | Literal[""] | None = None
    batch_id: Annotated[CleanText, StringConstraints(max_length=255)] | None = None
    # Which product (workflow output) a finished row is. The page always sends it.
    source_output_id: UUID | None = None
    # The part-filled remainder of that product, in mL: its own product (library stock).
    library: bool = False


class OpeningProductInput(JsonInput):
    source_output_id: UUID


class OpeningStockInput(JsonInput):
    items: Annotated[list[OpeningStockRow], Field(min_length=1, max_length=_MAX_ITEMS)]
    site_id: UUID | None = None


def _org_id() -> UUID:
    return UUID(g.org_id)


def _ordered_steps(session, org_id: UUID):
    """Each workflow (by name) with its steps in run order; the last step makes the final outputs."""
    processes = session.query(Process).filter(Process.org_id == org_id).order_by(Process.name.asc()).all()
    steps = session.query(Step).filter(Step.org_id == org_id).yield_per(200)
    by_process: dict = {}
    for step in steps:
        by_process.setdefault(step.process_id, []).append(step)
    for process in processes:
        yield (
            process,
            sorted(
                by_process.get(process.id, []),
                key=lambda s: (s.position if s.position is not None else 0, s.step_number or 0),
            ),
        )


def final_outputs_by_workflow(session, org_id: UUID) -> list[dict]:
    """Every workflow's final outputs, keyed by the workflow's id, never merged by name.

    ``output_id`` is available for workflows with recorded output IDs.
    """
    entries = []
    for process, ordered in _ordered_steps(session, org_id):
        if not ordered:
            continue
        last = ordered[-1]
        for index, output in enumerate(last.outputs or []):
            if not isinstance(output, dict) or not (output.get("name") or "").strip():
                continue
            entries.append(
                {
                    "process_id": process.id,
                    "output_index": index,
                    "output_id": output.get("id"),
                    "workflow": process.name,
                    "step": last.name,
                    "name": output["name"].strip(),
                    "unit": (output.get("unit") or "units").strip(),
                }
            )
    return entries


def _uuid(value) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def workflow_outputs(session, org_id: UUID) -> dict:
    """Final outputs, one per workflow output (never merged by name), and intermediate outputs.

    A final output carries its ``source_output_id`` (None for a recipe saved before outputs had
    ids). Intermediate outputs only suggest names for work in progress, so they stay by name.
    """
    finals, intermediates, seen_final, seen_mid = [], [], set(), set()
    workflow_count = 0
    for process, ordered in _ordered_steps(session, org_id):
        workflow_count += 1
        for index, step in enumerate(ordered):
            last = index == len(ordered) - 1
            for output in step.outputs or []:
                if not isinstance(output, dict) or not (output.get("name") or "").strip():
                    continue
                name = output["name"].strip()
                entry = {"name": name, "unit": (output.get("unit") or "units").strip(), "workflow": process.name}
                entry["counted"] = is_count_unit(entry["unit"])
                if last:
                    output_id = _uuid(output.get("id"))
                    key = str(output_id) if output_id else f"name:{process.id}:{name.casefold()}"
                    if key not in seen_final:
                        seen_final.add(key)
                        finals.append({**entry, "source_output_id": str(output_id) if output_id else None})
                elif name.casefold() not in seen_mid:
                    seen_mid.add(name.casefold())
                    intermediates.append(entry)
    return {"final_outputs": finals, "intermediate_outputs": intermediates, "workflow_count": workflow_count}


def _opening_items(session, org_id: UUID, labels: dict[str, str]) -> list[dict]:
    rows = (
        session.query(InventoryItem)
        .filter(InventoryItem.org_id == org_id, InventoryItem.extra_data.contains({"opening_stock": True}))
        .order_by(InventoryItem.name.asc(), InventoryItem.created_at.asc())
        .all()
    )
    return [
        {
            "id": str(r.id),
            "name": r.name,
            "quantity": f"{Decimal(str(r.quantity)).normalize():f}",
            "unit": r.unit,
            "inventory_type": r.inventory_type,
            "batch_id": r.supplier_batch_number,
            "abv_percent": (r.extra_data or {}).get("abv_percent"),
            "bottled_on": (r.extra_data or {}).get("bottled_on"),
            # Finished goods with no product identity can't be sold until the owner picks one.
            "needs_product": r.inventory_type == InventoryType.FINAL_PRODUCT.value and r.source_output_id is None,
            "product_label": labels.get(str(r.source_output_id)) if r.source_output_id else None,
        }
        for r in rows
    ]


def go_live_status(session, org_id: UUID) -> dict:
    org = session.get(Organisation, org_id)
    outputs = workflow_outputs(session, org_id)
    raw_count = (
        session.query(InventoryItem)
        .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value)
        .count()
    )
    products = product_outputs(session, org_id)
    labels = {p["source_output_id"]: p["label"] for p in products}
    for entry in outputs["final_outputs"]:
        entry["label"] = labels.get(entry["source_output_id"]) or entry["name"]
    return {
        "go_live_date": org.go_live_date.isoformat() if org and org.go_live_date else None,
        **outputs,
        "raw_material_count": raw_count,
        "opening_items": _opening_items(session, org_id, labels),
        # What a row waiting for its product can be: ids for the API, labels for people.
        "products": [{"source_output_id": p["source_output_id"], "label": p["label"]} for p in products],
    }


def _opening_output(session, org_id: UUID, row: OpeningStockRow, index: int) -> UUID | None:
    """The product identity a finished row is counted against, or None to wait for review.

    The page sends the id of the "Workflow – Output" the row is for. A row with none is never
    matched by its name: it is recorded, and waits on this page for the owner to pick one.
    """
    if row.inventory_type != "final_product":
        return None
    if row.source_output_id is None:
        if row.library:
            raise InvalidInputError(
                {f"items.{index}.source_output_id": f"Row {index + 1}: say whose library stock it is."}
            )
        return None
    if not is_product_output(session, org_id, row.source_output_id):
        raise InvalidInputError({f"items.{index}.source_output_id": f"Row {index + 1}: pick one of your products."})
    return library_output_id(row.source_output_id) if row.library else row.source_output_id


def _opening_row_values(row: OpeningStockRow, index: int, known_finals: dict) -> dict:
    unit = row.unit or known_finals.get(row.name.casefold(), {}).get("unit")
    if not unit:
        raise InvalidInputError({f"items.{index}.unit": f"Row {index + 1}: unit is required."})
    if whole_count_error(row.quantity, unit):
        raise InvalidInputError({f"items.{index}.quantity": f"Row {index + 1}: Enter a quantity in whole numbers."})
    return {
        "name": row.name,
        "unit": unit,
        "quantity": row.quantity,
        "inventory_type": _OPENING_TYPES[row.inventory_type],
        "batch_id": row.batch_id or None,
        "abv_percent": f"{row.abv_percent.normalize():f}" if isinstance(row.abv_percent, Decimal) else None,
        "bottled_on": row.bottled_on.isoformat() if row.bottled_on else None,
    }


def register_routes(bp):
    @bp.route("/core/go-live", methods=["GET"])
    @requires_auth
    def go_live_page():
        return render_template("go_live/go_live.html", active_page="core")

    @bp.route("/api/core/go-live", methods=["GET"])
    @requires_auth
    def get_go_live():
        return jsonify(go_live_status(db_session, _org_id())), 200

    @bp.route("/api/core/go-live", methods=["PUT"])
    @requires_auth
    def set_go_live_date():
        try:
            go_live = read_json(GoLiveDateInput).go_live_date
        except InvalidInputError as exc:
            return exc.response()
        org = db_session.get(Organisation, _org_id())
        before = org.go_live_date.isoformat() if org.go_live_date else None
        org.go_live_date = go_live
        # Which sales need a batch match starts at this date, and no event is written for it.
        from app.features.compliance_checks.system_findings_cache import invalidate

        invalidate(db_session, org.id)
        db_session.commit()
        log_action(
            "set_go_live_date",
            "organisation",
            org.id,
            {"before": before, "after": go_live.isoformat()},
            org.id,
            g.current_user.id,
        )
        return jsonify(go_live_status(db_session, org.id)), 200

    @bp.route("/api/core/opening-stock", methods=["POST"])
    @requires_auth
    def create_opening_stock():
        """Record what's on hand at go-live. All rows or none."""
        org_id = _org_id()
        org = db_session.get(Organisation, org_id)
        if org is None or org.go_live_date is None:
            return jsonify({"error": "Set your go-live date first."}), 409
        try:
            rows = read_json(OpeningStockInput).items
            finals = workflow_outputs(db_session, org_id)["final_outputs"]
            # Only a unit fallback for a row that names no unit; identity is resolved below.
            known = {o["name"].casefold(): o for o in finals}
            parsed = [
                {
                    **_opening_row_values(row, i, known),
                    "source_output_id": _opening_output(db_session, org_id, row, i),
                }
                for i, row in enumerate(rows)
            ]
        except InvalidInputError as exc:
            return exc.response()
        repo = InventoryRepository(db_session)
        created = []
        try:
            for row in parsed:
                extra = {"opening_stock": True, "opening_as_of": org.go_live_date.isoformat()}
                if row["abv_percent"] is not None:
                    extra["abv_percent"] = row["abv_percent"]
                if row["bottled_on"]:
                    extra["bottled_on"] = row["bottled_on"]
                item = repo.create_inventory_item(
                    org_id=org_id,
                    name=row["name"],
                    quantity=row["quantity"],
                    unit=row["unit"],
                    inventory_type=row["inventory_type"],
                    supplier_batch_number=row["batch_id"],
                    purchase_date=date.fromisoformat(row["bottled_on"]) if row["bottled_on"] else org.go_live_date,
                    extra_data=extra,
                    source_output_id=row["source_output_id"],
                    commit=False,
                    write_reason=InventoryQuantityWriteReason.OPENING_BALANCE,
                    site_id=getattr(g, "validated_site_id", None),
                )
                created.append(item)
            db_session.commit()
        except ValueError as exc:
            db_session.rollback()
            return jsonify({"error": str(exc)}), 400
        except Exception:
            db_session.rollback()
            logger.exception("opening_stock_failed", org_id=str(org_id))
            return jsonify({"error": "Failed to record opening stock"}), 500

        log_action("opening_stock", "organisation", org_id, {"rows": len(created)}, org_id, g.current_user.id)
        waiting = sum(
            1
            for item in created
            if item.inventory_type == InventoryType.FINAL_PRODUCT.value and not item.source_output_id
        )
        return jsonify({"created": len(created), "needs_product": waiting, **go_live_status(db_session, org_id)}), 201

    @bp.route("/api/core/opening-stock/<uuid:item_id>/product", methods=["PUT"])
    @requires_auth
    def set_opening_stock_product(item_id):
        """Say which product an opening-stock line is, so it can be sold.

        For a finished line recorded without a product identity (its name matched no product, or
        more than one). Takes the workflow output's id; the page offers the products by label.
        """
        org_id = _org_id()
        try:
            output_id = read_json(OpeningProductInput).source_output_id
        except InvalidInputError as exc:
            return exc.response()
        item = (
            db_session.query(InventoryItem)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.id == item_id,
                InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
                InventoryItem.extra_data.contains({"opening_stock": True}),
            )
            .first()
        )
        if item is None:
            return jsonify({"error": "Opening stock line not found"}), 404
        if item.source_output_id is not None:
            return jsonify({"error": "This line already says which product it is."}), 409
        if not is_product_output(db_session, org_id, output_id):
            return jsonify({"error": "Pick one of your products."}), 400
        item.source_output_id = output_id
        db_session.commit()
        log_action(
            "opening_stock_product",
            "inventory_item",
            item.id,
            {"source_output_id": str(output_id)},
            org_id,
            g.current_user.id,
        )
        return jsonify(go_live_status(db_session, org_id)), 200


# Its own blueprint so backend.py doesn't grow.
go_live_bp = Blueprint("go_live", __name__, template_folder="../frontend")
register_routes(go_live_bp)
