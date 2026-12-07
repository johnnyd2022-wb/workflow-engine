"""IMG-COMPLIANT in the browser: Core's product photos on the Customs and NP3 pages.

Spec .agents/specs/img_compliant.md, AC6 (placeholder vs photo), AC9 (excise entry), AC10 (stock
rows), AC12 (picking the workflow) and AC15/AC16 (colliding names are told apart, ids never shown).
Two workflows make a gin with the same name, each with its own photo: identity is the workflow and
the lot, never the name. Photos are uploaded through Core's own API, and the lots are made by
completing real Production steps so their photos resolve through each lot's recorded batch.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from PIL import Image
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe, csrf_headers, login_through_ui

pytestmark = pytest.mark.e2e


def _months_back(n: int) -> date:
    today = date.today()
    serial = today.year * 12 + today.month - 1 - n
    return date(serial // 12, serial % 12 + 1, 1)


UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def _photo(color="darkgreen") -> bytes:
    out = BytesIO()
    Image.new("RGB", (120, 180), color).save(out, "JPEG")
    return out.getvalue()


def _no_ids_shown(page):
    """Rule 2: ids are for the API; nothing a person reads (text or a tooltip) is a UUID."""
    assert not UUID_TEXT.search(page.locator("body").inner_text())
    titles = page.locator("body [title]").evaluate_all("nodes => nodes.map(n => n.title)")
    assert not any(UUID_TEXT.search(t) for t in titles)


def _assert_loaded(locator):
    expect(locator).to_be_visible()
    locator.scroll_into_view_if_needed()
    expect(locator).to_have_js_property("complete", True)
    assert locator.evaluate("image => image.naturalWidth > 0")


def _workflow(page, name: str, output: str, photo: str | None) -> tuple[str, str]:
    headers = csrf_headers(page)
    made = page.request.post("/api/core/processes", headers=headers, data={"name": name})
    assert made.status == 201, made.text()
    pid = made.json()["id"]
    # The designer gives every output an id: the product's identity (NAMEID-EXCISE).
    step = page.request.post(
        f"/api/core/processes/{pid}/steps",
        headers=headers,
        data={
            "name": "Bottle",
            "step_number": 1,
            "outputs": [{"id": str(uuid.uuid4()), "name": output, "quantity": 1, "unit": "bottles"}],
        },
    )
    assert step.status == 201, step.text()
    if photo:
        upload = page.request.put(
            f"/api/core/processes/{pid}/product-image",
            headers=headers,
            multipart={"file": {"name": "gin.jpg", "mimeType": "image/jpeg", "buffer": _photo(photo)}},
        )
        assert upload.status == 200, upload.text()
    return pid, step.json()["id"]


def _output_id(pid: str):
    """Workflow ``pid``'s one final output id."""
    from app.core.db import db_session
    from app.core.db.models.step import Step

    (outputs,) = db_session().query(Step.outputs).filter(Step.process_id == uuid.UUID(pid)).one()
    return uuid.UUID(outputs[0]["id"])


def _make_batch(page, pid: str, output: str) -> str:
    """Run the workflow once: its final step makes a lot of ``output``. Returns the lot id."""
    headers = csrf_headers(page)
    batch = page.request.post("/api/core/executions", headers=headers, data={"process_id": pid})
    assert batch.status == 201, batch.text()
    eid = batch.json()["id"]
    step_id = page.request.get(f"/api/core/executions/{eid}").json()["execution_steps"][0]["id"]
    done = page.request.post(
        f"/api/core/executions/{eid}/steps/{step_id}/complete",
        headers=headers,
        data={"actual_inputs": [], "actual_outputs": [{"name": output, "quantity": 100, "unit": "bottles"}]},
    )
    assert done.status == 200, done.text()
    items = page.request.get("/api/core/inventory?type=final_product").json()["inventory_items"]
    return next(i["id"] for i in items if i["source_execution_id"] == eid)


@pytest.fixture()
def world(browser, app_url, fresh_user):
    """An NZ Alcohol org where two workflows make a gin with the same name, each with its own photo
    (both batches sold two months back, one partly returned), and a vodka without a photo."""
    from app.core.db import db_session
    from app.core.db.models.inventory_item import InventoryType
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.models.sales_return import SalesReturn
    from app.features.crm.models.xero_invoice import XeroInvoice

    tag = uuid.uuid4().hex[:6]
    gin, vodka = f"E2E Gin {tag}", f"E2E Plain Vodka {tag}"
    harbour, island = f"Harbour gin {tag}", f"Island gin {tag}"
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
    db.commit()

    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 1440, "height": 900})
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    page.goto("/compliant/nz-alcohol/customs/settings")
    harbour_pid, _ = _workflow(page, harbour, gin, photo="darkgreen")
    island_pid, _ = _workflow(page, island, gin, photo="darkblue")
    vodka_pid, _ = _workflow(page, f"Plain vodka {tag}", vodka, photo=None)
    # Each product's Customs profile is its workflow output (NAMEID-EXCISE): two gins, two profiles.
    for label, pid in ((gin, harbour_pid), (f"{island} – {gin}", island_pid), (vodka, vodka_pid)):
        db.add(
            AlcoholProductProfile(
                org_id=org_id,
                inventory_name=label,
                output_id=_output_id(pid),
                process_id=uuid.UUID(pid),
                product_type="spirits",
                pack_volume_ml=Decimal("700"),
                abv_percent=Decimal("44"),
                excise_category="gin",
            )
        )
    db.commit()
    lots = [uuid.UUID(_make_batch(page, pid, gin)) for pid in (harbour_pid, island_pid)]
    InventoryRepository(db).create_inventory_item(
        org_id=org_id, name=vodka, quantity="24", unit="bottles", inventory_type=InventoryType.FINAL_PRODUCT.value
    )

    sold_on = _months_back(2) + timedelta(days=9)
    for n, lot in enumerate(lots):
        invoice = XeroInvoice(
            org_id=org_id,
            xero_invoice_id=str(uuid.uuid4()),
            xero_tenant_id="e2e",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number=f"INV-E2E-PHOTO-{n}" if n else None,
            date=sold_on,
        )
        db.add(invoice)
        db.flush()
        db.add(
            SalesFifoAllocation(
                org_id=org_id,
                xero_invoice_id=invoice.xero_invoice_id,
                xero_line_key="l1",
                inventory_item_id=lot,
                product_name=gin,
                quantity=Decimal("12"),
                unit="bottles",
            )
        )
    db.add(
        SalesReturn(
            org_id=org_id,
            product_name=gin,
            quantity=Decimal("2"),
            unit="bottles",
            condition="resaleable",
            received_on=sold_on + timedelta(days=5),
            original_lot_id=lots[0],
            resulting_lot_id=lots[0],
        )
    )
    db.commit()
    yield {
        "page": page,
        "gin": gin,
        "vodka": vodka,
        "harbour": harbour,
        "island": island,
        "workflows": (harbour_pid, island_pid),
        "org_id": org_id,
    }
    context.close()


def _placeholder_only(frame):
    expect(frame).to_be_visible()
    expect(frame.locator("img")).to_have_count(0)


def test_ac6_ac12_same_named_gins_are_two_products_each_with_its_own_photo(world):
    page, gin, vodka = world["page"], world["gin"], world["vodka"]
    page.goto("/compliant/nz-alcohol/customs/settings")
    cards = page.locator("[data-excise-products] .customs-product")
    # Two workflows make it: two products (NAMEID-EXCISE), told apart by workflow, each its own photo.
    for workflow in (world["harbour"], world["island"]):
        card = cards.filter(has=page.locator(".customs-product__name", has_text=f"{workflow} – {gin}"))
        expect(card).to_have_count(1)
        _assert_loaded(card.locator(".product-image img"))
        expect(card.locator("select[name=output_id]")).to_have_count(0)
    _placeholder_only(cards.filter(has_text=vodka).locator(".product-image"))
    _no_ids_shown(page)
    assert_clean_page(page)


def test_a_legacy_profile_waits_for_its_workflow_output_then_shows_its_photo(world):
    """A profile saved by name only (before NAMEID-EXCISE) is never matched by name: it asks for its
    "Workflow – Output", and once picked it is that output's product, with its photo."""
    from app.core.db import db_session
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    page, tag = world["page"], uuid.uuid4().hex[:6]
    old = f"Old Tom {tag}"
    db = db_session()
    db.add(AlcoholProductProfile(org_id=world["org_id"], inventory_name=old, product_type="spirits"))
    db.commit()
    _workflow(page, f"Old recipe {tag}", old, photo="darkred")
    page.goto("/compliant/nz-alcohol/customs/settings")
    cards = page.locator("[data-excise-products] .customs-product")
    legacy = cards.filter(has=page.locator("select[name=output_id]"))
    expect(legacy).to_have_count(1)
    expect(legacy).to_contain_text("Needs its workflow output")
    _placeholder_only(legacy.locator(".product-image"))
    pick = legacy.get_by_label(f"Workflow output that {old} is")
    expect(pick.locator("option").first).to_have_text("Choose one…")
    _no_ids_shown(page)

    pick.select_option(label=old)
    legacy.get_by_label("Pack size in mL", exact=False).fill("700")
    legacy.get_by_role("button", name="Save").click()
    expect(page.locator("[data-excise-products] select[name=output_id]")).to_have_count(0)
    linked = page.locator("[data-excise-products] .customs-product").filter(
        has=page.locator(".customs-product__name", has_text=old)
    )
    expect(linked).to_have_count(1)
    expect(linked).to_have_class(re.compile(r"customs-product--saved"))
    _assert_loaded(linked.locator(".product-image img"))
    _no_ids_shown(page)
    assert_clean_page(page)


def test_ac9_excise_entry_shows_each_lots_own_photo_and_the_returns(world):
    page, gin = world["page"], world["gin"]
    page.goto("/compliant/nz-alcohol/customs")
    page.locator("[data-excise-draft] .customs-entry-head").first.wait_for()
    breakdown = page.locator("details.customs-breakdown")
    breakdown.locator("summary").click()
    # Two workflows' gins are two products (NAMEID-EXCISE): two lines, each with its workflow's photo.
    heads = [breakdown.locator("h4", has_text=f"{w} – {gin}") for w in (world["harbour"], world["island"])]
    for head in heads:
        _assert_loaded(head.locator(".product-image img"))
    assert len({head.locator("img").get_attribute("src") for head in heads}) == 2
    # Each line has one photo, so its lots don't repeat it: one removal per line.
    expect(breakdown.locator(".customs-breakdown__lots")).to_have_count(0)
    lots = breakdown.locator("h4 + ul > li")
    expect(lots).to_have_count(2)
    expect(lots.filter(has_text="Reference unavailable")).to_have_count(1)
    returned = page.locator("[data-excise-returns] li", has_text=gin)
    expect(returned).to_contain_text("2 bottles")
    _assert_loaded(returned.locator(".product-image img"))
    _no_ids_shown(page)
    assert_clean_page(page)


def test_ac10_ac15_stock_rows_follow_each_lots_batch_and_name_their_workflow(world):
    page, gin, vodka = world["page"], world["gin"], world["vodka"]
    page.goto("/compliant/nz-alcohol/customs/stock")
    rows = page.locator("[data-stock-places] .customs-place__list li")
    rows.first.wait_for()
    for workflow in (world["harbour"], world["island"]):
        row = rows.filter(has_text=f"{workflow} – {gin}")
        expect(row).to_have_count(1)
        _assert_loaded(row.locator(".product-image img"))
    _placeholder_only(rows.filter(has_text=vodka).locator(".product-image"))
    _no_ids_shown(page)
    assert_clean_page(page)


def test_ac6_ac15_np3_summary_lists_each_workflows_product_told_apart(world):
    page, gin, vodka = world["page"], world["gin"], world["vodka"]
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/compliant/nz-alcohol/food-safety")
    section = page.get_by_role("region", name="Products in this pack")
    expect(section).to_be_visible()
    for workflow in (world["harbour"], world["island"]):
        _assert_loaded(section.locator(".np3-product", has_text=f"{workflow} – {gin}").locator("img"))
    _placeholder_only(section.locator(".np3-product", has_text=vodka).locator(".product-image"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    _no_ids_shown(page)
    assert_clean_page(page)


def test_same_named_stock_without_photos_still_has_two_workflow_rows(world):
    page, gin = world["page"], world["gin"]
    for process_id in world["workflows"]:
        response = page.request.delete(f"/api/core/processes/{process_id}/product-image", headers=csrf_headers(page))
        assert response.ok, response.text()
    page.goto("/compliant/nz-alcohol/customs/stock")
    for workflow in (world["harbour"], world["island"]):
        row = page.locator("[data-stock-places] .customs-place__list li", has_text=f"{workflow} – {gin}")
        expect(row).to_have_count(1)
        _placeholder_only(row.locator(".product-image"))
    _no_ids_shown(page)
    assert_clean_page(page)


def test_colliding_product_names_keep_unique_fields_and_mark_the_saved_card(world):
    page = world["page"]
    tag = uuid.uuid4().hex[:6]
    _workflow(page, "First recipe", f"Dry Gin {tag}", photo=None)
    _workflow(page, "Second recipe", f"Dry-Gin {tag}", photo=None)
    page.goto("/compliant/nz-alcohol/customs/settings")
    cards = page.locator(".customs-product").filter(has_text=tag)
    expect(cards).to_have_count(2)
    ids = cards.evaluate_all(
        "cards => cards.flatMap(card => [...card.querySelectorAll('[id]'), card].map(el => el.id))"
    )
    assert len(set(ids)) == len(ids)
    second = cards.filter(has_text=f"Dry-Gin {tag}")
    second.get_by_label("Pack size in mL", exact=False).fill("700")
    second.get_by_role("button", name="Save").click()
    expect(second).to_have_class(re.compile(r"customs-product--saved"))
    expect(cards.filter(has_text=f"Dry Gin {tag}")).not_to_have_class(re.compile(r"customs-product--saved"))
    assert_clean_page(page)
