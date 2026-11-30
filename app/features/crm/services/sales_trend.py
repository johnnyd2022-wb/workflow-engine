"""Sales' monthly revenue trend, read through be-cache (cache audit 2026-11, item 2).

``monthly_sales_totals`` reads every invoice and credit note in the org's history on each call, then keeps
the newest N months, so it grows with history. It depends only on the three tables Home's sales figures
already cover (generation triggers from ``cache_generations_001``), so this needs no new migration.

``current_month`` is passed in by the caller (the clock stays out of the cached code) and is part of the
key, as is ``months``. Core checks ``sales.view`` before any read.
"""

from __future__ import annotations

from uuid import UUID

from app.core.cache import cached
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository


@cached(
    "sales_monthly_trend",
    depends_on=("xero_invoices", "xero_credit_notes", "costing_settings"),
    version=1,
    requires=("sales.view",),
)
def sales_monthly_trend(session, org_id: UUID, *, months: int, current_month: str) -> list[dict]:
    rows = XeroInvoiceRepository(session).monthly_sales_totals(org_id, months=months)
    return [{**row, "period_complete": row["month"] < current_month} for row in rows]
