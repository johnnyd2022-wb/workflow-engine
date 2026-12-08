"""The Sales overview's invoice analytics, read through be-cache (cache audit 2026-11, item 3).

Everything on the Sales overview that is derived from the Xero copy (this and last month's revenue,
receivables, the six-month trend, top products and customers, the product summary, contact
completeness) changes only when the Xero sync, a mapping, a contact or the sales settings change. Tasks
stay live in ``CRMService.get_overview``. ``today`` is in the key (month boundaries); core checks
``sales.view`` before any read.
"""

from __future__ import annotations

from datetime import date
from uuid import UUID

from app.core.cache import cached


def _month_starts(today: date) -> tuple[date, date, date]:
    current = today.replace(day=1)
    previous = (
        current.replace(year=current.year - 1, month=12)
        if current.month == 1
        else current.replace(month=current.month - 1)
    )
    nxt = (
        current.replace(year=current.year + 1, month=1)
        if current.month == 12
        else current.replace(month=current.month + 1)
    )
    return previous, current, nxt


@cached(
    "sales_overview_analytics",
    depends_on=(
        "costing_settings",
        "crm_sales_traceability_config",
        "product_mappings",
        "xero_contacts",
        "xero_credit_note_lines",
        "xero_credit_notes",
        "xero_invoice_line_items",
        "xero_invoices",
    ),
    version=3,  # rankings ex GST in the base currency, with ranking_revenue (DR-A3-CUSTOMER-REVENUE)
    requires=("sales.view",),
)
def sales_overview_analytics(session, org_id: UUID, *, today: date) -> dict:
    from app.features.crm.services.crm_service import CRMService

    service = CRMService(session)
    repo = service.invoice_repo
    previous_start, month_start, next_start = _month_starts(today)
    by_month = repo.monthly_revenue_between(org_id, previous_start, next_start)
    current = by_month.get(month_start.strftime("%Y-%m"))
    previous = by_month.get(previous_start.strftime("%Y-%m"))
    top_products, unmapped_products, unmapped_products_count = service._top_mapped_products(org_id, limit=200)
    return {
        "current_month_revenue": current.revenue if current else None,
        "current_month_invoice_count": current.invoice_count if current else 0,
        "previous_month_revenue": previous.revenue if previous else None,
        "outstanding": repo.outstanding_receivables(org_id),
        "monthly_trend": sorted(repo.monthly_sales_totals(org_id, months=6), key=lambda row: row["month"] or ""),
        "top_products": top_products,
        "unmapped_products": unmapped_products,
        "unmapped_products_count": unmapped_products_count,
        "top_customers": repo.customer_sales_breakdown(org_id, top_n=200),
        "product_sales_summary": repo.product_sales_summary(org_id),
        # The all-time rule figures top customers and products add up to, with what they couldn't add.
        "ranking_revenue": repo.revenue_basis(org_id),
        "authorised_customer_count": repo.authorised_customer_count(org_id),
        "contact_completeness": service.contact_repo.contact_completeness_for_org(org_id),
        "top_customers_by_product": service._top_customers_by_product(org_id, limit=50),
    }
