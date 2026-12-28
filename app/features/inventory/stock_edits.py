"""A quantity or unit a person typed on a page is only saved over the ones that page showed them."""

from __future__ import annotations

from decimal import Decimal

from app.core.db.models.inventory_item import InventoryItem
from app.core.utils.inventory_quantity import quantity_to_api_str


def moved_since_opened(
    item: InventoryItem,
    *,
    quantity: Decimal | None = None,
    unit: str | None = None,
    quantity_seen: Decimal | None,
    unit_seen: str | None,
) -> dict | None:
    """Why the ``quantity`` or ``unit`` typed can't be saved on the lot, or None when it can. The lot must be locked.

    What the page showed is a number and its unit together: 4 typed beside "5 g" is wrong on a lot that is 5 kg by
    now, and so is "kg" chosen for 5 g when 2 g are left. A page that doesn't say both is only accepted when it
    changes neither.
    """
    now, now_unit = Decimal(str(item.quantity)), (item.unit or "").strip()
    has = f"{quantity_to_api_str(now)} {now_unit}"
    if quantity_seen is None or unit_seen is None:
        if quantity in (None, now) and unit in (None, now_unit):
            return None
        new = " ".join(filter(None, [quantity_to_api_str(now if quantity is None else quantity), unit]))
        message = f"This has {has} now, and this page would set it to {new}. Nothing was saved. Reload the page first."
    else:
        if (quantity_seen, unit_seen) == (now, now_unit):
            return None
        had = f"{quantity_to_api_str(quantity_seen)} {unit_seen}"
        message = f"This had {had} when you opened it and has {has} now. Nothing was saved yet."
    return {"error": message, "code": "quantity_changed", "quantity": quantity_to_api_str(now), "unit": now_unit}
