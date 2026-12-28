"""Stage 2: inventory write flow driven through the real UI.

The app's spine ends in an inventory quantity write, which the domain guards with a
required write-reason (see CLAUDE.md). This drives the manual-add page like a user and
confirms the item actually lands, then the unhappy path. Reaching the write through the
browser exercises the CSRF header, the SPA's API client, and the render — none of which a
unit test touches.
"""

import re
import uuid

import pytest
from playwright.sync_api import Page, expect

from app.core.utils.unit_conversion import CONVERSION_FACTORS
from tests.e2e.conftest import assert_clean_page, csrf_headers

pytestmark = pytest.mark.e2e


def _create_item(page, name: str, quantity=10) -> str:
    resp = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={"name": name, "quantity": quantity, "unit": "kg", "inventory_type": "raw_material"},
    )
    assert resp.status in (200, 201), f"create failed: {resp.status} {resp.text()}"
    body = resp.json()
    return body.get("id") or body.get("item", {}).get("id")


def test_manual_inventory_add_persists_and_shows(logged_in_page: Page):
    page = logged_in_page
    name = f"E2E Botanical {uuid.uuid4().hex[:8]}"

    page.goto("/core/inventory/add/manual")
    expect(page.locator("#add-inventory-name")).to_be_visible()

    # Assert cleanliness of the add page here, before submit. Not on the post-redirect
    # /core: submitting redirects while the add page's background /system-findings poll is
    # still in flight, and that navigation-cancelled fetch surfaces as a console error
    # that races the assertion. /core's own cleanliness is covered on a settled load by
    # test_pages_render — the right place for it. Here we assert the flow's real outcomes.
    assert_clean_page(page)

    page.locator("#add-inventory-name").fill(name)
    page.locator("#add-inventory-quantity").fill("12.5")
    page.locator("#add-inventory-unit").select_option("kg")
    page.locator("#add-inv-manual-submit-btn").click()

    # On success the page redirects to /core (add_manual.html) — the reliable success
    # signal; the toast is too fleeting to assert on without racing it.
    page.wait_for_url(re.compile(r"/core$"), timeout=15_000)

    # And it must actually be queryable afterwards — the write reached the database.
    listing = page.request.get("/api/core/inventory")
    assert listing.status == 200
    assert name in listing.text(), "added item is not in the inventory list"


def test_manual_inventory_add_rejects_zero_quantity(logged_in_page: Page):
    """Unhappy path: the domain rejects a non-positive quantity, and no row is written."""
    page = logged_in_page
    name = f"E2E ShouldNotExist {uuid.uuid4().hex[:8]}"

    page.goto("/core/inventory/add/manual")
    expect(page.locator("#add-inventory-name")).to_be_visible()

    page.locator("#add-inventory-name").fill(name)
    page.locator("#add-inventory-quantity").fill("0")
    page.locator("#add-inventory-unit").select_option("kg")
    page.locator("#add-inv-manual-submit-btn").click()

    # Give any (incorrect) write time to happen, then prove it did not.
    page.wait_for_timeout(1500)
    listing = page.request.get("/api/core/inventory")
    assert name not in listing.text(), "a zero-quantity item was written despite the guard"


def test_edit_inventory_item_persists(logged_in_page: Page):
    page = logged_in_page
    item_id = _create_item(page, f"E2E Edit {uuid.uuid4().hex[:8]}")
    new_name = f"E2E Edited {uuid.uuid4().hex[:8]}"

    resp = page.request.put(
        f"/api/core/inventory/{item_id}",
        headers=csrf_headers(page),
        data={"name": new_name, "quantity": 7, "quantity_seen": 10, "unit_seen": "kg", "unit": "kg"},
    )
    assert resp.status == 200, f"edit failed: {resp.status} {resp.text()}"
    assert new_name in page.request.get("/api/core/inventory").text(), "edit did not persist"


def test_adjust_inventory_quantity(logged_in_page: Page):
    """Quantity correction — a guarded write (MANUAL_API_UPDATE reason)."""
    page = logged_in_page
    item_id = _create_item(page, f"E2E Adjust {uuid.uuid4().hex[:8]}", quantity=10)

    resp = page.request.post(
        f"/api/core/inventory/{item_id}/adjust",
        headers=csrf_headers(page),
        data={"new_quantity": 3, "quantity_seen": 10, "unit_seen": "kg"},
    )
    assert resp.status in (200, 201), f"adjust failed: {resp.status} {resp.text()}"


def test_dispose_inventory_records_wastage(logged_in_page: Page):
    page = logged_in_page
    item_id = _create_item(page, f"E2E Wastage {uuid.uuid4().hex[:8]}", quantity=20)

    resp = page.request.post(
        "/api/core/inventory/wastage",
        headers=csrf_headers(page),
        data={
            "entries": [{"inventory_item_id": item_id, "quantity_wasted": 5, "reason": "expired stock"}],
            "idempotency_key": uuid.uuid4().hex,
        },
    )
    assert resp.status in (200, 201), f"wastage failed: {resp.status} {resp.text()}"
    wastage = page.request.get("/api/core/inventory/wastage")
    assert wastage.status == 200


def test_delete_inventory_item_removes_it(logged_in_page: Page):
    page = logged_in_page
    name = f"E2E DelItem {uuid.uuid4().hex[:8]}"
    item_id = _create_item(page, name)

    resp = page.request.delete(f"/api/core/inventory/{item_id}", headers=csrf_headers(page))
    assert resp.status in (200, 204), f"delete failed: {resp.status} {resp.text()}"
    assert name not in page.request.get("/api/core/inventory").text(), "deleted item still listed"


def _item_quantity(page, item_id: str) -> str | None:
    body = page.request.get("/api/core/inventory").json()
    for item in body["inventory_items"]:
        if item["id"] == item_id:
            return item["quantity"]
    return None


def test_out_of_stock_lists_zero_quantity_raw_materials(logged_in_page: Page):
    """AC8: out-of-stock lists EXACTLY the caller's zero-quantity raw materials — a nonzero
    raw material and a zero-quantity non-raw-material must each be absent, or "exactly"
    is unproven (test-evaluator round 2: the original test had no decoys)."""
    page = logged_in_page

    resp = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={
            "name": f"E2E OutOfStock {uuid.uuid4().hex[:8]}",
            "quantity": 3,
            "unit": "kg",
            "inventory_type": "raw_material",
        },
    )
    assert resp.status == 201, f"create failed: {resp.status} {resp.text()}"
    item_id = resp.json()["id"]

    adjust = page.request.post(
        f"/api/core/inventory/{item_id}/adjust",
        headers=csrf_headers(page),
        data={"new_quantity": 0, "quantity_seen": 3, "unit_seen": "kg"},
    )
    assert adjust.status == 200, f"adjust to zero failed: {adjust.status} {adjust.text()}"

    # Decoy 1: a raw material with nonzero stock — must NOT appear (proves the zero filter).
    nonzero_resp = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={
            "name": f"E2E InStock {uuid.uuid4().hex[:8]}",
            "quantity": 4,
            "unit": "kg",
            "inventory_type": "raw_material",
        },
    )
    assert nonzero_resp.status == 201, f"create failed: {nonzero_resp.status} {nonzero_resp.text()}"
    nonzero_id = nonzero_resp.json()["id"]

    # Decoy 2: a zero-quantity FINAL PRODUCT — must NOT appear (proves the type filter).
    final_product_resp = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={
            "name": f"E2E ZeroFinalProduct {uuid.uuid4().hex[:8]}",
            "quantity": 2,
            "unit": "kg",
            "inventory_type": "final_product",
        },
    )
    assert final_product_resp.status == 201, f"create failed: {final_product_resp.status} {final_product_resp.text()}"
    final_product_id = final_product_resp.json()["id"]
    fp_adjust = page.request.post(
        f"/api/core/inventory/{final_product_id}/adjust",
        headers=csrf_headers(page),
        data={"new_quantity": 0, "quantity_seen": 2, "unit_seen": "kg"},
    )
    assert fp_adjust.status == 200, f"adjust to zero failed: {fp_adjust.status} {fp_adjust.text()}"

    resp = page.request.get("/api/core/inventory/out-of-stock")
    assert resp.status == 200, f"out-of-stock failed: {resp.status} {resp.text()}"
    ids = [i["id"] for i in resp.json()["inventory_items"]]
    assert item_id in ids, "zeroed raw material did not appear in out-of-stock listing"
    assert nonzero_id not in ids, "a raw material with stock on hand appeared in out-of-stock"
    assert final_product_id not in ids, "a zeroed final product appeared in a raw-material-only listing"


def test_config_units_returns_allowed_units(logged_in_page: Page):
    """AC27: the units dropdown must mirror CONVERSION_FACTORS exactly (the single source
    of truth the validators use), not merely include a couple of expected values —
    test-evaluator round 2 caught that "kg" and "l" in values would pass even if the
    endpoint dropped or added units relative to the real table."""
    page = logged_in_page
    resp = page.request.get("/api/core/config/units")
    assert resp.status == 200, f"units failed: {resp.status} {resp.text()}"
    units = resp.json()["units"]
    values = {u["value"].lower() for u in units}
    assert values == set(CONVERSION_FACTORS.keys()), (
        f"units dropdown drifted from CONVERSION_FACTORS: got {values}, expected {set(CONVERSION_FACTORS.keys())}"
    )


def test_decode_barcode_is_deprecated_and_returns_410(logged_in_page: Page):
    """AC28: server-side barcode decoding was removed in favour of browser-side scanning,
    and the response must explain that (AC28's actual requirement), not merely carry some
    unspecified "error" key (test-evaluator round 2)."""
    page = logged_in_page
    resp = page.request.post(
        "/api/core/inventory/decode-barcode",
        headers=csrf_headers(page),
        data={"image": "irrelevant"},
    )
    assert resp.status == 410, f"expected 410 Gone, got {resp.status}: {resp.text()}"
    error = resp.json()["error"]
    assert "browser" in error.lower(), f"expected an explanation that decoding happens client-side, got: {error!r}"


def test_barcode_manual_entry_adds_an_item_the_lookup_then_finds(logged_in_page: Page):
    """Barcode add by typed entry (findings-index 2cc8fc78): type the code, continue, fill the form.
    This drives the lookup and the submit; it does not drive the camera/decode path, nor a
    scanner's Enter key (see the next test)."""
    page = logged_in_page
    name = f"E2E Barcode {uuid.uuid4().hex[:8]}"
    code = str(uuid.uuid4().int)[:13]

    page.goto("/core/inventory/add/barcode")
    expect(page.locator("#barcode-manual-input")).to_be_visible()

    # Control: the code is unknown before the add, so the lookup answering `exists` afterwards
    # can only be the write this test made.
    before = page.request.get(f"/api/core/inventory/barcode/{code}")
    assert before.status == 200, f"lookup failed: {before.status} {before.text()}"
    assert before.json() == {"exists": False}

    page.locator("#barcode-manual-input").fill(code)
    expect(page.locator("#barcode-continue-btn")).to_be_enabled()
    page.locator("#barcode-continue-btn").click()

    expect(page.locator("#barcode-step-form")).to_be_visible()
    expect(page.locator("#barcode-inv-barcode-display")).to_have_text(code)
    page.locator("#barcode-inv-name").fill(name)
    page.locator("#barcode-inv-quantity").fill("3")
    page.locator("#barcode-inv-unit").select_option("kg")
    page.get_by_role("button", name="Add Inventory Item").click()
    page.wait_for_url(re.compile(r"/core$"), timeout=15_000)

    after = page.request.get(f"/api/core/inventory/barcode/{code}")
    assert after.status == 200, f"lookup failed: {after.status} {after.text()}"
    body = after.json()
    assert body["exists"] is True, f"the barcode {code} was not stored with the item: {body}"
    assert body["product"]["name"] == name
    assert body["product"]["quantity"] == "3"


def test_barcode_enter_key_captures_the_code_and_continue_uses_it_without_the_field(logged_in_page: Page):
    """A keyboard-wedge scanner types the code and presses Enter. Enter must surface the code in
    the result preview, and Continue must then work from that captured code even once the
    field is empty, which is how a code that arrived by scan (never typed into the field) is
    carried to the form."""
    page = logged_in_page
    code = str(uuid.uuid4().int)[:13]

    page.goto("/core/inventory/add/barcode")
    expect(page.locator("#barcode-continue-btn")).to_be_disabled()
    page.locator("#barcode-manual-input").fill(code)
    page.locator("#barcode-manual-input").press("Enter")

    expect(page.locator("#barcode-result-preview")).to_be_visible()
    expect(page.locator("#barcode-result-value")).to_have_text(code)

    page.locator("#barcode-manual-input").fill("")
    expect(page.locator("#barcode-continue-btn")).to_be_enabled()
    page.locator("#barcode-continue-btn").click()

    expect(page.locator("#barcode-step-form")).to_be_visible()
    expect(page.locator("#barcode-inv-barcode-display")).to_have_text(code)


def _create_untracked_item(page, name: str, quantity=8, unit="kg") -> str:
    resp = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={
            "name": name,
            "quantity": quantity,
            "unit": unit,
            "inventory_type": "raw_material",
            "untracked": True,
            "notes": "found on the floor during stocktake",
        },
    )
    assert resp.status == 201, f"untracked create failed: {resp.status} {resp.text()}"
    body = resp.json()
    return body["id"] or body.get("item", {}).get("id")


def test_reconcile_matching_untracked_returns_untracked_items(logged_in_page: Page):
    """AC29: matching-untracked returns untracked items matching name+unit exactly — and,
    per test-evaluator round 2, must NOT return decoys with a different name or a
    different unit (an implementation returning every untracked item would otherwise
    still pass, since the original test had no negative case)."""
    page = logged_in_page
    name = f"E2E Untracked {uuid.uuid4().hex[:8]}"
    item_id = _create_untracked_item(page, name, quantity=8, unit="kg")
    # Decoys: same suffix so they'd collide under any substring/prefix matching bug.
    different_name_id = _create_untracked_item(page, f"{name} Different Name", quantity=8, unit="kg")
    different_unit_id = _create_untracked_item(page, name, quantity=8, unit="l")

    resp = page.request.get(f"/api/core/inventory/reconcile/matching-untracked?name={name}&unit=kg")
    assert resp.status == 200, f"matching-untracked failed: {resp.status} {resp.text()}"
    matches = resp.json()["matching_untracked"]
    match_ids = {m["id"] for m in matches}
    assert item_id in match_ids, "untracked item did not appear in matching-untracked"
    assert different_name_id not in match_ids, "a differently-named untracked item matched"
    assert different_unit_id not in match_ids, "a differently-unitted untracked item matched"

    # Both name and unit are required — an empty query returns nothing rather than everything.
    empty = page.request.get("/api/core/inventory/reconcile/matching-untracked")
    assert empty.status == 200
    assert empty.json()["matching_untracked"] == []


def test_reconcile_via_addition_maps_onto_untracked_item(logged_in_page: Page):
    """AC30: Path A adds stock and reduces the mapped untracked item's balance."""
    page = logged_in_page
    name = f"E2E Reconcile {uuid.uuid4().hex[:8]}"
    untracked_id = _create_untracked_item(page, name, quantity=8, unit="kg")

    resp = page.request.post(
        "/api/core/inventory/reconcile/via-addition",
        headers=csrf_headers(page),
        data={"name": name, "quantity": 5, "unit": "kg", "untracked_item_id": untracked_id},
    )
    assert resp.status == 201, f"reconcile via-addition failed: {resp.status} {resp.text()}"
    body = resp.json()
    # reconciled_amount/surplus are raw str(Decimal), not the trimmed quantity_to_api_str form.
    assert body["reconciled_amount"] == "5.0000", body
    assert _item_quantity(page, untracked_id) == "3", "untracked balance did not reduce by the reconciled amount"

    # Unhappy path: missing required fields → 400, nothing created. test-evaluator round 2:
    # the original test asserted only the status code, so an implementation that created a
    # row anyway (e.g. defaulting the missing name) would still have passed.
    listing_before = page.request.get("/api/core/inventory").json()["inventory_items"]
    count_before = len(listing_before)

    bad = page.request.post(
        "/api/core/inventory/reconcile/via-addition",
        headers=csrf_headers(page),
        data={"unit": "kg"},
    )
    assert bad.status == 400

    listing_after = page.request.get("/api/core/inventory").json()["inventory_items"]
    assert len(listing_after) == count_before, "a request missing required fields still created a row"

    # Unhappy path: malformed untracked_item_id → 400, and no row created either.
    bad_uuid = page.request.post(
        "/api/core/inventory/reconcile/via-addition",
        headers=csrf_headers(page),
        data={"name": name, "quantity": 1, "unit": "kg", "untracked_item_id": "not-a-uuid"},
    )
    assert bad_uuid.status == 400
    listing_after_uuid = page.request.get("/api/core/inventory").json()["inventory_items"]
    assert len(listing_after_uuid) == count_before, "a malformed untracked_item_id still created a row"


def test_wastage_rejects_over_deduction(logged_in_page: Page):
    """AC15: wasting more than is on hand is rejected, naming the on-hand quantity."""
    page = logged_in_page
    item_id = _create_item(page, f"E2E OverWaste {uuid.uuid4().hex[:8]}", quantity=5)

    resp = page.request.post(
        "/api/core/inventory/wastage",
        headers=csrf_headers(page),
        data={
            "entries": [{"inventory_item_id": item_id, "quantity_wasted": 10, "reason": "spoiled"}],
            "idempotency_key": uuid.uuid4().hex,
        },
    )
    assert resp.status == 400, f"expected 400, got {resp.status}: {resp.text()}"
    body = resp.json()
    assert body["success"] is False
    assert body["error_code"] == "VALIDATION_FAILED"
    assert any("exceeds available quantity" in e and "5" in e for e in body["errors"]), body["errors"]
    assert _item_quantity(page, item_id) == "5", "quantity mutated despite the rejected over-deduction"


def test_wastage_idempotent_replay_does_not_double_deduct(logged_in_page: Page):
    """AC17: replaying the same idempotency_key + payload returns the stored response and
    deducts exactly once, not once per replay."""
    page = logged_in_page
    item_id = _create_item(page, f"E2E IdemWaste {uuid.uuid4().hex[:8]}", quantity=20)
    key = uuid.uuid4().hex
    entries = [{"inventory_item_id": item_id, "quantity_wasted": 5, "reason": "spillage"}]

    first = page.request.post(
        "/api/core/inventory/wastage",
        headers=csrf_headers(page),
        data={"entries": entries, "idempotency_key": key},
    )
    assert first.status == 201, f"first wastage failed: {first.status} {first.text()}"
    assert first.json()["idempotent_replay"] is False
    assert _item_quantity(page, item_id) == "15", "first wastage did not deduct"

    replay = page.request.post(
        "/api/core/inventory/wastage",
        headers=csrf_headers(page),
        data={"entries": entries, "idempotency_key": key},
    )
    assert replay.status == 201, f"replay failed: {replay.status} {replay.text()}"
    assert replay.json()["idempotent_replay"] is True
    assert _item_quantity(page, item_id) == "15", "replay deducted a second time"

    # Same key, different payload → 409, no further deduction.
    mismatched = page.request.post(
        "/api/core/inventory/wastage",
        headers=csrf_headers(page),
        data={
            "entries": [{"inventory_item_id": item_id, "quantity_wasted": 1, "reason": "different"}],
            "idempotency_key": key,
        },
    )
    assert mismatched.status == 409, f"expected 409, got {mismatched.status}: {mismatched.text()}"
    assert mismatched.json()["error_code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert _item_quantity(page, item_id) == "15", "mismatched replay deducted"


def _create_lot(page, name: str, quantity, **fields) -> str:
    resp = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={"name": name, "quantity": quantity, "unit": "kg", "inventory_type": "raw_material", **fields},
    )
    assert resp.status in (200, 201), f"create lot failed: {resp.status} {resp.text()}"
    return resp.json()["id"]


def test_live_inventory_consolidates_lots_and_drills_into_a_lot(logged_in_page: Page):
    """Lots of the same item are one card with the summed stock; a lot opens its detail.

    Covers the live inventory page: one card per item (not one per lot) showing the total
    across lots and the lot count, the card opening a list of lots that carry tags (type,
    and the workflow when one is linked), a lot showing supplier / batch / dates / process /
    barcode plus its audit history, and a one-lot item opening straight on its lot.
    """
    page = logged_in_page
    tag = uuid.uuid4().hex[:8]
    name = f"E2E Juniper {tag}"
    workflow = f"E2E Gin {tag}"

    _create_lot(
        page,
        name,
        10,
        supplier="Alpha Botanicals",
        supplier_batch_number=f"A-{tag}",
        purchase_date="2026-08-01",
        expiry_date="2027-01-31",
        metadata={"producing_process_name": workflow},
    )
    _create_lot(
        page,
        name,
        7.5,
        supplier="Beta Growers",
        supplier_batch_number=f"B-{tag}",
        purchase_date="2026-09-01",
        expiry_date="2027-06-30",
    )
    solo_name = f"E2E Solo {tag}"
    _create_lot(page, solo_name, 3, supplier="Gamma Co", supplier_batch_number=f"G-{tag}")

    page.goto("/core/inventory/live")
    page.wait_for_load_state("networkidle")
    page.locator("#core2-inv-search").fill(tag)

    cards = page.locator(".core2-inv-card")
    expect(cards).to_have_count(2)
    card = cards.filter(has_text=name)
    expect(card).to_have_count(1)
    expect(card.locator(".core2-inv-card__qty")).to_have_text("17.5 kg")
    expect(card.locator(".core2-inv-card__count")).to_have_text("2 lots in stock")
    expect(card.locator(".core2-live-inv__pill").first).to_have_text("Raw")
    expect(page.locator("#core2-inv-result-count")).to_contain_text("2 items")

    sheet = page.locator("#core2-inv-sheet-overlay")
    card.click()
    expect(sheet).to_be_visible()
    expect(page.locator("#core2-inv-sheet-title")).to_have_text(name)
    expect(page.locator("#core2-inv-sheet-sub")).to_contain_text("17.5 kg in stock across 2 lots")
    lots = sheet.locator(".core2-inv-lot")
    expect(lots).to_have_count(2)
    expect(sheet.locator("#core2-inv-sheet-back")).to_be_hidden()

    # Earliest expiry first; only the lot linked to a workflow carries the workflow tag.
    expect(lots.nth(0)).to_contain_text(f"Batch A-{tag}")
    expect(lots.nth(0).locator(".core2-live-inv__pill--workflow")).to_have_text(workflow)
    expect(lots.nth(1)).to_contain_text(f"Batch B-{tag}")
    expect(lots.nth(1).locator(".core2-live-inv__pill--workflow")).to_have_count(0)

    lots.nth(0).click()
    detail = sheet.locator(".core2-inv-detail")
    expect(detail).to_be_visible()
    fields = {
        k.strip(): v.strip()
        for k, v in zip(detail.locator("dt").all_inner_texts(), detail.locator("dd").all_inner_texts(), strict=True)
    }
    assert list(fields) == ["Supplier", "Supplier batch", "Purchase date", "Expiry", "Process", "Barcode"]
    assert fields["Supplier"] == "Alpha Botanicals"
    assert fields["Supplier batch"] == f"A-{tag}"
    assert fields["Process"] == workflow
    assert fields["Purchase date"] != "—" and fields["Expiry"] != "—"
    expect(detail.locator(".core2-inv-detail__heading")).to_have_text("Audit history")
    history = detail.locator(".core2-inv-detail__history")
    expect(history).not_to_contain_text("Loading")

    # Back returns to the lot list; Escape closes the sheet.
    sheet.locator("#core2-inv-sheet-back").click()
    expect(sheet.locator(".core2-inv-lot")).to_have_count(2)
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()

    # One lot: no list to go back to, so the card opens straight on the lot.
    cards.filter(has_text=solo_name).click()
    expect(sheet.locator(".core2-inv-detail")).to_be_visible()
    expect(sheet.locator("#core2-inv-sheet-back")).to_be_hidden()
    expect(sheet.locator(".core2-inv-detail dd").nth(1)).to_have_text(f"G-{tag}")
    sheet.locator("#core2-inv-sheet-close").click()
    expect(sheet).to_be_hidden()
    assert_clean_page(page)

    # Source Map uses the same stock-line total and lot count as Live Inventory.
    page.goto("/core/sourcemap")
    page.wait_for_load_state("networkidle")
    page.locator("#sm-search-input").fill(tag)
    stock_card = page.locator(".sm-browse-card--inventory").filter(has_text=name)
    expect(stock_card).to_have_count(1)
    expect(stock_card.locator(".sm-browse-card__meta").first).to_have_text("17.5 kg")
    expect(stock_card.locator(".sm-browse-card__count")).to_have_text("2 lots in stock")
