"""Overriding a duty rate says what it will be charged on: litres of drink for wine and the like, litres of
alcohol otherwise (SCOUT-20261226-A-TYPED-EXCISE-RATE-IS-CHARGED-PER-LITRE)."""

from __future__ import annotations

from datetime import UTC, date, datetime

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


@pytest.mark.parametrize("width", [390, 1280, 1440])
def test_an_override_says_who_added_it(sales_page, two_ccas, no_rates_left, db, org, user, width):  # noqa: F811
    """EXCISE-RATE-NO-WHO: the list showed the rate and its start date, and nobody could tell whose it was."""
    page = sales_page
    older = ExciseRate(org_id=org.id, tariff_item="99.45.35A", rate_per_lal=60, effective_from=date(2026, 7, 1))
    older.created_at = datetime(2026, 11, 2, 12, 30, tzinfo=UTC)  # already the 3rd in New Zealand
    db.add(older)
    db.commit()
    page.set_viewport_size({"width": width, "height": 844 if width == 390 else 900})
    page.goto(f"{BASE}/compliant/nz-alcohol/customs/settings")
    expect(page.locator("[data-customs-settings-root]")).to_have_attribute("aria-busy", "false")
    page.get_by_text("Override a rate").click()
    rates = page.locator("[data-excise-rates] li")
    expect(rates).to_contain_text("Added on 3 Nov 2026.")  # from before the person was kept

    page.locator("#excise-rate-tariff").fill("99.20.20L")
    page.locator("#excise-rate-value").fill("3.8999")
    page.locator("#excise-rate-from").fill("2026-07-01")
    page.get_by_role("button", name="Add rate").click()
    who = " ".join(filter(None, (user.first_name, user.last_name))) or user.email
    expect(rates.filter(has_text="99.20.20L")).to_contain_text(f"Added by {who} on ")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
