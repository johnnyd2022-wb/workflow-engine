"""Margins says how it differs from a closed month's cost (design review X2)."""

import pytest

from tests.e2e.conftest import org_features

pytestmark = pytest.mark.e2e

REPORT = {
    "from": "2026-10",
    "to": "2026-11",
    "currency": "NZD",
    "as_of": "2026-12-23T00:00:00+00:00",
    "valuation_basis": "live",
    "sales_date_basis": "document_date",
    "rows": [],
}
MONTH = {
    "month": "2026-10",
    "closed_at": None,
    "margins_cost": "70.00",
    "closed_cost": "50.00",
    "difference": "20.00",
    "missing_costs": False,
}


def test_a_closed_month_shows_the_gap_and_no_closed_month_shows_nothing(logged_in_page, e2e_user):
    with org_features(e2e_user["org_id"], "costing", "crm"):
        page = logged_in_page
        closed = [MONTH]
        page.route(
            "**/api/core/costing/margins**", lambda route: route.fulfill(json={**REPORT, "closed_months": closed})
        )
        page.goto("/core/costing/margins")
        card = page.get_by_role("region", name="Compared with your closed months")
        row = card.get_by_role("row", name="Oct 2026")
        row.wait_for()
        assert row.inner_text().split("\t") == ["Oct 2026", "$70.00", "$50.00", "$20.00 more here"]
        assert "returned goods that didn’t go back into their batch" in card.inner_text()

        closed.clear()
        page.get_by_role("button", name="Show").click()
        page.get_by_role("heading", name="No sales in these months").wait_for()
        card.wait_for(state="hidden")
