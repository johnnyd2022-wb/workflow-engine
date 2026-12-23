"""``tests/billing/test_staff_and_worker.py`` again, with the admin site on its restricted database role."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.admin_site.operations import billing_view
from app.core.security.tenant_scope import unscoped
from app.features.billing import issue, service
from app.features.crm.models.xero_invoice import XeroInvoice
from tests.billing.test_issue import _invoices
from tests.billing.test_staff_and_worker import *  # noqa: F403 -- the tests themselves, collected here a second time
from tests.billing.test_staff_and_worker import DAY, _plan

pytestmark = pytest.mark.usefixtures("admin_requests_use_the_role")


def test_staff_see_the_invoices_biz_e_sent_this_customer_and_no_others(world, db, staff):  # noqa: F405
    """The admin site reads them through a view; it must list what the customer's own Billing page lists."""
    for org_id in (world.a, world.b):
        _plan(db, org_id)
    for day in (DAY, DAY + timedelta(days=28), DAY + timedelta(days=59)):
        issue.issue_due(db, day)
    first, second, _third = _invoices(db, world, world.a)
    with unscoped():
        first.amount_due, first.amount_paid = Decimal(0), first.total
        second.due_date = service.nz_today() - timedelta(days=1)
        # One the customer sent to somebody else is theirs, not biz-e's.
        own = {"xero_invoice_id": "bize:own-sale", "source": "bize", "status": "AUTHORISED", "total": 1}
        db.add(XeroInvoice(org_id=world.a, invoice_number="OWN-SALE-1", **own))
        db.commit()
    expected = service.list_invoices(db, world.a)
    assert [invoice.status for invoice in expected] == ["overdue", "due", "paid"]
    assert billing_view(db, world.a)["invoices"] == expected
    others = {invoice.number for invoice in service.list_invoices(db, world.b)}
    page = staff.get(f"/organisations/{world.a}").text
    assert all(invoice.number in page for invoice in expected)
    assert others and not any(number in page for number in others) and "OWN-SALE-1" not in page
