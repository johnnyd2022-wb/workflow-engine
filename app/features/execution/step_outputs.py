"""Rules applied to a completed step's outputs before they become stock (execution slice).

Plan item 1.2: counted goods (bottles, cans, kegs, cases...) are recorded in whole
numbers. When a run doesn't divide into whole units, the remainder is recorded as
**Library stock** for that product, in mL, with the same lineage as the batch, instead of
as a fraction of a bottle. Library stock can then be mapped to a Xero item and sold,
used in a later batch, or written off.

Kept out of backend.py (which must not grow; see scripts/check_backend_size.py).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from uuid import UUID

from app.core.domain.library_stock import library_output_id
from app.core.utils.unit_conversion import is_count_unit, whole_count_error

DEFAULT_LIBRARY_STOCK_NAME = "Library stock"
LIBRARY_STOCK_UNIT = "ml"


def library_stock_name(product_name: str, process_settings: dict | None) -> str:
    """ "<product> - Library stock", where the category name is a per-workflow setting."""
    category = (process_settings or {}).get("library_stock_name") or DEFAULT_LIBRARY_STOCK_NAME
    return f"{product_name} - {str(category).strip() or DEFAULT_LIBRARY_STOCK_NAME}"


def parse_output_batch_number(output: dict, output_name: str, extra_data: dict, warnings: list[str]) -> None:
    """Optional: tag this specific output with a lot/label-batch number (e.g. a physical
    run of 500 pre-printed labels). Purely descriptive metadata -- unlike
    supplier_batch_number, this is not unique per (org, name): several outputs across
    different steps/executions can and do share one batch number when a single physical
    batch spans multiple production runs."""
    batch_number_raw = output.get("batch_number")
    if batch_number_raw is None:
        return
    try:
        extra_data["batch_number"] = int(batch_number_raw)
    except (TypeError, ValueError):
        warnings.append(f"Output '{output_name}': ignoring non-integer batch_number {batch_number_raw!r}.")


def _library_remainder(output: dict) -> Decimal | None:
    raw = output.get("library_remainder_ml")
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("NaN")
    return value


def output_labels(output_creations: list[dict]) -> list[str]:
    """How each output is named in a message: its name, with "(2 of 2)" when a step has two
    outputs of that name, so a person can tell them apart. Display only, never a key."""
    names = [str(creation.get("name") or "Unknown") for creation in output_creations]
    totals: dict[str, int] = {}
    for name in names:
        totals[name] = totals.get(name, 0) + 1
    seen: dict[str, int] = {}
    labels = []
    for name in names:
        seen[name] = seen.get(name, 0) + 1
        labels.append(f"{name} ({seen[name]} of {totals[name]})" if totals[name] > 1 else name)
    return labels


def resolve_recorded_output(output: dict, declared: list) -> tuple[dict | None, UUID | None, str | None]:
    """Resolve against this step, with AC52 compatibility for clients omitting the ID."""
    definitions = [definition for definition in declared if isinstance(definition, dict)]
    sent = output.get("output_id")
    if sent not in (None, ""):
        try:
            output_id = UUID(str(sent))
        except (ValueError, TypeError):
            output_id = None
        if output_id is not None:
            for definition in definitions:
                if str(definition.get("id")).lower() == str(output_id):
                    return definition, output_id, None
        return None, None, f"Output '{output.get('name')}' names an output this step doesn't have"

    # Current clients send null for an unkeyed row.
    if "output_id" in output and sent is None:
        return None, None, None

    # Older clients sent only a name. Count all declarations before using any settings.
    name = str(output.get("name") or "").strip()
    matches = [definition for definition in definitions if str(definition.get("name") or "").strip() == name]
    if not name or len(matches) != 1:
        return None, None, None
    definition = matches[0]
    if not definition.get("id"):
        return definition, None, None
    try:
        return definition, UUID(str(definition["id"])), None
    except (ValueError, TypeError):
        return None, None, None


def apply_whole_unit_rules(output_creations: list[dict], process_settings: dict | None = None) -> list[str]:
    """Check counted outputs are whole and add Library stock lines for any remainder.

    Each creation carries its own row's ``library_remainder_ml`` (popped here, never stored), so a
    remainder belongs to the output it was typed against: two outputs of one name each keep their
    own (wb NAMEID-STEP-OUTPUTS). The Library stock's product identity is derived from that
    output's id; an output with no id (legacy) gives Library stock with no product id, unmatched,
    rather than one borrowed from another output.

    Mutates ``output_creations`` (appends Library stock creations) and returns the
    validation errors, which block the step like any other output error.
    """
    errors: list[str] = []
    remainders = [creation.pop("library_remainder_ml", None) for creation in output_creations]
    labels = output_labels(output_creations)

    library_lines = []
    for creation, raw_remainder, label in zip(output_creations, remainders, labels):
        name = creation.get("name", "Unknown")
        unit = creation.get("unit") or "units"
        quantity = creation.get("quantity_decimal")
        if quantity is None:
            try:
                quantity = Decimal(str(creation.get("quantity")))
            except (InvalidOperation, ValueError, TypeError):
                continue
        message = whole_count_error(quantity, unit, what=f"Output '{label}'")
        if message:
            errors.append(message + " Record the full ones and put the rest in Library stock (mL).")
            continue

        remainder = _library_remainder({"library_remainder_ml": raw_remainder})
        if remainder is None:
            continue
        if not remainder.is_finite() or remainder < 0:
            errors.append(f"Output '{label}': Library stock must be a number of mL, 0 or more.")
            continue
        if remainder == 0:
            continue
        if not is_count_unit(unit):
            errors.append(f"Output '{label}': Library stock is only for counted outputs such as bottles.")
            continue
        extra = dict(creation.get("extra_data") or {})
        # Same batch lineage (source execution/step, label run) as the bottles it came from.
        extra.update({"library_stock": True, "library_stock_of": name})
        library_lines.append(
            {
                **creation,
                "name": library_stock_name(name, process_settings),
                "quantity": str(remainder),
                "quantity_decimal": remainder,
                "unit": LIBRARY_STOCK_UNIT,
                "extra_data": extra,
                # Library stock is new stock, never reconciled against an untracked item.
                "untracked_item_id": None,
                # Its own product, by identity: sold through its own mapping, never drained by a
                # bottle sale (wb NAMEID-FIFO). Not a declared output, so it still takes no share
                # of the batch cost (live-cogs A9: the cost engine excludes library stock).
                "source_output_id": library_output_id(creation.get("source_output_id")),
            }
        )
    output_creations.extend(library_lines)
    return errors
