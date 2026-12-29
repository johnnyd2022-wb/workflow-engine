"""Scan a docket or a barcode on Stock transfers (S2S 7.1d, S2S-SITES-MOVES).

The camera is a canvas that shows a picture; everything after it is real: the docket's own QR code, the
app's ZXing decoder and the policy the page ships with.
"""

import os
from contextlib import contextmanager
from datetime import date
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.security.tenant_scope import unscoped
from tests.e2e.test_site_transfers import transfer_server  # noqa: F401
from tests.factories import DEFAULT_TEST_PASSWORD
from tests.test_site_operations import released  # noqa: F401
from tests.test_site_transfers import transfers  # noqa: F401
from tests.test_sites import flask_app, world  # noqa: F401

# ruff: noqa: F811

pytestmark = pytest.mark.e2e
SHOTS = os.environ.get("SCAN_SHOTS_DIR")

# Shows `window.__picture` (an image address), or nothing. Counts how many streams are still running.
CAMERA = """
delete window.BarcodeDetector;
window.__streams = [];
navigator.mediaDevices.getUserMedia = async () => {
  if (window.__refuse) throw new DOMException('no', 'NotAllowedError');
  const canvas = document.createElement('canvas');
  canvas.width = 640; canvas.height = 480;
  const pen = canvas.getContext('2d');
  const image = new Image();
  image.src = sessionStorage.getItem('picture') || '';
  setInterval(() => {
    pen.fillStyle = '#dde3e6'; pen.fillRect(0, 0, 640, 480);
    if (image.naturalWidth) pen.drawImage(image, 170, 90, 300, 300);
  }, 50);
  const stream = canvas.captureStream(20);
  window.__streams.push(stream);
  return stream;
};
"""
LIVE = "window.__streams.filter(s => s.getTracks().some(t => t.readyState === 'live')).length"


@pytest.fixture
def signed_in(browser, transfer_server):
    url, email, destination = transfer_server

    @contextmanager
    def open_(width=1440, height=900, touch=False, dark=False):
        context = browser.new_context(
            base_url=url, ignore_https_errors=True, viewport={"width": width, "height": height}, has_touch=touch,
            is_mobile=touch,
        )  # fmt: skip
        try:
            assert context.request.post("/auth/login", data={"email": email, "password": DEFAULT_TEST_PASSWORD}).ok
            context.add_init_script(CAMERA + ("localStorage.setItem('spa-theme', 'dark');" if dark else ""))
            page = context.new_page()
            page.problems = []
            page.on("pageerror", lambda error: page.problems.append(str(error)))
            page.on("console", lambda m: page.problems.append(m.text) if m.type == "error" else None)
            yield page
            assert page.problems == []
        finally:
            context.close()

    open_.destination = destination
    return open_


@pytest.fixture
def stock(transfers, db):
    with unscoped():
        item = db.get(InventoryItem, transfers[6])
        return {"id": str(item.id), "barcode": item.barcode, "batch": item.supplier_batch_number}


def _send(page, destination, stock, quantity="10", reference="DOCKET-7"):
    """Dispatch through the API, as the Move dialog does."""
    response = page.context.request.post(
        "/api/core/site-transfers",
        headers={"Idempotency-Key": str(uuid4())},
        data={
            "source_item_id": stock["id"], "destination_site_id": destination, "quantity": quantity,
            "carrier": "Courier", "consignment_reference": reference, "occurred_on": date.today().isoformat(),
            "approval": {
                "destination_activity": "storage", "authority": "same_legal_entity",
                "evidence_reference": "Registered licences",
            },
        },
    )  # fmt: skip
    assert response.status == 201, response.text()
    return response.json()["transfer"]["id"]


def _shot(page, name):
    if SHOTS:
        page.wait_for_timeout(400)  # let the sheet finish rising
        page.screenshot(path=f"{SHOTS}/{name}.png")


def _scan(page, code):
    page.get_by_role("button", name="Scan", exact=True).click()
    page.get_by_label("Barcode, batch or consignment reference").fill(code)
    page.keyboard.press("Enter")  # what a hand scanner sends after the code


def test_a_phone_camera_reads_the_docket_and_opens_that_delivery(signed_in, stock):
    with signed_in(390, 844, touch=True) as page:
        older = _send(page, signed_in.destination, stock, "4", "DOCKET-6")
        _send(page, signed_in.destination, stock)
        page.goto(f"/core/site-transfers/{older}/docket")
        picture = page.get_by_role("img", name="QR code that opens this delivery in biz-e").get_attribute("src")
        _shot(page, "docket-390")
        page.goto("/core/site-transfers")
        page.evaluate("picture => sessionStorage.setItem('picture', picture)", picture)

        page.get_by_role("button", name="Scan", exact=True).click()
        card = page.locator(f"[data-transfer-id='{older}']")
        expect(card).to_be_focused(timeout=15_000)
        expect(card).to_be_in_viewport()
        expect(page.locator("dialog[open]")).to_have_count(0)
        assert page.evaluate(LIVE) == 0  # the camera is off again
        _shot(page, "found-390")
        # Finding a delivery records nothing: the person still says what arrived.
        expect(card).to_contain_text("In transit")
        card.get_by_role("button", name="Received in full").click()
        expect(card).to_contain_text("Received")

        # The same code through the phone's own camera app: it opens the address.
        page.goto(f"/core/site-transfers?transfer={older}")
        expect(page.get_by_role("status").filter(has_text="already been received")).to_be_visible()
        expect(card).to_be_focused()
        assert page.url.endswith("/core/site-transfers")


def test_a_hand_scanner_finds_stock_then_asks_once_some_is_on_its_way(signed_in, stock):
    with signed_in() as page:
        page.goto("/core/site-transfers")
        _scan(page, stock["barcode"])
        expect(page.locator("[data-move-dialog]")).to_contain_text("House Gin")

        transfer = _send(page, signed_in.destination, stock)
        page.reload()
        _scan(page, stock["barcode"].lower())
        sheet = page.locator("[data-transfers-scan-sheet]")
        expect(sheet.get_by_role("button", name="Move House Gin")).to_be_visible()
        _shot(page, "choices-1440")
        sheet.get_by_role("button", name="Receive House Gin").click()
        expect(page.locator(f"[data-transfer-id='{transfer}']")).to_be_focused()

        _scan(page, "DOCKET-7")  # the paper's reference typed in: only the delivery has it
        expect(page.locator(f"[data-transfer-id='{transfer}']")).to_be_focused()


def test_scan_finds_a_delivery_outside_the_initial_list(signed_in, stock):
    with signed_in() as page:
        older = _send(page, signed_in.destination, stock, "4", "OLDER")
        _send(page, signed_in.destination, stock)

        def recent(route):
            response = route.fetch()
            body = response.json()
            body["transfers"] = [row for row in body["transfers"] if row["id"] != older]
            route.fulfill(response=response, json=body)

        page.route("**/api/core/site-transfers", recent)
        page.goto("/core/site-transfers")
        _scan(page, "older")
        expect(page.locator(f"[data-transfer-id='{older}']")).to_be_focused()


def test_scan_waits_for_both_lists_and_ignores_a_dismissed_lookup(signed_in, stock):
    with signed_in() as page:
        _send(page, signed_in.destination, stock)
        page.goto("/core/site-transfers")
        held = []
        page.route("**/api/core/site-transfers/options?scan=*", lambda route: held.append(route))
        with page.expect_response("**/api/core/site-transfers?scan=*"):
            _scan(page, stock["barcode"])
        sheet = page.locator("[data-transfers-scan-sheet]")
        expect(sheet).to_be_visible()
        page.keyboard.press("Escape")
        expect(sheet).to_be_hidden()
        with page.expect_response("**/api/core/site-transfers/options?scan=*"):
            held[0].continue_()
        expect(page.locator(".tr-card--found")).to_have_count(0)
        expect(page.locator("[data-move-dialog]")).to_be_hidden()


def test_an_unknown_code_says_so_and_can_be_tried_again(signed_in, stock):
    with signed_in() as page:
        page.goto("/core/site-transfers")
        _scan(page, "9999")
        sheet = page.locator("[data-transfers-scan-sheet]")
        expect(sheet.get_by_role("status")).to_have_text("Nothing on the way or in stock matches 9999.")
        _shot(page, "unknown-1440")
        sheet.get_by_label("Barcode, batch or consignment reference").fill(stock["batch"])
        sheet.get_by_role("button", name="Find").click()
        expect(page.locator("[data-move-dialog]")).to_contain_text("House Gin")


def test_a_docket_of_another_business_opens_nothing(signed_in):
    with signed_in() as page:
        page.goto(f"/core/site-transfers?transfer={uuid4()}")
        expect(page.get_by_role("alert")).to_have_text("That docket doesn’t match a delivery of yours.")
        page.problems[:] = [p for p in page.problems if "404" not in p]


def test_without_a_camera_the_code_can_be_typed(signed_in):
    with signed_in(390, 844, touch=True) as page:
        page.goto("/core/site-transfers")
        page.evaluate("window.__refuse = true")
        page.get_by_role("button", name="Scan", exact=True).click()
        sheet = page.locator("[data-transfers-scan-sheet]")
        expect(sheet.get_by_role("status")).to_contain_text("The camera isn’t available")
        expect(sheet.get_by_label("Barcode, batch or consignment reference")).to_be_visible()
        _shot(page, "nocamera-390")


def test_closing_the_sheet_turns_the_camera_off(signed_in):
    with signed_in(390, 844, touch=True) as page:
        page.goto("/core/site-transfers")
        page.get_by_role("button", name="Scan", exact=True).click()
        expect(page.locator("[data-scan-view]")).to_be_visible()
        assert page.evaluate(LIVE) == 1
        page.get_by_role("button", name="Close").click()
        expect(page.locator("dialog[open]")).to_have_count(0)
        assert page.evaluate(LIVE) == 0


@pytest.mark.parametrize(("width", "height"), [(390, 844), (1280, 800), (1440, 900)])
@pytest.mark.parametrize("dark", [False, True])
def test_the_sheet_fits(signed_in, stock, width, height, dark):
    with signed_in(width, height, touch=width == 390, dark=dark) as page:
        _send(page, signed_in.destination, stock)
        page.goto("/core/site-transfers")
        page.get_by_role("button", name="Scan", exact=True).wait_for()
        name = f"{'dark' if dark else 'light'}-{width}"
        _shot(page, "page-" + name)
        page.get_by_role("button", name="Scan", exact=True).click()
        if width != 390:
            page.get_by_role("button", name="Use the camera").click()
        expect(page.locator("[data-scan-view]")).to_be_visible()
        page.evaluate("Promise.all(document.getAnimations().map(a => a.finished))")
        find = page.get_by_role("button", name="Find").bounding_box()
        assert find["height"] < 60  # its word stays on one line
        box = page.locator("[data-transfers-scan-sheet]").bounding_box()
        assert box["x"] >= 0 and box["y"] >= 0 and abs(box["y"] + box["height"] - height) <= 1
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        _shot(page, "sheet-" + name)


def test_hidden_while_camera_permission_is_pending_needs_a_fresh_start(signed_in):
    with signed_in() as page:
        page.goto("/core/site-transfers")
        page.evaluate("""() => {
          const get = navigator.mediaDevices.getUserMedia;
          window.decodes = 0;
          window.BarcodeDetector = class { detect() { window.decodes++; document.body.dataset.decoded = "yes"; return []; } };
          navigator.mediaDevices.getUserMedia = () => new Promise(resolve => {
            window.grant = () => { navigator.mediaDevices.getUserMedia = get; resolve(get()); };
          });
        }""")
        page.get_by_role("button", name="Scan", exact=True).click()
        camera = page.locator("[data-scan-camera]")
        camera.click()
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', {value: true, configurable: true});
          document.dispatchEvent(new Event('visibilitychange'));
          window.grant();
        }""")
        assert page.evaluate("window.__streams.length") == 1
        assert page.evaluate(LIVE) == 0
        assert page.locator("[data-scan-view] video").evaluate("v => v.srcObject === null")
        page.evaluate("""() => {
          delete document.hidden;
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        expect(camera).to_be_visible()
        assert page.evaluate("window.decodes") == 0
        assert page.evaluate(LIVE) == 0
        camera.click()
        expect(page.locator("body")).to_have_attribute("data-decoded", "yes")
        assert page.evaluate(LIVE) == 1
