"""Sales credited before they took any stock (WB CRM-MATCH-CREDITED-SALE).

A credit can't say why it was given. The goods may never have left (nothing should come off stock), or they were
delivered and the price refunded (they should). So a sale line that has taken no stock and has units credited takes
none by itself: Batch matching asks whether the goods went out, and the answer is kept here.

- **They went out:** the line is matched like any other, for all its units.
- **The credited units never left:** the line is matched for the rest, or not at all when everything was credited.

Only a line with no stock taken is asked about: a match already made is never undone by a credit. The answer is about
the units sold and credited when it was given, so if either changes while no stock is taken, the line is asked again.
A credit that is voided stops counting, and so does an answer about it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.features.crm.models.credited_sale_answer import CreditedSaleAnswer

_ZERO = Decimal("0")


@dataclass(frozen=True)
class CreditedSale:
    """One sale line with credited units, in stock units. ``asks``: nobody has said whether they went out."""

    sold: Decimal
    credited: Decimal
    not_sent: Decimal
    asks: bool
    answered: bool
    matched: bool  # has taken stock
    output_id: UUID
    sold_on: date | None


def _applied_credits(db: Session, org_id: UUID) -> list[tuple]:
    """``(units, sale keys, workflow output)`` for each approved credit line with a product, oldest first.

    Units that physically came back had been delivered, so they are taken off. A credit applied to no invoice, or
    whose line has no product, can't be tied to a sale. One held because biz-e has it already doesn't count."""
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.sales_return import SalesReturn
    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
    from app.features.crm.services.sale_overlaps import sale_keys
    from app.features.crm.services.sales_returns import credited_units_per_line

    rows = (
        db.query(XeroCreditNoteLine, XeroCreditNote.allocated_invoice_ids, ProductMapping)
        .join(
            XeroCreditNote,
            (XeroCreditNote.org_id == XeroCreditNoteLine.org_id)
            & (XeroCreditNote.id == XeroCreditNoteLine.credit_note_id),
        )
        .join(
            ProductMapping,
            (ProductMapping.org_id == XeroCreditNoteLine.org_id)
            & (ProductMapping.id == XeroCreditNoteLine.product_mapping_id),
        )
        .filter(
            XeroCreditNoteLine.org_id == org_id,
            XeroCreditNoteLine.is_current.is_(True),
            XeroCreditNoteLine.quantity > 0,
            XeroCreditNote.status.in_(("AUTHORISED", "PAID")),
            XeroCreditNote.overlap.is_(None),
            func.jsonb_array_length(XeroCreditNote.allocated_invoice_ids) > 0,
            ProductMapping.biz_e_source_output_id.isnot(None),
        )
        .order_by(XeroCreditNote.date, XeroCreditNoteLine.id)
        .all()
    )
    if not rows:
        return []
    returned = dict(
        db.query(SalesReturn.credit_note_line_id, func.sum(SalesReturn.quantity))
        .filter(
            SalesReturn.org_id == org_id,
            SalesReturn.credit_note_line_id.in_([line.id for line, _keys, _mapping in rows]),
        )
        .group_by(SalesReturn.credit_note_line_id)
        .all()
    )
    named = sorted({str(key) for _line, keys, _mapping in rows for key in keys})
    # A credit of a Xero invoice held because biz-e has the sale is about the biz-e one.
    counted = dict(zip(named, sale_keys(db, org_id, named), strict=True))
    return [
        (
            Decimal(line.quantity) * credited_units_per_line(line, mapping) - (returned.get(line.id) or 0),
            {counted[str(key)] for key in keys},
            mapping.biz_e_source_output_id,
        )
        for line, keys, mapping in rows
    ]


def _attribute(credits: list[tuple], waiting: list[dict]) -> dict[tuple[str, str], Decimal]:
    """Credited units by sale line: each credit counts against the invoices it is applied to, for its product,
    oldest sale first and never more than the line sold."""
    left = {row["key"]: row["units"] for row in waiting}
    oldest_first = sorted(waiting, key=lambda row: (row["sold_on"] or date.min, row["key"]))
    by_product = defaultdict(list)
    for row in oldest_first:
        by_product[row["source_output_id"]].append(row)
    for units, keys, output in credits:
        for row in by_product[output]:
            if row["key"][0] in keys and units > 0:
                taken = min(left[row["key"]], units)
                left[row["key"]] -= taken
                units -= taken
    return {row["key"]: row["units"] - left[row["key"]] for row in waiting if left[row["key"]] < row["units"]}


def credited_sales(service, org_id: UUID) -> dict[tuple[str, str], CreditedSale]:
    """``{(invoice key, line key): CreditedSale}`` for every sale line a credit covers any of and that either has
    taken no stock or has an answer. ``service`` is the SalesTraceabilityService whose rules say what a line sells."""
    db = service.db
    credits = _applied_credits(db, org_id)
    if not credits:
        return {}
    answers = {
        (a.xero_invoice_id, a.xero_line_key): a
        for a in db.query(CreditedSaleAnswer).filter(CreditedSaleAnswer.org_id == org_id)
    }
    waiting, matched = service.credited_candidates(org_id, set().union(*(keys for _, keys, _ in credits)), answers)
    lines = {row["key"]: row for row in waiting}
    out = {}
    for key, credited in _attribute(credits, waiting).items():
        sold = lines[key]["units"]
        answer = answers.get(key)
        stands = answer is not None and (
            key in matched or (Decimal(answer.units_sold), Decimal(answer.units_credited)) == (sold, credited)
        )
        out[key] = CreditedSale(
            sold=sold,
            credited=credited,
            not_sent=min(Decimal(answer.units_not_sent), credited) if stands else _ZERO,
            asks=not stands and key not in matched,
            answered=stands,
            matched=key in matched,
            output_id=lines[key]["source_output_id"],
            sold_on=lines[key]["sold_on"],
        )
    return out


def waiting_between(db: Session, org_id: UUID, start: date, end: date) -> list[tuple]:
    """``(invoice, CreditedSale)`` for each credited sale dated in [start, end) whose goods left, or may have, and
    that has taken no stock: nobody has answered about it, or somebody said goods went out and no batch is matched."""
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    waiting = [
        (key[0], sale)
        for key, sale in credited_sales(SalesTraceabilityService(db), org_id).items()
        if not sale.matched and sale.sold > sale.not_sent and sale.sold_on is not None and start <= sale.sold_on < end
    ]
    if not waiting:
        return []
    invoices = (
        db.query(XeroInvoice)
        .filter(XeroInvoice.org_id == org_id, XeroInvoice.xero_invoice_id.in_({key for key, _sale in waiting}))
        .all()
    )
    by_key = {invoice.xero_invoice_id: invoice for invoice in invoices}
    return sorted(
        ((by_key[key], sale) for key, sale in waiting), key=lambda w: (w[1].sold_on, w[0].invoice_number or "")
    )


def save_answer(
    db: Session, org_id: UUID, key: tuple[str, str], sale: CreditedSale, *, went_out: bool, user_id
) -> CreditedSaleAnswer:
    answer = (
        db.query(CreditedSaleAnswer)
        .filter_by(org_id=org_id, xero_invoice_id=key[0], xero_line_key=key[1])
        .with_for_update()
        .one_or_none()
    )
    if answer is None:
        answer = CreditedSaleAnswer(org_id=org_id, xero_invoice_id=key[0], xero_line_key=key[1])
        db.add(answer)
    answer.units_sold = sale.sold
    answer.units_credited = sale.credited
    answer.units_not_sent = _ZERO if went_out else sale.credited
    answer.answered_by = user_id
    db.flush()
    return answer
