"""Write only what changed (wb XERO-BG-SYNC, spec .agents/specs/xero_sync.md AC5).

The hourly Xero sync re-reads records that haven't changed (its resume point overlaps the previous run by
a few minutes). Every UPDATE on a be-cache dependency table bumps the org's cache generation at commit,
whatever it wrote, so an upsert must not issue one for a record that is the same as what is stored.
SQLAlchemy already skips a column assigned its current value, but only by Python equality: a Xero float
``0.1`` against a stored ``Decimal('0.1000')``, or a naive datetime against an aware one, would still be
written. ``assign_changed`` compares the way the column stores the value.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import Date, DateTime, Numeric, inspect


def normalise(column_type, value):
    """``value`` as the column would store it, for comparison only."""
    if value is None:
        return None
    if isinstance(column_type, Numeric) and not isinstance(value, bool):
        try:
            number = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, ValueError):
            return value
        scale = getattr(column_type, "scale", None)
        if scale is None:
            return number.normalize()
        # PostgreSQL NUMERIC rounds a half tie away from zero.
        return number.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    if isinstance(column_type, DateTime) and isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(column_type, Date) and isinstance(value, datetime):
        return value.date()
    if isinstance(column_type, Date) and isinstance(value, date):
        return value
    return value


def _column_types(obj) -> dict:
    return {attr.key: attr.columns[0].type for attr in inspect(type(obj)).column_attrs}


def same_value(obj, key: str, value) -> bool:
    column_type = _column_types(obj).get(key)
    return normalise(column_type, getattr(obj, key, None)) == normalise(column_type, value)


def assign_changed(obj, values: dict) -> bool:
    """Set each attribute whose stored value differs from ``values``. True if any did."""
    types = _column_types(obj)
    changed = False
    for key, value in values.items():
        column_type = types.get(key)
        if normalise(column_type, getattr(obj, key, None)) != normalise(column_type, value):
            if isinstance(column_type, (Date, DateTime)):
                value = normalise(column_type, value)
            setattr(obj, key, value)
            changed = True
    return changed


def row_signature(obj, keys) -> tuple:
    """A comparable fingerprint of ``obj``'s ``keys`` as stored."""
    types = _column_types(obj)
    return tuple(_hashable(normalise(types.get(k), getattr(obj, k, None))) for k in keys)


def values_signature(model, values: dict, keys) -> tuple:
    """The same fingerprint for a dict of incoming values for ``model``."""
    types = {attr.key: attr.columns[0].type for attr in inspect(model).column_attrs}
    return tuple(_hashable(normalise(types.get(k), values.get(k))) for k in keys)


def _hashable(value):
    if isinstance(value, dict):
        return tuple(sorted((k, _hashable(v)) for k, v in value.items()))
    if isinstance(value, list | tuple):
        return tuple(_hashable(v) for v in value)
    return value
