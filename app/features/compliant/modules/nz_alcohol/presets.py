"""What NZ Alcohol preconfigures for a producer type's starter pack (plan 2.4c)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from app.features.compliant.modules.nz_alcohol.workflow_rules import (
    ABV_OUTPUT_MATCH,
    ABV_RULES_SETTING,
    validate_abv_rules,
)
from app.features.compliant.product_profiles import as_uuid
from app.features.compliant.service import ComplianceService

PRODUCT_TYPES = ("spirits", "beer", "wine", "cider", "mead", "rtd", "other")


def apply_preset(session: Session, org_id: UUID, product_type: str, final_outputs: list[dict]) -> list[str]:
    """Add the product type (so its frameworks apply) and require ABV on the final products.

    ``final_outputs`` are workflow outputs (``{"id": ..., "name": ...}``); ABV is required on
    each by its id, never by its name, so another output that happens to share the name is
    left alone. The name only words the change. Never removes anything the org already
    configured, and changes nothing if Compliant isn't switched on.
    """
    if product_type not in PRODUCT_TYPES:
        raise ValueError(f"Unknown product type {product_type!r}")
    service = ComplianceService(session)
    profile = service.get_profile(org_id)
    if profile is None or not profile.enabled:
        return []
    settings = dict(profile.settings or {})
    changes = []
    types = list(settings.get("alcohol_product_types") or [])
    if product_type not in types:
        types.append(product_type)
        settings["alcohol_product_types"] = types
        changes.append(f"Added {product_type} to your product types")
    rules = list(settings.get(ABV_RULES_SETTING) or [])
    have = {as_uuid(r.get("output_id")) for r in rules if r.get("match_type") == ABV_OUTPUT_MATCH}
    for output in final_outputs:
        output_id = as_uuid(output.get("id"))
        if output_id is None:
            raise ValueError("A starter pack's final product has no id")
        if output_id not in have:
            rules.append({"match_type": ABV_OUTPUT_MATCH, "output_id": str(output_id)})
            have.add(output_id)
            changes.append(f"ABV is now required on “{output.get('name') or 'the final product'}”")
    error = validate_abv_rules(rules)
    if error:
        raise ValueError(error)
    settings[ABV_RULES_SETTING] = rules
    if changes:
        service.upsert_profile(org_id, {"settings": settings})
    return changes
