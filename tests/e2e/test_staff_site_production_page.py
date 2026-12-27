"""Recording production for someone limited to one site, in a browser (S2S-SITES-STAFF): they start a batch there or
carry one on, pick from the stock there, and are asked nothing and shown nothing they would be refused.

The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.execution import Execution
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.org_role import OrgRole
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.process import Process
from app.core.db.models.process_step_document import ProcessStepDocument
from app.core.db.models.site import Site
from app.core.db.models.step import Step
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_staff_site_stock_page import (  # noqa: F401 -- fixture re-export
    BASE,
    SIZES,
    _clean_stock,
    _member,
    _shot,
    limited,
    user,
)
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

MAY_OPEN = ("/core/inventory/view", "/core/settings", "/core/record", "/core/flows/batches/start?")


@pytest.fixture()
def gin(limited, org, db):  # noqa: F811
    """A workflow of two steps, with a batch at the bond store, where this person works, and one at the main site."""
    role = db.query(OrgRole).filter(OrgRole.org_id == org.id, OrgRole.site_access_mode == "selected").one()
    role.permissions = [*role.permissions, "production.record"]
    process = Process(org_id=org.id, name="Orris gin")
    db.add(process)
    db.flush()
    for number, name in ((1, "Steep"), (2, "Bottle")):
        step = Step(
            org_id=org.id,
            process_id=process.id,
            step_number=number,
            position=number * 10000,
            name=name,
            inputs=[{"id": str(uuid4()), "name": "Orris", "quantity": "1", "unit": "kg"}] if number == 1 else [],
            outputs=[{"id": str(uuid4()), "name": f"Gin after {name}", "quantity": "4", "unit": "L"}],
        )
        db.add(step)
        db.flush()
        if number == 1:
            note = {"title": "How to steep", "content_markdown": "Slowly, and out of the sun."}
            db.add(ProcessStepDocument(org_id=org.id, process_id=process.id, step_id=step.id, **note))
    db.commit()
    process_id, main = process.id, db.query(Site.id).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    batches = [
        ExecutionRepository(db).create_execution(org.id, process_id, site_id=site).id
        for site in (UUID(limited["id"]), main)
    ]
    yield process_id, batches
    db.rollback()
    db.query(ProcessStepDocument).filter(ProcessStepDocument.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _watch(page):
    """What was refused and what broke. This organisation doesn't have the compliance module, so asking it for its
    prompts is a 404 for everyone, which the browser also puts on the console."""
    refused, errors = [], []
    prompts = "/api/compliant/capture-context"
    page.on(
        "response", lambda r: refused.append((r.status, r.url)) if r.status >= 400 and prompts not in r.url else None
    )
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on(
        "console", lambda m: errors.append(m.text) if m.type == "error" and prompts not in str(m.location) else None
    )
    return refused, errors


def _links_they_may_open(page):
    links = page.eval_on_selector_all(
        "a[href^='/']", "els => els.filter(e => e.offsetParent).map(e => e.getAttribute('href'))"
    )
    assert all(link == "/core" or link.startswith(MAY_OPEN) for link in links), links
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("size", SIZES)
def test_they_start_a_batch_and_carry_it_on(limited, gin, sales_page, org, db, size):  # noqa: F811
    process_id, (here, there) = gin
    page = sales_page
    refused, errors = _watch(page)
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    page.wait_for_load_state("networkidle")
    _shot(page, f"inventory-{size}")
    page.get_by_role("link", name="Record production").click()

    # One batch in progress, not the main site's, and it is counted once.
    expect(page.locator(".rs-batch")).to_have_count(1)
    expect(page.locator(".rs-batch")).to_have_attribute("href", re.compile(str(here)))
    expect(page.locator(".rs-workflow")).to_contain_text("1 in progress")
    page.wait_for_load_state("networkidle")
    _links_they_may_open(page)
    _shot(page, f"record-{size}")

    page.locator(".rs-workflow").click()
    # Their one site is already chosen, though it isn't the business's default, and the lots are the ones there.
    expect(page.locator("[data-site-select]")).to_have_value(str(limited["id"]))
    expect(page.locator(".exec-picker-card")).to_have_count(1)
    expect(page.locator(".exec-picker-card")).to_contain_text("Orris")
    expect(page.get_by_text("Slowly, and out of the sun.")).to_be_visible()
    page.wait_for_load_state("networkidle")
    _links_they_may_open(page)
    _shot(page, f"start-{size}")
    page.locator(".exec-picker-card").click()
    page.get_by_role("button", name="Confirm input", exact=True).click()
    page.locator("#batch-start-record-btn").scroll_into_view_if_needed()
    _shot(page, f"picked-{size}")
    page.locator("#batch-start-record-btn").click()
    page.locator("#batch-record-confirm-ok").click()
    page.wait_for_url(re.compile(r"/core/record\?recorded="))
    expect(page.locator("[data-rs-recorded]")).to_contain_text("step 2 of 2: Bottle")
    page.wait_for_load_state("networkidle")
    _shot(page, f"recorded-{size}")

    db.expire_all()
    (made,) = db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.name == "Gin after Steep")
    batch = db.get(Execution, made.source_execution_id)
    assert (str(made.site_id), str(batch.site_id)) == (limited["id"], limited["id"])

    page.get_by_role("link", name="Record Bottle").click()
    expect(page.locator("#exec-step-subtitle")).to_have_text("Step: Bottle")
    expect(page.locator("[data-site-select]")).to_have_count(0)  # this batch already has its site
    page.locator("#batch-start-record-btn").click()
    page.locator("#batch-record-confirm-ok").click()
    page.wait_for_url(re.compile(r"/core/record\?recorded="))
    expect(page.locator("[data-rs-recorded]")).to_contain_text("the batch is finished")
    page.wait_for_load_state("networkidle")
    assert refused == [] and errors == []


@pytest.fixture()
def second(gin, org, db):  # noqa: F811
    """A second site they work at, whose lot is past its date."""
    second = Site(org_id=org.id, name="Second store")
    db.add(second)
    db.flush()
    role_id = db.query(OrgRoleSite.role_id).filter(OrgRoleSite.org_id == org.id).scalar()
    db.add(OrgRoleSite(org_id=org.id, role_id=role_id, site_id=second.id))
    yesterday = date.today() - timedelta(days=2)
    old = {"name": "Orris", "quantity": "5", "unit": "kg", "supplier": "Second lot", "expiry_date": yesterday}
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.OPENING_BALANCE):
        db.add(InventoryItem(org_id=org.id, site_id=second.id, inventory_type="raw_material", **old))
        db.commit()
    return str(second.id)


@pytest.mark.parametrize("size", SIZES)
def test_with_two_sites_the_form_waits_for_which(limited, gin, second, sales_page, org, db, size):  # noqa: F811
    """And changing the site changes the lots. One there is past its date and says so."""
    page = sales_page
    refused, errors = _watch(page)
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/record")
    page.locator(".rs-workflow").click()
    picker = page.locator("[data-site-select]")
    expect(picker).to_have_value("")
    expect(page.locator("#execute-step-modal")).to_be_hidden()
    expect(page.locator("#batch-start-record-btn")).to_be_hidden()
    page.wait_for_load_state("networkidle")
    _shot(page, f"which-{size}")
    picker.select_option(value=second)
    expect(page.locator(".exec-picker-card")).to_have_count(1)
    expect(page.locator(".exec-picker-card")).to_contain_text("Second lot")
    expect(page.locator(".exec-picker-card")).to_contain_text("Expired")
    page.locator(".exec-picker-card").scroll_into_view_if_needed()
    _shot(page, f"expired-{size}")
    picker.select_option(label=limited["name"])
    expect(page.locator(".exec-picker-card")).not_to_contain_text("Second lot")
    expect(page.locator(".exec-picker-card")).to_have_count(1)
    picker.select_option(value=second)
    expect(page.locator(".exec-picker-card")).to_contain_text("Second lot")
    page.locator(".exec-picker-card").click()
    page.get_by_role("button", name="Confirm input", exact=True).click()
    page.locator("#batch-start-record-btn").click()
    page.locator("#batch-record-confirm-ok").click()
    page.wait_for_url(re.compile(r"/core/record\?recorded="))
    db.expire_all()
    made = db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.name == "Gin after Steep").one()
    assert str(made.site_id) == second
    assert refused == [] and errors == []


@pytest.mark.parametrize("size", SIZES)
def test_nothing_there_to_use_says_so_without_a_way_out_they_lack(limited, gin, sales_page, org, db, size):  # noqa: F811
    _process_id, (here, _there) = gin
    db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.name == "Orris").update(
        {"name": "Coriander"}, synchronize_session=False
    )
    db.commit()
    page = sales_page
    refused, errors = _watch(page)
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/record")
    page.locator(".rs-batch").click()
    expect(page.get_by_text("Nothing at this site matches this input.")).to_be_visible()
    expect(page.get_by_role("button", name="Add Missing Item")).to_have_count(0)
    page.wait_for_load_state("networkidle")
    _links_they_may_open(page)
    page.get_by_text("Nothing at this site matches this input.").scroll_into_view_if_needed()
    _shot(page, f"nothing-{size}")
    assert str(here) in page.url and refused == [] and errors == []


@pytest.mark.parametrize("size", SIZES)
def test_changing_site_asks_and_never_starts_two(limited, gin, second, sales_page, org, db, size):  # noqa: F811
    process_id, _batches = gin
    page = sales_page
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/record")
    page.locator(".rs-workflow").click()
    picker, sheet = page.locator("[data-site-select]"), page.get_by_role("dialog", name="Change where it’s made?")
    picker.select_option(label=limited["name"])
    expect(page.locator(".exec-picker-card")).to_have_count(1)
    when, amount = page.get_by_label("When did this step happen?"), page.locator(".execute-output-quantity-input").first
    page.wait_for_load_state("networkidle")
    when.fill("2026-01-02T03:04")
    amount.fill("3.5")

    picker.select_option(value=second)
    expect(sheet).to_be_visible()
    page.wait_for_timeout(400)  # the sheet rises
    _shot(page, f"ask-{size}")
    page.get_by_role("button", name="Keep this site").click()
    expect(picker).to_have_value(str(limited["id"]))
    expect(amount).to_have_value("3.5")

    picker.select_option(value=second)
    page.get_by_role("button", name="Change site").click()
    expect(page.locator(".exec-picker-card")).to_contain_text("Second lot")
    expect(amount).not_to_have_value("3.5")
    expect(when).to_have_value("2026-01-02T03:04")
    # Only the date changed since, and it stays: no need to ask.
    page.wait_for_load_state("networkidle")
    when.fill("2026-01-02T04:05")
    picker.select_option(label=limited["name"])
    expect(page.locator(".exec-picker-card")).not_to_contain_text("Second lot")
    expect(sheet).to_have_count(0)

    # The batch is created, then recording on it is refused: its site is settled, and the next try is the same batch.
    page.locator(".exec-picker-card").click()
    page.get_by_role("button", name="Confirm input", exact=True).click()
    refusal = {"status": 400, "content_type": "application/json", "body": '{"error": "Not this time"}'}
    page.route("**/complete", lambda route: route.fulfill(**refusal), times=1)
    for _attempt in range(2):
        page.locator("#batch-start-record-btn").click()
        page.locator("#batch-record-confirm-ok").click()
        if _attempt == 0:
            expect(page.get_by_text("Not this time").first).to_be_visible()
            expect(picker).to_be_disabled()
    page.wait_for_url(re.compile(r"/core/record\?recorded="))
    db.expire_all()
    sites = db.query(Execution.site_id).filter(Execution.org_id == org.id, Execution.process_id == process_id).all()
    assert len(sites) == 3 and sites.count((UUID(limited["id"]),)) == 2  # two from the start, and one more


def test_a_role_without_inventory_lands_on_recording(limited, gin, sales_page, org, db):  # noqa: F811
    role = db.query(OrgRole).filter(OrgRole.org_id == org.id, OrgRole.site_access_mode == "selected").one()
    role.permissions = ["production.view", "production.record"]
    db.commit()
    page = sales_page
    refused, errors = _watch(page)
    page.goto(f"{BASE}/core/record")
    page.wait_for_load_state("networkidle")
    _shot(page, "norole-desktop")
    page.locator(".rs-batch").click()
    expect(page.locator(".exec-picker-card")).to_contain_text("Orris")
    page.wait_for_load_state("networkidle")
    assert refused == [] and errors == []


@pytest.mark.parametrize("size", SIZES)
def test_retry_after_batch_advanced(limited, gin, sales_page, client, size):  # noqa: F811
    page = sales_page
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/record")
    page.locator(".rs-workflow").click()
    page.locator(".exec-picker-card").click()
    page.get_by_role("button", name="Confirm input", exact=True).click()
    reads, completions = [], []

    def read_batch(route):
        reads.append(route.request.url)
        if len(reads) == 1:
            route.fulfill(status=400, json={"error": "Could not load batch"})
            return
        batch = client.get(route.request.url.removeprefix(BASE)).get_json()
        for step in batch["execution_steps"]:
            step["status"] = "completed" if step["step_number"] == 1 else "ready"
        route.fulfill(json=batch)

    def complete(route):
        completions.append(route.request.url)
        route.fulfill(status=400, json={"error": "Wrong step"})

    page.route(re.compile(r"/executions/[\da-f-]+$"), read_batch)
    page.route("**/complete", complete)
    for attempt in range(2):
        page.locator("#batch-start-record-btn").click()
        page.locator("#batch-record-confirm-ok").click()
        if attempt == 0:
            expect(page.get_by_text("Could not load batch").first).to_be_visible()
    expect(page.get_by_text("Reopen the batch to see the current step.").first).to_be_visible()
    assert len(reads) == 2 and reads[0] == reads[1]
    assert not completions
    _shot(page, f"advanced-{size}")
