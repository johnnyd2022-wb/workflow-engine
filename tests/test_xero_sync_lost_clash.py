"""A Xero sync whose stock change the database ends (a deadlock) loses nothing (WB SALE-LINES-LOCK-ONE-BY-ONE)."""

from datetime import date

from sqlalchemy.exc import OperationalError

from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.crm.services.xero_sync_service import XeroSyncService
from tests import test_crm as crm_fixtures
from tests.test_crm_contact_sync import _connect
from tests.test_xero_void_after_return import _batches, _qty
from tests.test_xero_void_return_concurrency import _fake_xero, _sale, cleanup  # noqa: F401 -- autouse

db = crm_fixtures.db
org = crm_fixtures.org


def test_a_sync_that_loses_a_clash_keeps_what_it_matched_and_the_next_one_finishes(db, org, monkeypatch):
    """Nothing is dropped: the error is on the sync, and the resume point stays, so the next sync asks Xero again."""
    _connect(db, org.id)
    old, new = _batches(db, org.id, 5, 10)
    sales = [_sale(f"xi-lost-{number}", "AUTHORISED", 4) for number in range(2)]
    for number, sale in enumerate(sales):
        sale.date = date(2026, 12, 1 + number)
    _fake_xero(monkeypatch, sales)
    match_lines = SalesTraceabilityService._match_lines

    def loses(self, org_id, invoice, **options):
        if invoice.xero_invoice_id == "xi-lost-1":
            raise OperationalError("UPDATE", {}, Exception("deadlock detected"))
        return match_lines(self, org_id, invoice, **options)

    def resume_point():
        db.expire_all()
        return db.query(XeroTenant).filter_by(org_id=org.id).one().last_successful_sync_at

    before = resume_point()
    with monkeypatch.context() as lost:
        lost.setattr(SalesTraceabilityService, "_match_lines", loses)
        result = XeroSyncService(db).incremental_sync(org.id)
    assert not result.success and "deadlock detected" in result.errors[0]
    assert resume_point() == before
    assert db.query(XeroInvoice).filter_by(org_id=org.id).count() == 2
    assert (_qty(db, old), _qty(db, new)) == (1, 10)

    assert XeroSyncService(db).incremental_sync(org.id).success
    assert resume_point() != before
    assert (_qty(db, old), _qty(db, new)) == (0, 7), "oldest batch first, as one run would have left it"
