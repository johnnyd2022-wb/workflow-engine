"""Customs page: the excise entry for each period, in Trade Single Window order."""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui

pytestmark = pytest.mark.e2e

PAGE = "/compliant/nz-alcohol/customs"
GIN = "E2E Wildflower Gin"


def _months_back(n: int) -> date:
    today = date.today()
    serial = today.year * 12 + today.month - 1 - n
    return date(serial // 12, serial % 12 + 1, 1)


@pytest.fixture()
def excise_org(fresh_user):
    """An NZ Alcohol org with reminders from two months back and gin sold in that month."""
    from app.core.db import db_session
    from app.core.db.models.inventory_item import InventoryType
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.models.xero_invoice import XeroInvoice

    user = fresh_user(UserRole.ADMIN)
    org_id = uuid.UUID(user["org_id"])
    db = db_session()
    FeatureSubscriptionRepository(db).grant(org_id, "compliant")
    db.add(
        ComplianceProfile(
            org_id=org_id,
            enabled=True,
            settings={
                "alcohol_product_types": ["spirits"],
                "excise_frequency": "monthly",
                "excise_tracking_from": _months_back(2).isoformat(),
            },
        )
    )
    from tests.product_outputs import output_for

    gin = output_for(db, org_id, GIN)  # the product, by identity (NAMEID-EXCISE)
    db.add(
        AlcoholProductProfile(
            org_id=org_id,
            inventory_name=GIN,
            output_id=gin,
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            excise_category="gin",
        )
    )
    lot = InventoryRepository(db).create_inventory_item(
        org_id=org_id,
        name=GIN,
        quantity="100",
        unit="bottles",
        inventory_type=InventoryType.FINAL_PRODUCT.value,
        supplier_batch_number="VAT44",
        extra_data={"abv_percent": "44"},
        source_output_id=gin,
    )
    sold_on = _months_back(2) + timedelta(days=9)
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=f"inv-{uuid.uuid4()}",
        xero_tenant_id="e2e",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number="INV-E2E-1",
        date=sold_on,
    )
    db.add(invoice)
    db.flush()
    db.add(
        SalesFifoAllocation(
            org_id=org_id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="l1",
            inventory_item_id=lot.id,
            product_name=GIN,
            quantity=Decimal("50"),
            unit="bottles",
        )
    )
    db.commit()
    return user


def _open(browser, app_url, user, viewport=None, query="", path=PAGE, ready="[data-excise-draft] .customs-entry-head"):
    context = browser.new_context(
        base_url=app_url, ignore_https_errors=True, viewport=viewport or {"width": 1440, "height": 900}
    )
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    page.goto(path + query)
    page.locator(ready).first.wait_for()
    return page


def test_lands_on_the_oldest_unlodged_period_with_the_customs_entry(browser, app_url, excise_org):
    page = _open(browser, app_url, excise_org)
    label = _months_back(2).strftime("%B %Y")
    expect(page.locator(".customs-entry-head h3")).to_have_text(label)
    expect(page.locator(".customs-entry-head .customs-status")).to_contain_text("Overdue")
    # 50 x 0.7 L = 35 L; x 44% = 15.4 LAL; levy 35 L x the cents rate; GST on the levy only.
    row = page.locator(".customs-entry-table tbody tr").first
    expect(row).to_contain_text("99.45.35A")
    expect(row.locator("td[data-label='Units sold']")).to_have_text("50 bottles")
    expect(row).to_contain_text("35.000")
    expect(row).to_contain_text("15.400")
    expect(page.locator(".customs-tile--total .customs-tile__value")).to_have_text(re.compile(r"^\$1,1\d\d\.\d\d$"))
    expect(page.locator("[data-tsw-link]")).to_have_attribute(
        "href", "https://www.tsw.govt.nz/external/application/login/app.html"
    )
    # Records for Customs sit folded at the bottom; setup lives on its own pages.
    expect(page.locator("[data-customs-records-link]")).to_have_attribute("href", PAGE + "/records")
    expect(page.locator("[data-excise-products]")).to_have_count(0)
    assert_clean_page(page)
    page.context.close()


def test_the_month_picker_shows_three_months_then_earlier(browser, app_url, excise_org):
    page = _open(browser, app_url, excise_org)
    boxes = page.locator("[data-excise-periods] .excise-period:not(.excise-period--more)")
    expect(boxes).to_have_count(3)
    expect(boxes.first).to_contain_text(date.today().strftime("%b %Y"))
    earlier = page.locator("[data-periods-earlier]")
    expect(earlier).to_have_attribute("aria-expanded", "false")
    earlier.click()
    expect(earlier).to_have_attribute("aria-expanded", "true")
    # Every older month here is from before reminders began: they stay folded until asked for.
    untracked = page.locator(".excise-period--untracked-toggle")
    expect(untracked).to_contain_text("9 earlier months")
    untracked.click()
    expect(page.locator("[data-excise-periods] .excise-period:not(.excise-period--more)")).to_have_count(12)
    earlier.click()
    expect(boxes).to_have_count(3)
    page.context.close()


def test_recording_a_period_as_lodged_locks_it_and_files_the_record(browser, app_url, excise_org):
    page = _open(browser, app_url, excise_org)
    page.locator("#excise-entry-ref").fill("EX-E2E-1")
    page.get_by_role("button", name="Record as lodged").click()
    expect(page.locator(".customs-entry-head .customs-status--lodged")).to_be_visible()
    expect(page.locator(".excise-period--active")).to_contain_text("Lodged")
    expect(page.locator("#excise-entry-ref")).to_have_count(0)
    # The lodgement is its own evidence: the "entry lodged" check is current without typing.
    page.locator("[data-customs-records-link]").click()
    lodged = page.locator(".customs-rec-check[data-control-id='period-lodgement']")
    expect(lodged.locator(".customs-chip")).to_have_text("Current")
    lodged.click()
    expect(page.locator(".customs-rec-row").first).to_contain_text("Ref EX-E2E-1")
    assert_clean_page(page)
    page.context.close()


def test_a_period_link_opens_that_period(browser, app_url, excise_org):
    start = _months_back(1)
    page = _open(browser, app_url, excise_org, query=f"?period={start.isoformat()}")
    expect(page.locator(".customs-entry-head h3")).to_have_text(start.strftime("%B %Y"))
    page.context.close()


def test_historical_stock_can_be_classified_in_customs_settings(browser, app_url, excise_org):
    from app.core.db import db_session
    from app.core.db.models.step import Step
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from tests.product_outputs import declare_output

    db = db_session()
    org_id = uuid.UUID(excise_org["org_id"])
    name = "Retired Coastal Reserve Gin"
    output_id = declare_output(db, org_id, name)
    InventoryRepository(db).create_inventory_item(
        org_id, name, "14", "bottles", "final_product", source_output_id=output_id
    )
    step = db.query(Step).filter(Step.org_id == org_id, Step.outputs.contains([{"id": str(output_id)}])).one()
    step.outputs = []
    db.commit()

    page = _open(
        browser, app_url, excise_org, path=PAGE + "/settings", query=f"?output={output_id}", ready=".customs-product"
    )
    product = page.locator(".customs-product--focus", has_text=name)
    expect(product).to_be_visible()
    product.locator("[name=excise_category]").select_option("gin")
    product.locator("[name=pack_volume_ml]").fill("700")
    product.locator("[name=abv_fallback]").fill("40")
    product.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text=name)).to_contain_text("Ready")
    assert str(output_id) not in product.inner_text()
    assert_clean_page(page)
    page.context.close()


@pytest.mark.parametrize("viewport", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_saving_a_product_from_an_old_page_keeps_a_colleagues_change(browser, app_url, excise_org, viewport):
    """Somebody corrects the product type while the page is open; then both change the pack size."""
    from app.core.db import SessionLocal
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    def setup(**changes):
        with SessionLocal() as session:
            profile = session.query(AlcoholProductProfile).filter_by(org_id=uuid.UUID(excise_org["org_id"])).one()
            for field, value in changes.items():
                setattr(profile, field, value)
            session.commit()
            return profile.excise_category, profile.pack_volume_ml, profile.abv_percent

    size = {"width": viewport[0], "height": viewport[1]}
    page = _open(browser, app_url, excise_org, size, path=PAGE + "/settings", ready=".customs-product")
    product = page.locator(".customs-product", has_text=GIN)
    strength, pack = product.locator("[name=abv_fallback]"), product.locator("[name=pack_volume_ml]")
    save, said = product.get_by_role("button", name="Save"), product.locator(".customs-product__said")

    save.click()
    expect(said).to_have_text("You haven't changed anything for this product.")

    setup(excise_category="spirit_other")
    strength.fill("40")
    save.click()
    expect(page.locator(".customs-product--saved")).to_be_visible()
    assert setup() == ("spirit_other", Decimal("700.00"), Decimal("40.0000"))

    setup(pack_volume_ml=Decimal("750"))
    pack.fill("500")
    save.click()
    expect(said).to_contain_text(
        "Pack size is now 750 mL (it was 700 mL). Nothing was saved. Save again to use your version"
    )
    assert setup()[1] == Decimal("750.00")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    with page.expect_response(lambda r: r.request.method == "PUT") as saved:
        save.click()
    assert saved.value.ok
    assert setup() == ("spirit_other", Decimal("500.00"), Decimal("40.0000"))
    page.context.close()


def test_a_tab_opened_before_the_save_helper_existed_can_still_save_a_product(browser, app_url, excise_org):
    """Codex on !1077: Customs Entry was open during the deploy, and Settings is opened by its link, not a reload."""
    page = _open(browser, app_url, excise_org)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.evaluate("delete window.BizeEdits; window.__sameTab = true")
    page.get_by_role("link", name="Settings", exact=True).and_(page.locator("[href$='/customs/settings']")).click()
    product = page.locator(".customs-product", has_text=GIN)
    product.locator("[name=abv_fallback]").fill("41")
    product.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved [name=abv_fallback]")).to_have_value("41")
    assert page.evaluate("window.__sameTab"), "the page reloaded, so this proves nothing"
    assert errors == []
    page.context.close()


@pytest.mark.parametrize("viewport", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_a_setup_change_is_kept_and_said_beside_the_entry_line(browser, app_url, excise_org, viewport):
    size = {"width": viewport[0], "height": viewport[1]}
    page = _open(browser, app_url, excise_org, size, path=PAGE + "/settings", ready=".customs-product")
    product = page.locator(".customs-product", has_text=GIN)
    product.locator("[name=pack_volume_ml]").fill("750")
    product.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved")).to_be_visible()

    history = product.locator("[data-setup-history]")
    history.locator("summary").click()
    change = re.compile(r"\d{4}, .+: Pack size changed from 700 mL to 750 mL\.$")
    expect(history.locator("li").first).to_have_text(change)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    page.goto(PAGE)
    note = page.locator(".customs-entry-table tbody tr").first.locator("[data-setup-change]").first
    expect(note).to_have_text(change)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert_clean_page(page)

    page.get_by_role("button", name="Record as lodged").click()
    expect(page.locator(".customs-entry-head .customs-status")).to_contain_text("Lodged")
    expect(page.locator("[data-setup-change]")).to_have_count(0)
    page.context.close()


def test_settings_still_opens_when_the_answer_or_the_shared_script_is_from_before_the_history(
    browser, app_url, excise_org
):
    """Codex on !1083: during a deploy, today's page script can meet yesterday's answer or a cached common script."""
    # There has to be a history, or there is nothing for the old script to fail on.
    page = _open(browser, app_url, excise_org, path=PAGE + "/settings", ready=".customs-product")
    product = page.locator(".customs-product", has_text=GIN)
    product.locator("[name=pack_volume_ml]").fill("750")
    product.get_by_role("button", name="Save").click()
    expect(product.locator("[data-setup-history]")).to_be_visible()
    page.context.close()

    for old in ("answer", "script"):
        page = _open(browser, app_url, excise_org)
        if old == "answer":

            def before_the_history(route):
                body = route.fetch().json()
                for product in body["products"]:
                    del product["history"]
                route.fulfill(json=body)

            page.route("**/excise/products", before_the_history)
        else:
            page.evaluate("delete window.CustomsUI.setupChange")
            page.route("**/customs-common.js*", lambda route: route.fulfill(content_type="text/javascript", body=""))
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.get_by_role("link", name="Settings", exact=True).and_(page.locator("[href$='/customs/settings']")).click()
        product = page.locator(".customs-product", has_text=GIN)
        expect(product.get_by_role("button", name="Save")).to_be_visible()
        expect(page.locator("[data-setup-history]")).to_have_count(0)
        assert errors == []
        page.context.close()


@pytest.fixture
def two_products(excise_org):
    """The gin, and a vodka that has no product type yet."""
    from app.core.db import SessionLocal
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from tests.product_outputs import declare_output

    org_id = uuid.UUID(excise_org["org_id"])
    with SessionLocal() as session:
        output = declare_output(session, org_id, "Harbour Vodka", workflow="Harbour Vodka")
        session.add(
            AlcoholProductProfile(
                org_id=org_id, inventory_name="Harbour Vodka", output_id=output, product_type="spirits"
            )
        )
        session.commit()
    return excise_org


@pytest.mark.parametrize("viewport", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_saving_one_product_keeps_what_was_typed_for_another(browser, app_url, two_products, viewport):
    """CUSTOMS-KEEP-UNSAVED-ROWS: every row was drawn again after a save, so the gin's new size vanished."""
    from app.core.db import SessionLocal
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    size = {"width": viewport[0], "height": viewport[1]}
    page = _open(browser, app_url, two_products, size, path=PAGE + "/settings", ready=".customs-product")
    gin, vodka = (page.locator(".customs-product", has_text=name) for name in (GIN, "Harbour Vodka"))
    gin_pack = gin.locator("[name=pack_volume_ml]")
    gin_pack.fill("750")
    with SessionLocal() as colleague:
        colleague.query(AlcoholProductProfile).filter_by(
            org_id=uuid.UUID(two_products["org_id"]), inventory_name=GIN
        ).one().pack_volume_ml = Decimal("500")
        colleague.commit()

    vodka.locator("[name=excise_category]").select_option("spirit_other")
    vodka.locator("[name=pack_volume_ml]").fill("1000")
    vodka.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text="Harbour Vodka")).to_contain_text("Ready")
    expect(gin_pack).to_have_value("750")

    # It still knows what it showed when it was opened, so a colleague's change isn't undone unseen.
    gin.get_by_role("button", name="Save").click()
    expect(gin.locator(".customs-product__said")).to_contain_text("Pack size is now 500 mL (it was 700 mL).")
    gin.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text=GIN)).to_be_visible()
    expect(gin_pack).to_have_value("750")
    expect(page.locator(".customs-product")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.context.close()


def test_a_save_that_finishes_while_you_type_in_another_product_doesnt_interrupt(browser, app_url, two_products):
    page = _open(browser, app_url, two_products, path=PAGE + "/settings", ready=".customs-product")
    gin, vodka = (page.locator(".customs-product", has_text=name) for name in (GIN, "Harbour Vodka"))
    tariff = gin.locator("[name=tariff_item]")
    vodka.locator("[name=pack_volume_ml]").fill("1000")
    tariff.press_sequentially("99.4")
    vodka.evaluate("form => form.requestSubmit()")
    expect(page.locator(".customs-product--saved", has_text="Harbour Vodka")).to_be_visible()
    expect(tariff).to_be_focused()
    page.keyboard.type("5")
    expect(tariff).to_have_value("99.45")
    page.context.close()


def test_marking_one_product_not_alcohol_keeps_what_was_typed_for_another(browser, app_url, two_products):
    page = _open(browser, app_url, two_products, path=PAGE + "/settings", ready=".customs-product")
    gin, vodka = (page.locator(".customs-product", has_text=name) for name in (GIN, "Harbour Vodka"))
    gin.locator("[name=pack_volume_ml]").fill("750")
    vodka.locator("[name=pack_volume_ml]").fill("1000")  # its own typing goes: it isn't a drink
    vodka.get_by_role("button", name="Mark Harbour Vodka as not alcohol").click()
    page.get_by_role("button", name="It’s not alcohol").click()
    expect(vodka).to_contain_text("Left out of excise")
    expect(gin.locator("[name=pack_volume_ml]")).to_have_value("750")
    page.context.close()


def test_products_from_before_outputs_had_ids_each_keep_their_own_row(browser, app_url, two_products):
    """Codex on !1088: two of these have no id at all, so typing in one and saving another product lost a row."""
    page = _open(browser, app_url, two_products)

    def with_older_ones(route):
        body = route.fetch().json()
        blank = {**body["products"][0], "output_id": None, "profile_id": None, "workflow": "Old still"}
        blank |= {"history": [], "not_alcohol": None}
        body["products"] += [{**blank, "name": name} for name in ("Old Still A", "Old Still B", "Old Still B")]
        route.fulfill(json=body)

    page.route("**/excise/products", lambda r: with_older_ones(r) if r.request.method == "GET" else r.continue_())
    page.goto(PAGE + "/settings")
    rows = page.locator(".customs-product")
    expect(rows).to_have_count(5)
    second = page.locator(".customs-product", has_text="Old Still B").nth(1)
    second.locator("[name=pack_volume_ml]").fill("333")
    vodka = page.locator(".customs-product", has_text="Harbour Vodka")
    vodka.locator("[name=pack_volume_ml]").fill("1000")
    vodka.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text="Harbour Vodka")).to_be_visible()
    expect(rows).to_have_count(5)
    expect(page.locator(".customs-product", has_text="Old Still A")).to_have_count(1)
    expect(second.locator("[name=pack_volume_ml]")).to_have_value("333")
    drafts = rows.locator("[name=pack_volume_ml]").evaluate_all("all => all.filter(i => i.value === '333').length")
    assert drafts == 1
    page.context.close()


@pytest.mark.parametrize("viewport", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_a_colleague_marking_a_product_not_alcohol_shows_on_a_row_being_typed_in(
    browser, app_url, two_products, viewport
):
    """Codex on !1088: the kept row hid the mark and its Undo, so saving was refused with no way back."""
    from app.core.db import SessionLocal
    from app.core.db.models.user import User
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.compliant.modules.nz_alcohol import not_alcohol

    size = {"width": viewport[0], "height": viewport[1]}
    page = _open(browser, app_url, two_products, size, path=PAGE + "/settings", ready=".customs-product")
    gin, vodka = (page.locator(".customs-product", has_text=name) for name in (GIN, "Harbour Vodka"))
    pack = vodka.locator("[name=pack_volume_ml]")
    pack.fill("1000")
    org_id = uuid.UUID(two_products["org_id"])
    with SessionLocal() as colleague:
        product = colleague.query(AlcoholProductProfile).filter_by(org_id=org_id, inventory_name="Harbour Vodka").one()
        who = colleague.query(User).filter_by(org_id=org_id).first()
        not_alcohol.mark(colleague, org_id, product.output_id, who.id, confirmed=False)
        colleague.commit()

    gin.locator("[name=abv_fallback]").fill("41")
    gin.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text=GIN)).to_be_visible()
    expect(vodka).to_contain_text("so what you typed here isn’t saved")
    expect(vodka.locator(".customs-chip")).to_have_text("Not alcohol")
    expect(vodka.get_by_role("button", name="Save")).to_have_count(0)
    expect(pack).to_have_value("1000")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    vodka.get_by_role("button", name="Undo not alcohol for Harbour Vodka").click()
    expect(vodka.get_by_role("button", name="Save")).to_be_visible()
    expect(vodka).not_to_contain_text("Marked by")
    expect(pack).to_have_value("1000")
    vodka.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text="Harbour Vodka")).to_be_visible()
    expect(pack).to_have_value("1000")
    page.context.close()


@pytest.fixture
def unlinked_setup(excise_org):
    """The gin, a rum output with no setup yet, and a rum setup from before setups were linked to outputs."""
    from app.core.db import SessionLocal
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from tests.product_outputs import declare_output

    org_id = uuid.UUID(excise_org["org_id"])
    with SessionLocal() as session:
        output = declare_output(session, org_id, "Harbour Rum", workflow="Harbour Rum")
        old = AlcoholProductProfile(
            org_id=org_id, inventory_name="Old rum setup", product_type="spirits", pack_volume_ml=Decimal("700")
        )
        session.add(old)
        session.commit()
        return {**excise_org, "output": output, "setup": old.id}


def _colleague_links_it(org):
    from app.core.db import SessionLocal
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    with SessionLocal() as colleague:
        colleague.get(AlcoholProductProfile, org["setup"]).output_id = org["output"]
        colleague.commit()


def _save_the_gin(page):
    gin = page.locator(".customs-product", has_text=GIN)
    gin.locator("[name=abv_fallback]").fill("41")
    gin.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text=GIN)).to_be_visible()


@pytest.mark.parametrize("typed_in", ["Old rum setup", "From Harbour Rum"], ids=["the-setup", "the-output"])
def test_linking_a_setup_keeps_what_was_typed_in_either_row(browser, app_url, unlinked_setup, typed_in):
    """CUSTOMS-KEEP-DRAFT-ON-LINK: two rows became one, and only the first one's typing could survive."""
    page = _open(browser, app_url, unlinked_setup, path=PAGE + "/settings", ready=".customs-product")
    expect(page.locator(".customs-product")).to_have_count(3)
    page.locator(".customs-product", has_text=typed_in).locator("[name=pack_volume_ml]").fill("750")
    _colleague_links_it(unlinked_setup)
    _save_the_gin(page)

    expect(page.locator(".customs-product")).to_have_count(2)
    rum = page.locator(".customs-product", has_text="From Harbour Rum")
    expect(rum.locator("[name=pack_volume_ml]")).to_have_value("750")
    expect(rum.locator("[name=output_id]")).to_have_count(0)
    expect(rum).to_contain_text("was linked to its workflow output while you were typing")
    rum.locator("[name=excise_category]").select_option("rum")
    rum.get_by_role("button", name="Save").click()
    if typed_in != "Old rum setup":  # that row never showed the 700 the setup already had
        expect(rum.locator(".customs-product__said")).to_contain_text("Pack size is now 700 mL")
        rum.get_by_role("button", name="Save").click()
    saved = page.locator(".customs-product--saved", has_text="From Harbour Rum")
    expect(saved).to_contain_text("Ready")
    expect(saved.locator("[name=pack_volume_ml]")).to_have_value("750")
    expect(saved).not_to_contain_text("while you were typing")
    page.context.close()


@pytest.mark.parametrize("setup_name", ["A setup", "Z setup"])
def test_linking_a_setup_shows_its_output_wherever_each_row_was(browser, app_url, unlinked_setup, setup_name):
    """Codex on !1088: which row came first decided whether the draft was lost, or kept under the old name."""
    from app.core.db import SessionLocal
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    with SessionLocal() as session:
        session.get(AlcoholProductProfile, unlinked_setup["setup"]).inventory_name = setup_name
        session.commit()
    page = _open(browser, app_url, unlinked_setup, path=PAGE + "/settings", ready=".customs-product")
    page.locator(".customs-product", has_text=setup_name).locator("[name=pack_volume_ml]").fill("750")
    _colleague_links_it(unlinked_setup)
    _save_the_gin(page)
    expect(page.locator(".customs-product")).to_have_count(2)
    rum = page.locator(".customs-product", has_text="From Harbour Rum")
    expect(rum).to_contain_text("was linked to its workflow output while you were typing")
    expect(rum.locator("[name=pack_volume_ml]")).to_have_value("750")
    page.context.close()


@pytest.mark.parametrize("viewport", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_linking_a_setup_says_what_was_typed_in_both_rows(browser, app_url, unlinked_setup, viewport):
    size = {"width": viewport[0], "height": viewport[1]}
    page = _open(browser, app_url, unlinked_setup, size, path=PAGE + "/settings", ready=".customs-product")
    output = page.locator(".customs-product", has_text="From Harbour Rum")
    output.locator("[name=pack_volume_ml]").fill("500")
    output.locator("[name=excise_category]").select_option("rum")
    page.locator(".customs-product", has_text="Old rum setup").locator("[name=pack_volume_ml]").fill("750")
    _colleague_links_it(unlinked_setup)
    _save_the_gin(page)

    rum = page.locator(".customs-product", has_text="From Harbour Rum")
    expect(rum.locator("[name=pack_volume_ml]")).to_have_value("750")
    expect(rum.locator("[name=excise_category]")).to_have_value("rum")
    expect(rum).to_contain_text("You also typed 500 for pack size in the other row, which isn’t used.")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    rum.get_by_role("button", name="Save").click()
    expect(page.locator(".customs-product--saved", has_text="From Harbour Rum")).to_contain_text("Ready")
    page.context.close()


def test_a_linked_setup_that_is_also_marked_not_alcohol_keeps_what_was_typed(browser, app_url, unlinked_setup):
    from app.core.db import SessionLocal
    from app.core.db.models.user import User
    from app.features.compliant.modules.nz_alcohol import not_alcohol

    page = _open(browser, app_url, unlinked_setup, path=PAGE + "/settings", ready=".customs-product")
    page.locator(".customs-product", has_text="Old rum setup").locator("[name=pack_volume_ml]").fill("750")
    _colleague_links_it(unlinked_setup)
    org_id = uuid.UUID(unlinked_setup["org_id"])
    with SessionLocal() as colleague:
        who = colleague.query(User).filter_by(org_id=org_id).first()
        not_alcohol.mark(colleague, org_id, unlinked_setup["output"], who.id, confirmed=True)
        colleague.commit()
    _save_the_gin(page)
    rum = page.locator(".customs-product", has_text="From Harbour Rum")
    expect(rum).to_contain_text("Marked by")
    rum.get_by_role("button", name="Undo not alcohol for").click()
    expect(rum.get_by_role("button", name="Save")).to_be_visible()
    expect(rum.locator("[name=pack_volume_ml]")).to_have_value("750")
    page.context.close()


def test_settings_shows_lodging_limits_and_saves_the_stocktake_schedule(browser, app_url, excise_org):
    page = _open(browser, app_url, excise_org, path=PAGE + "/settings", ready="[data-lodging-eligibility]:not(:empty)")
    # The fixture's gin is its workflow output's product (NAMEID-EXCISE), already set up.
    gin = page.locator("[data-excise-products] .customs-product", has_text=GIN)
    expect(gin).to_have_count(1)
    expect(gin).to_contain_text("Ready")
    expect(gin.locator("select[name=output_id]")).to_have_count(0)
    expect(page.locator("[data-lodging-eligibility]")).to_contain_text("Duty over the last 12 months")
    expect(page.locator("#excise-frequency")).to_have_value("monthly")
    page.locator("#customs-stocktake-frequency").select_option("quarterly")
    with page.expect_response(lambda r: r.url.endswith("/api/compliant/nz-alcohol/excise/position")):
        page.locator("[data-stocktake-settings]").get_by_role("button", name="Save").click()
    expect(page.locator("[data-stocktake-next]")).to_contain_text("No stocktake yet")
    page.reload()
    page.locator("[data-lodging-eligibility]:not(:empty)").wait_for()
    expect(page.locator("#customs-stocktake-frequency")).to_have_value("quarterly")
    assert_clean_page(page)
    page.context.close()


def test_settings_with_no_workflow_outputs_says_there_are_no_products_yet(browser, app_url, excise_org):
    """The empty state, as an org with no workflow sees it: the products list comes back empty."""
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 1440, "height": 900})
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, excise_org["email"], excise_org["password"])

    def no_products(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "products": []})

    page.route("**/api/compliant/nz-alcohol/excise/products", no_products)
    page.goto(PAGE + "/settings")
    page.locator("[data-lodging-eligibility]:not(:empty)").wait_for()
    expect(page.locator("[data-excise-products]")).to_contain_text("No products yet")
    assert_clean_page(page)
    context.close()


def test_stock_moves_out_of_the_licensed_area_as_a_removal(browser, app_url, excise_org):
    page = _open(browser, app_url, excise_org, path=PAGE + "/stock", ready=".customs-place")
    expect(page.locator(".customs-place--inside")).to_contain_text("100 bottles")
    page.locator("#excise-location-name").fill("Sam's car")
    page.get_by_role("button", name="Add place").click()
    expect(page.locator("#excise-move-to option", has_text="Sam's car")).to_have_count(1)
    page.locator("#excise-move-qty").fill("6")
    page.locator("#excise-move-to").select_option(label="Sam's car (outside)")
    page.get_by_role("button", name="Move stock").click()
    expect(page.locator("[data-move-result]")).to_contain_text("removal on the entry")
    expect(page.locator(".customs-place--outside")).to_contain_text("6 bottles")
    assert_clean_page(page)
    page.context.close()


@pytest.mark.parametrize(
    "viewport",
    [{"width": 390, "height": 844}, {"width": 1440, "height": 900}, {"width": 1920, "height": 1080}],
    ids=["phone", "laptop", "wall"],
)
def test_the_entry_page_fits_each_width(browser, app_url, excise_org, viewport):
    """Tiles to copy from on a laptop; on a phone the same four figures read as a list."""
    page = _open(browser, app_url, excise_org, viewport=viewport)
    phone = viewport["width"] < 721
    expect(page.locator(".customs-summary" if phone else ".customs-tiles")).to_be_visible()
    expect(page.locator(".customs-tiles" if phone else ".customs-summary")).to_be_hidden()
    for region in (
        "[data-excise-periods]",
        "[data-excise-draft]",
        "[data-customs-position]",
        "[data-customs-records-link]",
    ):
        expect(page.locator(region)).to_have_count(1)
    expect(page.get_by_role("button", name="Record as lodged")).to_be_visible()
    overflow = page.evaluate("() => document.scrollingElement.scrollWidth - document.scrollingElement.clientWidth")
    assert overflow <= 1, f"scrolls sideways by {overflow}px at {viewport['width']}px"
    page.context.close()


@pytest.mark.parametrize(
    ("path", "ready"), [("/stock", ".customs-place"), ("/settings", "[data-lodging-eligibility]:not(:empty)")]
)
def test_stock_and_settings_fit_a_phone(browser, app_url, excise_org, path, ready):
    page = _open(browser, app_url, excise_org, viewport={"width": 390, "height": 844}, path=PAGE + path, ready=ready)
    overflow = page.evaluate("() => document.scrollingElement.scrollWidth - document.scrollingElement.clientWidth")
    assert overflow <= 1, f"{path} scrolls sideways by {overflow}px on a phone"
    assert_clean_page(page)
    page.context.close()


def test_after_a_change_to_six_monthly_the_months_not_filed_are_still_to_lodge(browser, app_url, excise_org):
    """The first month of a finished half-year was lodged monthly: the other five are the next entry."""
    from app.core.db import db_session
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.modules.nz_alcohol import excise

    org_id = uuid.UUID(excise_org["org_id"])
    start, end = excise.previous_period(excise.period_for(date.today(), "six_monthly")[0], "six_monthly")
    rest = excise.period_for(start, "monthly")[1]
    db = db_session()
    profile = db.query(ComplianceProfile).filter(ComplianceProfile.org_id == org_id).one()
    profile.settings = {**profile.settings, "excise_tracking_from": start.isoformat()}
    excise.lodge(db, org_id, start, "monthly", rest, None, None)
    db.commit()

    page = _open(browser, app_url, excise_org, query=f"?period={rest.isoformat()}")
    month = page.locator(".customs-entry-head h3")
    expect(month).to_have_text(rest.strftime("%B %Y"))
    # The frequency changes while the page is open: recording what it shows would take four more months with it.
    profile.settings = {**profile.settings, "excise_frequency": "six_monthly"}
    db.commit()
    page.get_by_role("button", name=re.compile("as lodged")).click()
    expect(
        page.locator("[data-compliant-error], [role=alert]").filter(has_text="Reload and check").first
    ).to_be_visible()
    # The refusal is the one error this page may log.
    logged = page.probe.console_errors
    assert len(logged) == 1 and "Reload and check" in logged[0]
    logged.clear()

    page.goto(PAGE)
    expect(month).to_have_text(excise.period_label(rest, end))
    chips = page.locator("[data-period]")
    expect(page.locator(f"[data-period='{start.isoformat()}']")).to_have_attribute("data-period-status", "lodged")
    expect(page.locator(f"[data-period='{rest.isoformat()}']")).to_contain_text("Overdue")
    expect(chips.filter(has_text=start.strftime("%B %Y"))).to_have_count(1)
    # One month has a sales estimate to compare with; five together don't.
    expect(page.get_by_text("Compare with the sales estimate")).to_have_count(0)
    page.get_by_role("button", name=re.compile("as lodged")).click()
    expect(page.locator(".customs-entry-head .customs-status")).to_contain_text("lodged")
    expect(month).to_have_text(excise.period_label(rest, end))
    assert_clean_page(page)
    page.context.close()


def test_switch_to_a_licence_with_no_current_entry(browser, app_url, excise_org):
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.modules.nz_alcohol import excise, premises
    from tests.test_customs_premises import licence_data

    db, org = db_session(), uuid.UUID(excise_org["org_id"])
    db.get(Organisation, org).multiple_sites_enabled = True
    profile = db.query(ComplianceProfile).filter_by(org_id=org).one()
    profile.settings = {**profile.settings, "excise_tracking_from": _months_back(5).isoformat()}
    old = premises.add_licence(
        db,
        org,
        licence_data(
            number="CCA-1",
            valid_from=_months_back(5).isoformat(),
            valid_until=(_months_back(3) - timedelta(days=1)).isoformat(),
        ),
    )
    premises.add_licence(db, org, licence_data(number="CCA-2", valid_from=_months_back(3).isoformat()))
    excise.lodge(db, org, _months_back(4), "monthly", date.today(), None, None, licence_id=old.id)
    db.commit()
    page = _open(browser, app_url, excise_org)
    expect(page.locator('[data-cca][aria-pressed="true"]')).to_contain_text("CCA-2")
    page.locator("[data-cca]").filter(has_text="CCA-1").click(timeout=3000)
    expect(page.locator(".customs-entry-head h3")).to_have_text(_months_back(5).strftime("%B %Y"))
    expect(page.locator('[data-cca][aria-pressed="true"]')).to_contain_text("CCA-1")
    assert_clean_page(page)
    page.context.close()


def test_explicit_link_outside_recent_periods(browser, app_url, excise_org):
    old = _months_back(15)
    page = _open(browser, app_url, excise_org, query=f"?period={old.isoformat()}")
    expect(page.locator(".customs-entry-head h3")).to_have_text(old.strftime("%B %Y"))
    assert_clean_page(page)
    page.context.close()
