"""Overriding a duty rate says what it will be charged on: litres of drink for wine and the like, litres of
alcohol otherwise (SCOUT-20261226-A-TYPED-EXCISE-RATE-IS-CHARGED-PER-LITRE)."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from app.features.compliant.models.excise import ExciseRate
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_excise_per_cca_page import BASE, two_ccas, user  # noqa: F401 -- fixture re-export
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export
from tests.test_crm import user as _member  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e


@pytest.fixture()
def no_rates_left(org, db):  # noqa: F811
    yield
    db.rollback()
    db.query(ExciseRate).filter(ExciseRate.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def test_an_override_says_the_unit_it_is_charged_in(sales_page, two_ccas, no_rates_left):  # noqa: F811
    page = sales_page
    page.goto(f"{BASE}/compliant/nz-alcohol/customs/settings")
    expect(page.locator("[data-customs-settings-root]")).to_have_attribute("aria-busy", "false")
    page.get_by_text("Override a rate").click()
    item, rate = page.locator("#excise-rate-tariff"), page.locator("#excise-rate-value")
    says = page.locator("[data-rate-basis]")
    expect(rate).to_have_attribute("placeholder", "Rate in $")
    expect(says).to_be_empty()

    item.fill("99.45.35a")  # gin, however it is typed
    expect(says).to_have_text("99.45.35A is charged per litre of alcohol.")
    expect(rate).to_have_attribute("placeholder", "$ per LAL")
    item.fill("2208.50.00")
    expect(says).to_have_text("2208.50.00 isn't a built-in item, so its rate is read as per litre of alcohol.")
    item.fill("99.20.20L")  # grape wine
    expect(says).to_have_text("99.20.20L is charged per litre of drink.")
    expect(rate).to_have_attribute("placeholder", "$ per litre")
    expect(rate).to_have_attribute("aria-label", "Rate per litre of drink")

    rate.fill("3.8999")
    page.locator("#excise-rate-from").fill("2026-07-01")
    page.get_by_role("button", name="Add rate").click()
    expect(page.locator("[data-excise-rates]")).to_contain_text("99.20.20L: $3.8999 per litre from")
    expect(says).to_be_empty()
    expect(rate).to_have_attribute("placeholder", "Rate in $")
