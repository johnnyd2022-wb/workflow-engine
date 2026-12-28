"""An approved biz-e invoice whose date is edited into, or out of, an excise period already lodged
(EXCISE-REDATED-SALE-LOST). A date changed in Xero: ``test_excise_redated_sales.py``."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.modules.nz_alcohol import excise
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise_duty_paid import charged
from tests.test_sales_bize_invoices import PRODUCT, _draft, db, shop, xero_calls  # noqa: F401


@pytest.fixture
def gin(db, shop):
    """The shop's gin is an excise product: 700 mL at 44%."""
    org_id = shop.org_id
    db.query(InventoryItem).filter_by(org_id=org_id).update({"unit": "bottles"})
    db.add(
        AlcoholProductProfile(
            org_id=org_id,
            inventory_name=PRODUCT,
            output_id=output_for(db, org_id, PRODUCT),
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            abv_percent=Decimal("44"),
            customs_product_code="2208.50.00",
        )
    )
    db.add(
        ExciseRate(
            org_id=org_id, tariff_item="2208.50.00", rate_per_lal=Decimal("64.10"), effective_from=date(2026, 1, 1)
        )
    )
    db.commit()
    yield shop
    db.rollback()
    for model in (ExciseLodgement, ExciseRate, AlcoholProductProfile):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize(
    ("first", "then", "september"), [("2026-09-05", "2026-08-20", 3), ("2026-08-20", "2026-09-05", 0)]
)
def test_an_approved_biz_e_invoice_given_another_date_is_charged_once(db, gin, first, then, september):
    """3 bottles, $59.76. Into a month already lodged: the next entry has them. Out of it: no other entry does."""
    august, today = date(2026, 8, 1), date(2026, 12, 1)
    invoice = _draft(gin, invoice_date=first, due_date="2026-10-20")
    url = f"/api/crm/invoices/{invoice['id']}"
    assert gin.client.post(f"{url}/approve").status_code == 200
    entry = excise.lodge(db, gin.org_id, august, "monthly", today, None, None, today=today)
    db.commit()
    assert charged(entry.snapshot) == 3 - september
    assert gin.client.patch(url, json={"invoice_date": then}).status_code == 200
    db.expire_all()
    drafts = [
        excise.draft(db, gin.org_id, month, "monthly", today=today) for month in (date(2026, 9, 1), date(2026, 10, 1))
    ]
    # An entry still to lodge shows what is late too: whichever is lodged first carries it.
    assert [charged(d) for d in drafts] == [september, september]
    assert drafts[0]["entry"]["total"] == ("59.76" if september else "0")
