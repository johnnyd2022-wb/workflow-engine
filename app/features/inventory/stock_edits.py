"""A quantity a person typed on a page is only saved over the quantity that page showed them."""

from __future__ import annotations

from decimal import Decimal

from app.core.db.models.inventory_item import InventoryItem
from app.core.utils.inventory_quantity import quantity_to_api_str


def moved_since_opened(item: InventoryItem, typed: Decimal, seen: Decimal | None) -> dict | None:
    """Why ``typed`` can't replace the lot's quantity, or None when it can. The lot must be locked.

    ``seen`` is what the page showed. A page from before it was sent can't say, so its quantity is
    only accepted when it changes nothing.
    """
    now = Decimal(str(item.quantity))
    if now == (typed if seen is None else seen):
        return None
    has, new = f"{quantity_to_api_str(now)} {item.unit}", quantity_to_api_str(typed)
    if seen is None:
        message = f"This has {has} now, and this page would set it to {new}. Nothing was saved. Reload the page first."
    else:
        message = f"This had {quantity_to_api_str(seen)} when you opened it and has {has} now. Nothing was saved yet."
    return {"error": message, "code": "quantity_changed", "quantity": quantity_to_api_str(now), "unit": item.unit}
