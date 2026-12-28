"""Saving a product's Customs setup without undoing what somebody else saved while the page was open.

These four values work out the duty on every bottle, so this is stricter than the shared check it uses
(``app/core/utils/seen_edits.py``): a request that doesn't say what it saw can't change a setup that is already saved.
That includes an empty value, which somebody may have cleared on purpose. It can still set up a product with none.
"""

from typing import Any

from app.core.utils.seen_edits import ChangedElsewhereError, plain, refuse_if_changed
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.modules.nz_alcohol import excise_tariff

# Each field the page sends: the column it is saved in, and its name on the page.
FIELDS = {
    "excise_category": ("excise_category", "Product type"),
    "pack_volume_ml": ("pack_volume_ml", "Pack size"),
    "abv_fallback": ("abv_percent", "ABV fallback"),
    "tariff_item": ("customs_product_code", "Tariff item override"),
}
_UNITS = {"pack_volume_ml": " mL", "abv_fallback": "%"}


def _words(field: str, value: Any) -> str | None:
    """A value as the page shows it, never the stored key of a product type."""
    if not plain(value):
        return None
    if field == "excise_category":
        known = excise_tariff.category(plain(value))
        return known.label if known else "another type"
    return f"{plain(value)}{_UNITS.get(field, '')}"


def check(profile: AlcoholProductProfile | None, changes: dict[str, Any], seen: dict[str, Any] | None) -> None:
    """Raise ``ChangedElsewhereError`` if saving ``changes`` would undo a saved value the page didn't show. Call it
    with the setup's row locked. ``profile`` is None for a product with no setup yet."""
    current = {field: getattr(profile, column, None) for field, (column, _label) in FIELDS.items()}
    labels = {field: label for field, (_column, label) in FIELDS.items()}
    unseen = [f for f in changes if f not in (seen or {}) and plain(current[f]) != plain(changes[f])]
    if unseen and profile is not None:
        raise ChangedElsewhereError(
            "This page is out of date, so it can't change this product's setup. Reload the page, then make your "
            "change. Nothing was saved.",
            {},
            "reload_needed",
        )
    refuse_if_changed("product's setup", labels, current, changes, seen, show=_words)
