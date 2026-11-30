"""Home's Xero sales figures: the one result be-cache serves (wb PERF-CACHE, spec .agents/specs/be-cache.md).

The same repository calls ``CRMService.get_dashboard_overview`` and ``daily_sales_for_period`` made for
Home, minus the open tasks (user-edited, cheap, read live). Measured on synthetic data shaped like
Whistlebird Ltd, this block was 7 ms of a 40 ms summary at 1x and 13 ms of 55 ms at 10x invoice
history, and Home asks for it on every load, every 60 s per visible tab, and after every colleague's
change.

Reads ``xero_invoices``, ``xero_credit_notes`` (revenue, receivables) and ``costing_settings`` (the base
currency). Every write to those bumps the org's generation (triggers, ``cache_generations_001``), so a
committed Xero sync, credit-note return or currency change is visible on the next read. ``today`` is in
the key, so month and day boundaries roll over with the date the route uses.

Callers must check ``crm_enabled`` and ``sales.view`` *before* calling: the value is per organisation.
"""

from __future__ import annotations

from datetime import date
from uuid import UUID

from app.core.cache import cached
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository


def _month_bounds(today: date) -> tuple[date, date, date]:
    month_start = today.replace(day=1)
    previous_start = (
        month_start.replace(year=month_start.year - 1, month=12)
        if month_start.month == 1
        else month_start.replace(month=month_start.month - 1)
    )
    next_start = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    return previous_start, month_start, next_start


@cached(
    "home_sales_figures",
    depends_on=("xero_invoices", "xero_credit_notes", "costing_settings"),
    version=1,
    requires=("sales.view",),
)
def home_sales_figures(session, org_id: UUID, *, today: date) -> dict:
    """Revenue this month and last (Decimal, ex GST, base currency), receivables, and daily MTD rows."""
    repo = XeroInvoiceRepository(session)
    previous_start, month_start, next_start = _month_bounds(today)
    by_month, daily_mtd = repo.home_revenue(org_id, previous_start, month_start, next_start, today)
    current = by_month.get(month_start.strftime("%Y-%m"))
    previous = by_month.get(previous_start.strftime("%Y-%m"))
    return {
        "current_month_revenue": current.revenue if current else None,
        "previous_month_revenue": previous.revenue if previous else None,
        "outstanding_receivables": repo.outstanding_receivables(org_id)["total"],
        "daily_mtd": daily_mtd,
    }
