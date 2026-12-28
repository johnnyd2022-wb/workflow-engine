"""Inventory on-hand quantity: DB type alignment (NUMERIC), API strings, coercion."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

# Matches PostgreSQL inventory_items.quantity NUMERIC(18,4).
# Rounding policy: half-up at four decimal places (same as convert_quantity_decimal after unit conversion).
STORAGE_QUANTIZE_EXP = Decimal("0.0001")


def coerce_stored_quantity(value: object) -> Decimal:
    """Parse API/user input into a Decimal quantized for NUMERIC(18,4)."""
    if value is None:
        return Decimal("0")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        if not d.is_finite():
            raise ValueError("Quantity must be finite")
        # quantize() is inside the try on purpose: a finite but huge value ("1e400") parses
        # cleanly and then raises InvalidOperation here, because rendering it to 4dp needs
        # more significant digits than the default Decimal context allows. Left outside, that
        # surfaces as a generic 500 instead of the 400 a bad client value deserves.
        return d.quantize(STORAGE_QUANTIZE_EXP, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError) as e:
        raise ValueError(f"Invalid quantity: {value!r}") from e


def quantity_to_api_str(value: object | None) -> str:
    """Serialize quantity for JSON APIs (avoid Decimal jsonify issues).

    Contract: values are full-precision Decimals/NUMERIC in memory and in the DB; JSON strings trim
    trailing zeros after fixed-point formatting (e.g. 1.2300 → "1.23", 1.0000 → "1"). Callers must
    not infer storage precision from the number of decimal digits in the string alone.
    """
    if value is None:
        return "0"
    try:
        if isinstance(value, Decimal):
            d = value
        else:
            d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return "0"
    if not d.is_finite():
        return "0"
    s = format(d, "f")
    # Only zeros after a decimal point are padding: the ones in 100 are the number.
    return s.rstrip("0").rstrip(".") if "." in s else s


def assert_movement_unit_matches_item_canonical(movement_unit: str, inventory_item_unit: str) -> None:
    """InventoryMovement.quantity must use the same canonical unit string as inventory_items.unit (normalized)."""
    from app.core.utils.unit_conversion import normalize_unit

    m = normalize_unit(movement_unit or "")
    i = normalize_unit(inventory_item_unit or "")
    if m != i:
        raise ValueError(
            f"Ledger unit must match canonical inventory unit ({inventory_item_unit!r} → {i!r}), got {movement_unit!r}"
        )


def parse_stored_quantity_to_decimal(value: object | None) -> Decimal:
    """Read DB/API value as Decimal (handles Decimal or string legacy)."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")
    return d if d.is_finite() else Decimal("0")
