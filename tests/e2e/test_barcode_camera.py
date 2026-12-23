"""Barcode camera scan, driven through a real (fake) camera under the production CSP.

findings-index 341cb6a9 (`.agents/reports/e2e/coverage-index.md`): the typed and Enter paths
of /core/inventory/add/barcode were driven, the camera path was not. Reading the code showed
why it was worth driving: a browser without the native `BarcodeDetector` (Linux and Windows
Chromium, Firefox) falls back to ZXing, which the page used to `import()` from
cdn.jsdelivr.net. The enforced script policy (`script-src 'self' 'nonce-…'`, GL-S03) blocks
that, so on those browsers a scan could never decode.

Chromium can be given a fake camera, and `--use-file-for-fake-video-capture` makes the
camera show a video we generate here: a still EAN-13 barcode on a plain background, as over
a clean bench (the scanner once rated a frame by its top-left corner alone, and a blank corner
stopped it). No binary fixture is committed. These tests use a context WITHOUT `bypass_csp`,
so the page runs under the policy the app ships.
"""

from __future__ import annotations

import random

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import attach_probe, trust_test_certificate

# EAN-13 encoding tables (ISO/IEC 15420). Digit 1 picks the parity pattern of digits 2-7.
_L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
_G = ["0100111", "0110011", "0011011", "0100001", "0011101", "0111001", "0000101", "0010001", "0001001", "0010111"]
_R = ["1110010", "1100110", "1101100", "1000010", "1011100", "1001110", "1010000", "1000100", "1001000", "1110100"]
_PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]

WIDTH, HEIGHT = 640, 480
MODULE_PX = 4  # 95 modules * 4px = 380px of bars, centred, with a wide quiet zone either side
BAR_TOP, BAR_BOTTOM = 120, 360
FRAMES = 10

BARCODE = "5901234123457"  # a valid EAN-13 (check digit 7)


def _ean13_modules(code: str) -> str:
    """The 95-module bar pattern for a 13-digit EAN code, '1' = bar."""
    digits = [int(c) for c in code]
    check = (10 - (sum(digits[0:12:2]) + 3 * sum(digits[1:12:2])) % 10) % 10
    assert digits[12] == check, f"{code} is not a valid EAN-13 (check digit should be {check})"
    left = "".join((_L if p == "L" else _G)[d] for p, d in zip(_PARITY[digits[0]], digits[1:7], strict=True))
    right = "".join(_R[d] for d in digits[7:])
    return "101" + left + "01010" + right + "101"


def write_barcode_y4m(
    path, code: str, *, module_px=MODULE_PX, bars=(BAR_TOP, BAR_BOTTOM), ink=16, paper=235, blur_px=0, noise=0
) -> None:
    """A short YUV4MPEG2 video of `code` as bars of `ink` on `paper`; Chromium plays it as the camera."""
    modules = _ean13_modules(code)
    x0 = (WIDTH - len(modules) * module_px) // 2
    paper_row = bytes([paper]) * WIDTH
    bar_row = [paper] * WIDTH
    for i, m in enumerate(modules):
        if m == "1":
            start = x0 + i * module_px
            bar_row[start : start + module_px] = [ink] * module_px
    if blur_px:  # out of focus: average the neighbours, twice, so no hard edge is left
        for _ in range(2):
            window = [bar_row[max(0, x - blur_px) : x + blur_px + 1] for x in range(WIDTH)]
            bar_row = [sum(near) // len(near) for near in window]
    y_plane = bytearray()
    for row in range(HEIGHT):
        y_plane += bytes(bar_row) if bars[0] <= row < bars[1] else paper_row
    if noise:  # a grainy sensor in poor light
        rng = random.Random(1)
        y_plane = bytes(level + rng.randint(-noise, noise) for level in y_plane)
    chroma = bytes([128]) * (WIDTH // 2 * HEIGHT // 2)
    frame = b"FRAME\n" + bytes(y_plane) + chroma + chroma
    header = f"YUV4MPEG2 W{WIDTH} H{HEIGHT} F10:1 Ip A1:1 C420jpeg\n".encode()
    path.write_bytes(header + frame * FRAMES)


def test_the_generated_barcode_is_a_valid_ean13():
    modules = _ean13_modules(BARCODE)
    assert len(modules) == 95
    assert modules.startswith("101") and modules.endswith("101")
    assert modules[45:50] == "01010"


def _launch_with_camera(playwright, tmp_path_factory, **picture):
    video = tmp_path_factory.mktemp("barcode-camera") / "barcode.y4m"
    write_barcode_y4m(video, BARCODE, **picture)
    return playwright.chromium.launch(
        args=[
            trust_test_certificate(),
            "--use-fake-device-for-media-stream",
            "--use-fake-ui-for-media-stream",
            f"--use-file-for-fake-video-capture={video}",
        ]
    )


@pytest.fixture(scope="module")
def camera_browser(playwright, tmp_path_factory):
    """Chromium whose camera is a still EAN-13 barcode, with the permission prompt auto-accepted."""
    browser = _launch_with_camera(playwright, tmp_path_factory)
    yield browser
    browser.close()


def _scan_page(camera_browser, storage_state_path, app_url, init_script: str) -> Page:
    # No bypass_csp: the page runs under the policy production sends.
    context = camera_browser.new_context(
        base_url=app_url,
        ignore_https_errors=True,
        storage_state=storage_state_path,
        permissions=["camera"],
    )
    context.add_init_script(init_script)
    page = context.new_page()
    attach_probe(page)
    return page


def _expect_scanned(page: Page, value: str) -> None:
    """The scan result shows `value`; on failure say what the page logged (a CSP refusal reads here)."""
    try:
        expect(page.locator("#barcode-result-value")).to_have_text(value, timeout=30_000)
    except AssertionError as exc:
        raise AssertionError(f"no scan result {value!r}; page console errors: {page.probe.console_errors}") from exc


def test_camera_scan_decodes_a_barcode_with_the_zxing_fallback_under_the_production_csp(
    camera_browser, storage_state_path, app_url
):
    """No native BarcodeDetector (most desktop browsers): the bundled ZXing decoder must run.

    Failed before the fix: the fallback was imported from cdn.jsdelivr.net, which the enforced
    CSP refuses, so the page never showed a code and logged a CSP violation.
    """
    page = _scan_page(camera_browser, storage_state_path, app_url, "delete window.BarcodeDetector;")
    try:
        page.goto("/core/inventory/add/barcode")
        expect(page.locator("#barcode-camera-viewport")).to_be_visible()
        _expect_scanned(page, BARCODE)
        expect(page.locator("#barcode-continue-btn")).to_be_enabled()
        assert not [m for m in page.probe.console_errors if "Content Security Policy" in m], page.probe.console_errors
        # The fallback really was what decoded it: no native detector, and the bundled decoder is loaded.
        assert page.evaluate("typeof BarcodeDetector") == "undefined"
        assert page.evaluate("typeof window.ZXing") == "object"
    finally:
        page.context.close()


def test_camera_scan_uses_the_native_detector_when_the_browser_has_one(camera_browser, storage_state_path, app_url):
    """Where `BarcodeDetector` exists the scan loop uses it, and the result reaches the page."""
    stub = """
    window.BarcodeDetector = class {
      constructor() {}
      detect() { return Promise.resolve([{ rawValue: 'NATIVE-DETECTOR-1' }]); }
    };
    """
    page = _scan_page(camera_browser, storage_state_path, app_url, stub)
    try:
        page.goto("/core/inventory/add/barcode")
        _expect_scanned(page, "NATIVE-DETECTOR-1")
        expect(page.locator("#barcode-continue-btn")).to_be_enabled()
    finally:
        page.context.close()


@pytest.mark.parametrize(
    "picture",
    [
        pytest.param({"module_px": 2, "bars": (210, 250), "ink": 185}, id="small and faint"),
        pytest.param({"bars": (228, 252)}, id="between the rows the frame check samples"),
        pytest.param({"ink": 34, "paper": 45}, id="dim"),
    ],
)
def test_camera_scan_confirms_a_hard_but_readable_label(
    playwright, tmp_path_factory, storage_state_path, app_url, picture
):
    """The decoder reads each of these, so the page must let it, and five matching reads must be enough."""
    browser = _launch_with_camera(playwright, tmp_path_factory, **picture)
    try:
        page = _scan_page(browser, storage_state_path, app_url, "delete window.BarcodeDetector;")
        page.goto("/core/inventory/add/barcode")
        _expect_scanned(page, BARCODE)
    finally:
        browser.close()


@pytest.mark.parametrize(
    ("picture", "rest_ms"),
    [
        pytest.param({"blur_px": 20}, 900, id="badly blurred"),
        pytest.param({"bars": (0, 0), "paper": 60, "noise": 9}, 300, id="blank but grainy"),
    ],
)
def test_an_unreadable_picture_does_not_keep_the_phone_busy(
    playwright, tmp_path_factory, storage_state_path, app_url, picture, rest_ms
):
    """Decoding is slow on a phone. After a miss the page rests before the next attempt."""
    slow_miss = """
    window.__calls = [];
    window.BarcodeDetector = class {
      detect(canvas) {
        const call = { width: canvas.width, start: performance.now() };
        window.__calls.push(call);
        return new Promise((done) => setTimeout(() => { call.end = performance.now(); done([]); }, 150));
      }
    };
    """
    browser = _launch_with_camera(playwright, tmp_path_factory, **picture)
    try:
        page = _scan_page(browser, storage_state_path, app_url, slow_miss)
        page.goto("/core/inventory/add/barcode")
        expect(page.locator("#barcode-camera-viewport")).to_be_visible()
        page.wait_for_timeout(5000)
        calls = page.evaluate("window.__calls")
        # Each attempt tries the full frame, then two smaller copies.
        rests = [b["start"] - a["end"] for a, b in zip(calls, calls[1:], strict=False) if b["width"] == WIDTH]
        assert rests, f"expected at least two attempts, saw {calls}"
        assert min(rests) >= rest_ms, rests
    finally:
        browser.close()
