"""Routes for inventory upload: config/units, CSV validate/commit, barcode decode.

Design (no float, single unit path; DB stores NUMERIC(18,4)):
- Quantity: validated with Decimal; coerced to storage quantize on write (no str(float(...))).
- Unit: single gate _unit_to_canonical(); no separate allowed-unit predicate.
- Validation: _validate_row() used for both preview and commit; returns (status, message, canonical_unit, quantity_str_for_storage).
"""

import csv
import io
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from flask import Response, g, jsonify, request
from pydantic import Field, StringConstraints, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from app.core.backend.idempotency import idempotent_write
from app.core.db import db_session
from app.core.db.models.inventory_item import InventoryType
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.security.permissions import requires_auth
from app.core.utils.inventory_quantity import quantity_to_api_str
from app.core.utils.packs import PACK_KEY, clean_pack, describe_pack, lot_pack
from app.core.utils.unit_conversion import CONVERSION_FACTORS, UNIT_DISPLAY_LABELS
from app.features.inventory.inventory_payloads import PositiveQuantity
from app.observability import get_logger, start_span
from app.utils.request_validation import InvalidInputError, JsonInput, read_json

logger = get_logger(__name__)

# Max CSV file size (2MB)
CSV_MAX_BYTES = 2 * 1024 * 1024
# Max rows per CSV (validation and commit)
CSV_MAX_ROWS = 500
_POSITIVE_QUANTITY = TypeAdapter(PositiveQuantity)


class InventoryCsvRow(JsonInput):
    row_index: Annotated[int, Field(ge=2, le=CSV_MAX_ROWS + 1)] | None = None
    name: Annotated[str, StringConstraints(max_length=255)] | None = None
    quantity: Annotated[str, StringConstraints(max_length=128)] | Decimal | None = None
    unit: Annotated[str, StringConstraints(max_length=50)] | None = None
    supplier: Annotated[str, StringConstraints(max_length=255)] | None = None
    purchase_date: Annotated[str, StringConstraints(max_length=40)] | None = None
    batch_number: Annotated[str, StringConstraints(max_length=255)] | None = None
    expiry_date: Annotated[str, StringConstraints(max_length=40)] | None = None
    site: Annotated[str, StringConstraints(max_length=120)] | None = None
    total_paid: Annotated[str, StringConstraints(max_length=128)] | Decimal | None = None
    pack: Annotated[str, StringConstraints(max_length=60)] | None = None


class CommitInventoryCsv(JsonInput):
    rows: Annotated[list[InventoryCsvRow], Field(max_length=CSV_MAX_ROWS)]
    site_id: UUID | None = None
    paid_for_choice_id: UUID | None = None  # who paid, for every row of the file


def _allowed_units_list():
    """Return list of { value, label } for dropdown from unit_conversion (single source of truth)."""
    # Prefer display form for common units (L, mL)
    display_prefer = {"l": "L", "ml": "mL"}
    out = []
    for key in sorted(CONVERSION_FACTORS.keys()):
        value = display_prefer.get(key, key)
        label = UNIT_DISPLAY_LABELS.get(key, value)
        out.append({"value": value, "label": label})
    return out


def _normalize_unit(u: str) -> str:
    if not u:
        return ""
    return (u or "").strip().lower()


def _unit_to_canonical(unit: str) -> str | None:
    """Single authoritative unit validator: raw unit → normalize → canonical mapping or None (reject)."""
    u = _normalize_unit(unit)
    if not u or u not in CONVERSION_FACTORS:
        if unit and unit.strip() in ("L", "mL"):
            return unit.strip()
        return None
    display_prefer = {"l": "L", "ml": "mL"}
    return display_prefer.get(u, u)


def _parse_quantity(qty_str: str) -> tuple[str | None, str | None]:
    """Return (error, original quantity text) after applying the manual lot constraints."""
    value = (qty_str or "").strip()
    if not value:
        return "Quantity is required", None
    try:
        _POSITIVE_QUANTITY.validate_python(value, strict=False)
    except ValidationError as exc:
        kind = exc.errors(include_input=False, include_context=False, include_url=False)[0]["type"]
        if kind == "decimal_max_places":
            return "Quantity must have at most 4 decimal places", None
        if kind in {"decimal_max_digits", "decimal_whole_digits"}:
            return "Quantity is too large", None
        return "Invalid quantity (must be a positive number)", None
    return None, value


def _validate_row(name: str, qty_str: str, unit_raw: str) -> tuple[str, str, str | None, str | None]:
    """Shared validation for preview and commit. Returns (status, message, canonical_unit, quantity_str_for_storage)."""
    if not name:
        return "error", "Item name is required", None, None
    error, quantity_str = _parse_quantity(qty_str)
    if error:
        return "error", error, None, None
    if not (unit_raw or "").strip():
        return "error", "Unit is required", None, None
    canonical_unit = _unit_to_canonical(unit_raw)
    if canonical_unit is None:
        return "error", "Unit not allowed", None, None
    return "ok", "", canonical_unit, quantity_str


def _parse_date(s):
    if s is None:
        return None
    s = str(s).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _sanitize(s: str, max_len: int = 500) -> str:
    if s is None:
        return ""
    s = str(s).strip()
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return s[:max_len] if len(s) > max_len else s


def _cost_allowed(org_id) -> bool:
    from app.features.costing.service import may_enter_cost

    return may_enter_cost(db_session, getattr(g, "current_user", None), org_id)


_THOUSANDS_SPACED = re.compile(r"^-?\d{1,3}( \d{3})+(\.\d+)?$")
_THOUSANDS = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")


def _clean_money(raw: str | None) -> str | None:
    """A spreadsheet's money as typed: "$1,234.50", "NZ$ 80" or "1 234.50" become plain numbers,
    the way the Add Inventory field reads them. Anything else is left for the check to judge."""
    if raw is None:
        return None
    text = str(raw).strip()
    for prefix in ("NZ$", "nz$", "NZD", "nzd", "$"):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    grouped = text.replace("\u00a0", " ")
    if _THOUSANDS_SPACED.match(grouped):  # "1 234.50": spaces only where thousands are grouped
        text = grouped.replace(" ", "")
    elif _THOUSANDS.match(text):
        text = text.replace(",", "")
    return text or None


def _check_pack(raw: str | None, status: str = "ok", message: str | None = None) -> tuple[str, str | None]:
    """A "Pack size" cell ("24 x 200 mL") must read as a pack; blank is fine."""
    try:
        clean_pack(raw)
    except ValueError as error:
        return "error", str(error)
    return status, message


def _check_total_paid(raw: str) -> tuple[str, str | None]:
    """A row's Total Paid, judged like the Add Inventory field: money, 0 or more, 4 dp."""
    from app.features.costing.service import CostingError, parse_amount

    try:
        parse_amount(raw, "Total paid", allow_zero=True)
    except CostingError as error:
        return "error", str(error)
    return "ok", None


def _parse_upload(org_id):
    """Read and validate an uploaded CSV (multipart 'file' or raw body).

    Returns a (response, status) tuple on a file-level error, else a dict with rows,
    validation, truncated, fieldnames and raw_rows (the file's own cells, for the error report).
    """
    files = request.files.getlist("file")
    if len(files) > 1 or set(request.files) - {"file"}:
        return InvalidInputError({"file": "Choose one CSV file."}).response()
    file = files[0] if files else None
    if file is not None and not (file.filename or "").lower().endswith(".csv"):
        return InvalidInputError({"file": "Choose a file with the .csv extension."}).response()
    # Read the raw body as BYTES, not text. `get_data(as_text=True)` decodes with
    # errors="replace", so invalid UTF-8 arrived as U+FFFD instead of being
    # rejected — the multipart branch below returns 400 for exactly that input.
    # On a traceability product, silently mangling an item name is worse than
    # refusing the upload.
    raw = request.get_data() if not file else None
    if file:
        content = file.read(CSV_MAX_BYTES + 1)
        if len(content) > CSV_MAX_BYTES:
            return jsonify({"error": "File too large. Maximum size is 2MB."}), 400
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify({"error": "File must be UTF-8 encoded."}), 400
    elif raw is not None:
        # The raw-body branch used to inherit only Flask's global MAX_CONTENT_LENGTH,
        # which is sized for evidence uploads (~10MB) — five times this endpoint's own
        # documented 2MB limit, and a number that moves whenever evidence config does.
        # Enforce the CSV limit here so both branches honour the same contract.
        if len(raw) > CSV_MAX_BYTES:
            return jsonify({"error": "File too large. Maximum size is 2MB."}), 400
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify({"error": "File must be UTF-8 encoded."}), 400
    else:
        return jsonify({"error": "Provide 'file' (multipart) or request body as CSV text."}), 400

    if "\x00" in text:
        return InvalidInputError({"file": "The CSV must contain text."}).response()
    try:
        return _parse_csv_rows(org_id, csv.DictReader(io.StringIO(text)))
    except csv.Error:
        return InvalidInputError({"file": "The CSV contains an invalid or oversized cell."}).response()


def _parse_csv_rows(org_id, reader):
    # Normalize headers: strip and case-insensitive match
    required = {"item name": "name", "quantity": "qty", "unit": "unit"}
    optional = {
        "total paid": "total_paid",
        "pack size": "pack",
        "pack": "pack",
        "supplier name": "supplier",
        "purchase date": "purchase_date",
        "batch number": "batch_number",
        "expiry date": "expiry_date",
        "site": "site",
    }
    col_map = {}
    for h in reader.fieldnames or []:
        key = (h or "").strip().lower()
        if key in required:
            col_map[required[key]] = h
        elif key in optional:
            col_map[optional[key]] = h

    missing = [k for k in required if required[k] not in col_map]
    if missing:
        return jsonify({"error": f"Missing required columns: {', '.join(missing)}"}), 400

    rows = []
    validation = []
    raw_rows = []
    truncated = False
    # A Site column is judged by its header, not its cells: with multiple sites off, every row
    # of a file that has one is flagged, blank cells included.
    sites_enabled = _sites_on(org_id) if "site" in col_map else None
    cost_allowed = _cost_allowed(org_id) if "total_paid" in col_map else False
    sites_by_name = {}
    for i, row in enumerate(reader):
        if i >= CSV_MAX_ROWS:
            truncated = True
            break
        row_index = i + 2  # 1-based + header
        name = _sanitize(row.get(col_map["name"], ""), 255)
        qty_str = (row.get(col_map["qty"], "") or "").strip()
        unit_raw = (row.get(col_map["unit"], "") or "").strip()
        supplier = _sanitize(row.get(col_map.get("supplier") or "", ""), 255) or None
        purchase_date = _parse_date(row.get(col_map.get("purchase_date") or ""))
        batch_number = _sanitize(row.get(col_map.get("batch_number") or "", ""), 255) or None
        expiry_date = _parse_date(row.get(col_map.get("expiry_date") or ""))
        site = _sanitize(row.get(col_map.get("site") or "", ""), 120) or None
        total_paid = _clean_money(row.get(col_map.get("total_paid") or "", "") or "")
        pack_raw = _sanitize(row.get(col_map.get("pack") or "", ""), 60) or None

        status, message, canonical_unit, quantity_str_for_storage = _validate_row(name, qty_str, unit_raw)
        if status == "ok" and total_paid is not None and cost_allowed:
            status, message = _check_total_paid(total_paid)
        if status == "ok":
            status, message = _check_pack(pack_raw, status, message)
        unit = canonical_unit if canonical_unit else unit_raw
        if status == "ok" and sites_enabled is False:
            status, message = "error", "Remove the Site column: multiple sites are off"
        elif status == "ok" and site:
            # The same check csv-commit makes, so a bad site name shows in the preview, not after.
            key = site.lower()
            if key not in sites_by_name:
                from app.features.sites.service import site_named

                sites_by_name[key] = site_named(db_session, org_id, site)
            if sites_by_name[key] is None:
                status, message = "error", f"No active site called {site}"
        raw_rows.append(row)

        validation.append({"row_index": row_index, "status": status, "message": message})
        rows.append(
            {
                "row_index": row_index,
                "name": name,
                "quantity": quantity_str_for_storage or qty_str,
                "unit": unit,
                "supplier": supplier,
                "purchase_date": purchase_date.isoformat() if purchase_date else None,
                "batch_number": batch_number,
                "expiry_date": expiry_date.isoformat() if expiry_date else None,
                "site": site,
                "total_paid": total_paid if cost_allowed else None,
                "pack": pack_raw,
            }
        )

    return {
        "total_paid_ignored": bool("total_paid" in col_map and not cost_allowed),
        "rows": rows,
        "validation": validation,
        "truncated": truncated,
        "fieldnames": [h for h in (reader.fieldnames or []) if h is not None],
        "raw_rows": raw_rows,
    }


# Template columns, in order. The validator's own column names, so the template can't drift.
TEMPLATE_COLUMNS = [
    "Item Name",
    "Quantity",
    "Total Paid",
    "Unit",
    "Supplier Name",
    "Purchase Date",
    "Batch Number",
    "Expiry Date",
]
SITE_COLUMN = "Site"
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value) -> str:
    """A cell that a spreadsheet will show as text, never run as a formula (CSV injection)."""
    s = "" if value is None else str(value)
    return "'" + s if s.startswith(_FORMULA_PREFIXES) else s


def _csv_response(rows: list[list], filename: str) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    for row in rows:
        writer.writerow([_csv_cell(c) for c in row])
    # BOM so Excel opens UTF-8 (macrons in item names) correctly; csv-validate strips it.
    resp = Response("\ufeff" + buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _sites_on(org_id) -> bool:
    from app.core.db.models.organisation import Organisation
    from app.core.db.site_entitlement import sites_on

    org = db_session.get(Organisation, org_id)
    return bool(org) and sites_on(db_session, org_id, org.multiple_sites_enabled)


def register_routes(bp):
    @bp.route("/api/core/inventory/barcode/<path:code>", methods=["GET"])
    @requires_auth
    def barcode_lookup(code):
        """Look up product-level data by barcode. Returns exists and canonical name/unit/supplier for prefilling."""
        with start_span("inventory.barcode_lookup", attributes={"org_id": str(UUID(g.org_id))}):
            if not code or not (code.strip()):
                return jsonify({"exists": False}), 200
            org_id = UUID(g.org_id)
            repo = InventoryRepository(db_session)
            existing = repo.find_by_barcode(org_id, code.strip())
            if not existing:
                return jsonify({"exists": False}), 200
            return jsonify(
                {
                    "exists": True,
                    "product": {
                        "name": existing.name,
                        "unit": existing.unit,
                        "supplier": existing.supplier or "",
                        "quantity": quantity_to_api_str(existing.quantity),
                        "pack": describe_pack(lot_pack(existing)),
                    },
                }
            ), 200

    @bp.route("/api/core/config/units", methods=["GET"])
    @requires_auth
    def get_allowed_units():
        """Return allowed units for inventory (for dropdowns)."""
        return jsonify({"units": _allowed_units_list()})

    @bp.route("/api/core/inventory/csv-validate", methods=["POST"])
    @requires_auth
    def csv_validate():
        """Parse and validate CSV; return rows and per-row validation. No commit.

        Validation checks:
        - File: max 2MB, UTF-8 encoding.
        - Required columns: Item Name, Quantity, Unit (case-insensitive headers).
        - Item Name: required, sanitized (control chars removed), max 255 chars.
        - Quantity: required, must be numeric, must be > 0.
        - Unit: required, must be in allowed list (see unit_conversion.CONVERSION_FACTORS).
        - Optional columns: Supplier Name, Purchase Date, Batch Number, Expiry Date, Site (with
          multiple sites on: an active site's name, overriding the site chosen for the file).
        - Dates: parsed as YYYY-MM-DD, DD/MM/YYYY, or MM/DD/YYYY; invalid dates left empty.
        - On commit (csv_commit): same checks re-applied; duplicate batch (same org + name + batch number)
          skips that row; other rows still commit (see csv_commit).
        """
        with start_span(
            "inventory.csv_validate",
            attributes={"org_id": str(UUID(g.org_id)), "max_rows": CSV_MAX_ROWS},
        ):
            parsed = _parse_upload(UUID(g.org_id))
            if isinstance(parsed, tuple):
                return parsed
            rows, validation, truncated = parsed["rows"], parsed["validation"], parsed["truncated"]
            problems = sum(1 for v in validation if v["status"] != "ok")

            return jsonify(
                {
                    "rows": rows,
                    "validation": validation,
                    "allowed_units": _allowed_units_list(),
                    "validated_count": len(rows),
                    "truncated": truncated,
                    "max_rows_allowed": CSV_MAX_ROWS,
                    "summary": {"rows": len(rows), "ready": len(rows) - problems, "problems": problems},
                    "total_paid_ignored": parsed["total_paid_ignored"],
                }
            )

    @bp.route("/api/core/inventory/csv-template", methods=["GET"])
    @requires_auth
    def csv_template():
        """The CSV template: the columns csv-validate reads, plus Site when multiple sites are on."""
        org_id = UUID(g.org_id)
        header, example = (
            list(TEMPLATE_COLUMNS),
            ["Example Item", "10", "45.00", "kg", "ACME Ltd", "2024-01-15", "BATCH-001", "2025-12-31"],
        )
        if not _cost_allowed(org_id):  # Total Paid only for people who may enter cost
            at = header.index("Total Paid")
            del header[at], example[at]
        if _sites_on(org_id):
            from app.core.db.models.site import Site

            header.append(SITE_COLUMN)
            default = (
                db_session.query(Site)
                .filter(Site.org_id == org_id, Site.is_active.is_(True))
                .order_by(Site.is_default.desc(), Site.name)
                .first()
            )
            example.append(default.name if default else "")
        return _csv_response([header, example], "inventory_template.csv")

    @bp.route("/api/core/inventory/csv-error-report", methods=["POST"])
    @requires_auth
    def csv_error_report():
        """The rows csv-validate would flag, as a CSV: Row, Problem, then the file's own columns.

        Same input and limits as csv-validate. Fix the rows in the report and upload it again
        (its Row and Problem columns are ignored on upload).
        """
        with start_span("inventory.csv_error_report", attributes={"org_id": str(UUID(g.org_id))}):
            parsed = _parse_upload(UUID(g.org_id))
            if isinstance(parsed, tuple):
                return parsed
            header = parsed["fieldnames"]
            out = [["Row", "Problem", *header]]
            for raw, v in zip(parsed["raw_rows"], parsed["validation"], strict=True):
                if v["status"] != "ok":
                    out.append([v["row_index"], v["message"], *(raw.get(h, "") for h in header)])
            return _csv_response(out, "inventory_import_problems.csv")

    def _row_site(org_id, site_name):
        """A row's "site" column, when multiple sites are on; None if no active site has that name."""
        from app.core.db.models.organisation import Organisation
        from app.core.db.site_entitlement import sites_on
        from app.features.sites.service import site_named

        org = db_session.get(Organisation, org_id)
        if org is None or not sites_on(db_session, org_id, org.multiple_sites_enabled):
            return None
        site = site_named(db_session, org_id, site_name)
        return site.id if site is not None else None

    @bp.route("/api/core/inventory/csv-commit", methods=["POST"])
    @requires_auth
    @idempotent_write("inventory_csv_commit")  # a lost reply replays; re-sending can't add the file twice
    def csv_commit():
        """Commit validated CSV rows as inventory items. Re-validates on backend.

        Duplicate (org + item name + batch number) rows are skipped with an error entry; other rows still commit.
        """
        org_id = UUID(g.org_id)
        try:
            payload = read_json(CommitInventoryCsv)
            rows = payload.model_dump(mode="json")["rows"]
        except InvalidInputError as exc:
            return exc.response()
        with start_span("inventory.csv_commit", attributes={"org_id": str(org_id), "max_rows": CSV_MAX_ROWS}):
            repo = InventoryRepository(db_session)
            errors = []
            # Phase 1: validate all rows with shared logic; do not create yet
            validated = []
            # One site for the file (checked like any other site hint), or a "site" column per row.
            file_site = getattr(g, "validated_site_id", None)
            sites_by_name = {}
            cost_allowed = _cost_allowed(org_id)
            for r in rows:
                name = _sanitize(r.get("name"), 255)
                qty_str = (r.get("quantity") or "").strip()
                unit_raw = (r.get("unit") or "").strip()
                status, message, canonical_unit, quantity_str_for_storage = _validate_row(name, qty_str, unit_raw)
                site_id = file_site
                site_name = _sanitize(r.get("site"), 120)
                if status == "ok" and site_name:
                    key = site_name.lower()
                    if key not in sites_by_name:
                        sites_by_name[key] = _row_site(org_id, site_name)
                    site_id = sites_by_name[key]
                    if site_id is None:
                        status, message = "error", f"No active site called {site_name}"
                paid_raw = r.get("total_paid")
                paid_raw = _clean_money(paid_raw) if paid_raw not in (None, "") else None
                if status == "ok" and paid_raw is not None and cost_allowed:
                    status, message = _check_total_paid(paid_raw)
                pack_raw = _sanitize(r.get("pack"), 60) or None
                if status == "ok":
                    status, message = _check_pack(pack_raw, status, message)
                if status != "ok":
                    errors.append({"row_index": r.get("row_index"), "error": message or "Validation failed"})
                    continue
                validated.append(
                    {
                        "row": r,
                        "name": name,
                        "quantity_str": quantity_str_for_storage,
                        "canonical_unit": canonical_unit,
                        "site_id": site_id,
                        "total_paid": paid_raw if cost_allowed else None,
                        "pack": clean_pack(pack_raw),
                    }
                )

            if errors:
                return jsonify({"error": "Validation failed.", "created": [], "errors": errors}), 400

            logger.info(
                "CSV commit batch start org_id=%s source=csv_upload rows=%d",
                org_id,
                len(validated),
            )
            created = []
            commit_errors: list[dict] = []
            dup_msg = "Duplicate batch (org + name + batch already exists)"

            from decimal import Decimal

            from app.features.costing.paid_for import PaidFor, settle_receipt
            from app.features.costing.service import created_flow

            paid_for = PaidFor(choice_id=payload.paid_for_choice_id if cost_allowed else None)
            paid_for_problems: list[str] = []
            user_uuid = UUID(str(g.user_id)) if getattr(g, "user_id", None) else None
            try:
                for v in validated:
                    r = v["row"]
                    name = v["name"]
                    purchase_date = _parse_date(r.get("purchase_date") or "")
                    expiry_date = _parse_date(r.get("expiry_date") or "")
                    supplier = _sanitize(r.get("supplier"), 255) or None
                    batch_number = _sanitize(r.get("batch_number"), 255) or None
                    extra_data = {
                        "inventory_audit_history": [
                            {
                                "user_id": str(g.user_id) if getattr(g, "user_id", None) else None,
                                "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "source_method": "csv_upload",
                                "csv_row_index": r.get("row_index"),
                            }
                        ]
                    }
                    if v["pack"]:
                        extra_data[PACK_KEY] = v["pack"]
                    try:
                        with db_session.begin_nested():
                            item = repo.create_inventory_item(
                                org_id=org_id,
                                name=name,
                                quantity=v["quantity_str"],
                                unit=v["canonical_unit"],
                                inventory_type=InventoryType.RAW_MATERIAL.value,
                                supplier=supplier,
                                purchase_date=purchase_date,
                                supplier_batch_number=batch_number,
                                expiry_date=expiry_date,
                                extra_data=extra_data,
                                commit=False,
                                site_id=v["site_id"],
                            )
                    except IntegrityError:
                        commit_errors.append({"row_index": r.get("row_index"), "error": dup_msg})
                        logger.warning(
                            "CSV commit row skipped (duplicate batch) org_id=%s row_index=%s name=%r batch=%r",
                            org_id,
                            r.get("row_index"),
                            name,
                            batch_number,
                        )
                        continue
                    total_paid = None if v["total_paid"] is None else Decimal(v["total_paid"])
                    if total_paid is not None or paid_for:
                        # 8.1e-2: priced in the batch's one transaction; any failure fails the file
                        db_session.flush()
                        receipt = created_flow(db_session, org_id, item.id)
                        paid_for_problems += settle_receipt(
                            db_session, org_id, item, receipt, paid_for, total_paid, user_id=user_uuid
                        )
                    created.append(
                        {
                            "id": str(item.id),
                            "name": item.name,
                            "quantity": quantity_to_api_str(item.quantity),
                            "unit": item.unit,
                            "row_index": r.get("row_index"),
                        }
                    )
            except Exception:
                db_session.rollback()
                logger.exception("CSV commit batch rollback (row write) org_id=%s source=csv_upload", org_id)
                return jsonify({"error": "Commit failed; no rows committed.", "created": [], "errors": []}), 500

            try:
                db_session.commit()
                logger.info(
                    "CSV commit batch success org_id=%s source=csv_upload created=%d skipped=%d",
                    org_id,
                    len(created),
                    len(commit_errors),
                )
            except Exception:
                db_session.rollback()
                logger.exception("CSV commit batch rollback (exception) org_id=%s source=csv_upload", org_id)
                return jsonify({"error": "Commit failed; no rows committed.", "created": [], "errors": []}), 500

            body: dict = {"created": created, "errors": commit_errors}
            if paid_for_problems:
                body["paid_for_problems"] = list(dict.fromkeys(paid_for_problems))
            if commit_errors and not created:
                body["error"] = (
                    "No rows could be added: duplicate batch for each row "
                    "(same organisation, item name, and batch number must be unique when batch is set)."
                )
            elif commit_errors:
                body["error"] = (
                    "Some rows were skipped because that item name and batch number already exist for your organisation."
                )
            return jsonify(body)

    @bp.route("/api/core/inventory/decode-barcode", methods=["POST"])
    @requires_auth
    def decode_barcode():
        """Barcode decoding is done in the browser (BarcodeDetector + ZXing). This endpoint is deprecated."""
        with start_span("inventory.barcode_decode_deprecated", attributes={"org_id": str(UUID(g.org_id))}):
            logger.warning(
                "Deprecated decode-barcode endpoint accessed; client should use scanner UI (user_id=%s)",
                getattr(g, "user_id", None),
            )
            return (
                jsonify(
                    {
                        "error": "Barcode decoding is performed in the browser. Use the scanner UI; no server-side decoding.",
                    }
                ),
                410,
            )
