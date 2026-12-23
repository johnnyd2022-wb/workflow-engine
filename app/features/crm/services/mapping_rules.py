"""How product mappings agree, clash and get suggested (spec sales_without_xero, SALES-NX-MAPPING).

An organisation sets up its products and invoice items in Biz-E, and may add Xero later. Its Xero
lines then arrive with codes and words of their own. The rules here keep the two catalogues honest:

- Two rules that match one Xero line and name the same product at the same pack size agree: the
  older one is used, so adding a rule never re-matches a sale already matched.
- Two that name different products, or different pack sizes, clash. Nothing is guessed: the line
  waits, and batch matching says why. A new rule that would clash exactly is refused up front.
- A Xero code equal to an invoice item's code is only ever a suggestion. A person accepts it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, func, text
from sqlalchemy.orm import Session

from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_invoice_item import SalesInvoiceItem
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

EXACT_TYPES = frozenset({"exact", "alias"})
CONTAINS_TYPES = frozenset({"contains", "alias"})
_LAST = datetime.max.replace(tzinfo=UTC)
MAX_SUGGESTIONS = 100


class MappingConflictError(ValueError):
    """Another active rule matches the same Xero line exactly, for something else."""


def sells(mapping) -> tuple:
    """What a rule says a line sells: its product and how many units one line quantity takes. A rule
    with no product chosen yet agrees only with itself."""
    output_id = mapping.biz_e_source_output_id
    return (
        str(output_id) if output_id else f"mapping:{mapping.id}",
        int(getattr(mapping, "units_per_line", None) or 1),
    )


def agreed(matches: list):
    """The one rule these matches come to, or None when there are none or they clash."""
    if len(matches) < 2:
        return matches[0] if matches else None
    if len({sells(m) for m in matches}) > 1:
        return None
    return min(matches, key=lambda m: (getattr(m, "created_at", None) or _LAST, str(m.id)))


def text_matches(line, mappings, strict: bool) -> list:
    """The rules that match a Xero line's words: the exact ones if there are any, else the phrases."""
    values = [str(value).strip() for value in (line.description, line.item_code) if str(value or "").strip()]
    exact_matches = []
    contains_matches = []
    for mapping in mappings:
        pattern = mapping.xero_description_pattern.strip()
        if not pattern:
            continue
        exact = any(value.casefold() == pattern.casefold() for value in values)
        if exact and mapping.match_type in EXACT_TYPES:
            exact_matches.append(mapping)
        elif (
            not strict
            and mapping.match_type in CONTAINS_TYPES
            and any(pattern.casefold() in value.casefold() for value in values)
        ):
            contains_matches.append(mapping)
    # A precise product rule must take precedence over a broad phrase such as "Wildflower".
    # Otherwise adding a partial rule would make existing exact mappings ambiguous instead of
    # extending coverage to price variants.
    return exact_matches or contains_matches


def _named(mapping) -> str:
    units = int(mapping.units_per_line or 1)
    return f"{mapping.biz_e_product_name} ({units} per line)" if units > 1 else mapping.biz_e_product_name


def products_off(db: Session, invoice: XeroInvoice) -> list[dict]:
    """The products on a biz-e invoice that are turned off, with how many of its lines sell each. Approving
    takes no stock for those lines. Empty for a sale dated before go-live: it takes no stock either way."""
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    if invoice.source != "bize":
        return []
    rows = (
        db.query(ProductMapping.id, ProductMapping.biz_e_product_name, func.count(XeroInvoiceLineItem.id))
        .join(
            XeroInvoiceLineItem,
            and_(
                XeroInvoiceLineItem.product_mapping_id == ProductMapping.id,
                XeroInvoiceLineItem.org_id == ProductMapping.org_id,
            ),
        )
        .filter(
            ProductMapping.org_id == invoice.org_id,
            ProductMapping.is_active.is_(False),
            XeroInvoiceLineItem.invoice_id == invoice.id,
        )
        .group_by(ProductMapping.id, ProductMapping.biz_e_product_name)
        .order_by(func.lower(ProductMapping.biz_e_product_name), ProductMapping.id)
        .all()
    )
    if not rows:
        return []
    go_live = SalesTraceabilityService(db)._go_live_date(invoice.org_id)
    if go_live is not None and invoice.date is not None and invoice.date < go_live:
        return []
    return [{"product_mapping_id": str(row_id), "name": name, "lines": lines} for row_id, name, lines in rows]


def why_unmatched(line, *, is_bize: bool, active: list, off: list, strict: bool) -> dict:
    """``{"reason", "message"}`` for a line no active rule settles."""
    picked = getattr(line, "product_mapping_id", None)
    if picked is not None:
        gone = next((m for m in off if m.id == picked), None)
        if gone is not None:
            return {
                "reason": "mapping_off",
                "message": f"{gone.biz_e_product_name} is turned off. Turn it on, then re-run matching.",
            }
        return {"reason": "unmapped"}
    if is_bize:
        return {"reason": "unmapped"}
    clashing = text_matches(line, active, strict)
    if clashing:
        names = sorted({_named(m) for m in clashing}, key=str.casefold)
        listed = f"{', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else f"{names[0]} more than once"
        return {"reason": "ambiguous", "message": f"Matches {listed}. Keep one mapping for this line."}
    matched_off = text_matches(line, off, strict)
    if matched_off:
        return {
            "reason": "mapping_off",
            "message": f"Its mapping to {matched_off[0].biz_e_product_name} is turned off.",
        }
    return {"reason": "unmapped"}


def clashes_with(rule, others) -> list:
    """The active exact rules for the same Xero words as ``rule`` that say it sells something else."""
    if not rule.is_active or rule.match_type not in EXACT_TYPES:
        return []
    pattern = rule.xero_description_pattern.strip().casefold()
    return [
        other
        for other in others
        if other is not rule
        and other.is_active
        and other.match_type in EXACT_TYPES
        and other.xero_description_pattern.strip().casefold() == pattern
        and sells(other) != sells(rule)
    ]


def refuse_clash(rule, others) -> None:
    clash = next(iter(clashes_with(rule, others)), None)
    if clash is not None:
        raise MappingConflictError(
            f"“{clash.xero_description_pattern}” is already matched to {_named(clash)}. "
            "Turn that mapping off or delete it first."
        )


def lock_mappings(db: Session, org_id: UUID) -> None:
    """One change to an organisation's rules at a time, so two people can't each add half a clash."""
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"crm_product_mappings:{org_id}"}
    )


def suggestions(db: Session, org_id: UUID, *, strict: bool, go_live=None) -> list[dict]:
    """Xero codes on sales that no rule matches yet and that equal the code of an invoice item.

    Each says what the item sells, for a person to accept (it becomes an ordinary exact rule for the
    code) or not. ``status`` is ``ready``, or why it can't be accepted as it is: ``no_product`` (the
    item isn't linked to one) or ``product_off`` (its product is turned off). An archived item still
    counts: old sales carry its code.
    """
    mappings = db.query(ProductMapping).filter(ProductMapping.org_id == org_id).all()
    active = [m for m in mappings if m.is_active]
    by_id = {m.id: m for m in mappings}
    query = (
        db.query(
            XeroInvoiceLineItem.item_code,
            XeroInvoiceLineItem.description,
            func.count(func.distinct(XeroInvoiceLineItem.invoice_id)).label("invoices"),
            SalesInvoiceItem,
        )
        .join(XeroInvoice, XeroInvoice.id == XeroInvoiceLineItem.invoice_id)
        .join(
            SalesInvoiceItem,
            func.lower(SalesInvoiceItem.code) == func.lower(func.btrim(XeroInvoiceLineItem.item_code)),
        )
        .filter(
            XeroInvoice.org_id == org_id,
            XeroInvoiceLineItem.org_id == org_id,
            SalesInvoiceItem.org_id == org_id,
            XeroInvoice.source == "xero",
            func.upper(XeroInvoice.invoice_type) == "ACCREC",
            func.upper(XeroInvoice.status).in_(("AUTHORISED", "PAID")),
        )
    )
    if go_live is not None:
        query = query.filter((XeroInvoice.date.is_(None)) | (XeroInvoice.date >= go_live))
    rows = query.group_by(XeroInvoiceLineItem.item_code, XeroInvoiceLineItem.description, SalesInvoiceItem.id).all()
    found: dict[UUID, dict] = {}
    for row in rows:
        # Matched already, or clashing (batch matching explains that): nothing to suggest.
        if text_matches(row, active, strict):
            continue
        item = row.SalesInvoiceItem
        product = by_id.get(item.product_mapping_id)
        if product is None or product.biz_e_source_output_id is None:
            status = "no_product"
        else:
            status = "ready" if product.is_active else "product_off"
        entry = found.setdefault(
            item.id,
            {
                "item_code": item.code,
                "item_description": item.description,
                "archived": item.archived_at is not None,
                "xero_descriptions": [],
                "invoice_count": 0,
                "status": status,
                "product_mapping_id": str(product.id) if product else None,
                "product_name": product.biz_e_product_name if product else None,
                "source_output_id": str(product.biz_e_source_output_id)
                if product and product.biz_e_source_output_id
                else None,
                "units_per_line": int(product.units_per_line or 1) if product else 1,
            },
        )
        entry["invoice_count"] += int(row.invoices)
        words = (row.description or "").strip()
        if words and words not in entry["xero_descriptions"]:
            entry["xero_descriptions"].append(words)
    ordered = sorted(found.values(), key=lambda e: (-e["invoice_count"], e["item_code"].casefold()))
    for entry in ordered:
        entry["xero_descriptions"] = sorted(entry["xero_descriptions"], key=str.casefold)[:5]
    return ordered[:MAX_SUGGESTIONS]
