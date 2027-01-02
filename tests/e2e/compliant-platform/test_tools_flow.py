"""Compliant Tools page: real-browser fill -> submit -> rendered result.

Spec .agents/specs/compliant_tools.md AC19. The pure render logic is unit-tested
(tests/js/compliant-tools-render.test.js, AC16) and the served markup structurally
(tests/test_compliant_tools.py, AC17); this proves the whole thing actually works in a
browser for two representative calculators, plus the entitlement + retired-URL behaviour.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import attach_probe, login_through_ui

pytestmark = pytest.mark.e2e


def _numeric(text: str) -> float:
    return float(text.replace(",", "").replace("mL", "").replace("L", "").strip())


def _fill(page: Page, key: str, field: str, value) -> None:
    page.locator(f'form[data-calculator="{key}"] [name="{field}"]').fill(str(value))


def _submit(page: Page, key: str):
    form = page.locator(f'form[data-calculator="{key}"]')
    form.locator("button.ct-submit").click()
    return form.locator("xpath=following-sibling::*[@data-result]").locator(".ct-result")


def _open_original_calculators(page: Page) -> None:
    page.goto("/core/tools")
    page.get_by_text("Use the original calculators", exact=True).click()


def test_producer_dilution_and_repeated_loss_inputs(admin_page: Page, enable_profile):
    admin_page.goto("/core")
    expect(admin_page.locator('a[href="/core/tools"]')).to_have_count(0)
    assert admin_page.request.get("/core/tools").status == 404
    enable_profile(admin_page, industry_module="nz_alcohol")
    admin_page.reload()
    admin_page.locator('a[href="/core/tools"]').click()
    expect(admin_page.locator(".pc-banner")).to_be_visible()
    admin_page.locator('[data-id="dilution"] a').click()
    expect(admin_page.locator(".pc-output")).to_contain_text("12.882 L")
    expect(admin_page.locator(".pc-context")).to_contain_text("contraction")
    admin_page.locator("#pc-n0").fill("")
    expect(admin_page.locator("[data-copy]")).to_be_disabled()
    admin_page.locator(".pc-trail a").click()
    admin_page.locator('[data-id="yield-loss"] a').click()
    admin_page.locator('[data-step="1"]').click()
    admin_page.locator("#pc-n3").fill("10")
    expect(admin_page.locator(".pc-answer")).to_contain_text("83.79 L")


def test_ac19_dilution_flow_matches_worked_example(admin_page: Page, enable_profile):
    enable_profile(admin_page, industry_module="nz_alcohol")
    _open_original_calculators(admin_page)
    expect(admin_page.locator('form[data-calculator="dilution"]')).to_be_visible()

    admin_page.locator('form[data-calculator="dilution"] [name="solve_for"]').select_option("final_volume_ml")
    _fill(admin_page, "dilution", "starting_abv", 40)
    _fill(admin_page, "dilution", "starting_volume_ml", 1000)
    _fill(admin_page, "dilution", "final_abv", 20)
    result = _submit(admin_page, "dilution")

    expect(result).to_be_visible()
    values = result.locator(".ct-result-value").all_inner_texts()
    assert any(abs(_numeric(v) - 2000.0) < 0.5 for v in values), values
    expect(result.locator(".ct-disclaimer")).to_contain_text("hydrometer")


def test_ac19_standard_drinks_flow(admin_page: Page, enable_profile):
    enable_profile(admin_page, industry_module="nz_alcohol")
    _open_original_calculators(admin_page)
    _fill(admin_page, "standard_drinks", "volume_ml", 330)
    _fill(admin_page, "standard_drinks", "abv_pct", 5)
    result = _submit(admin_page, "standard_drinks")

    expect(result).to_be_visible()
    values = [_numeric(v) for v in result.locator(".ct-result-value").all_inner_texts()]
    assert any(abs(v - 1.3022) < 0.01 for v in values), values
    expect(result.locator(".ct-disclaimer")).to_contain_text("Food Standards Code")


def test_ac19_validation_error_renders_in_ui(admin_page: Page, enable_profile):
    enable_profile(admin_page, industry_module="nz_alcohol")
    _open_original_calculators(admin_page)
    admin_page.locator('form[data-calculator="dilution"] [name="solve_for"]').select_option("final_volume_ml")
    _fill(admin_page, "dilution", "starting_abv", 40)
    _fill(admin_page, "dilution", "starting_volume_ml", 1000)
    _fill(admin_page, "dilution", "final_abv", 900)  # > starting_abv -> 400

    form = admin_page.locator('form[data-calculator="dilution"]')
    form.locator("button.ct-submit").click()
    error = form.locator("xpath=following-sibling::*[@data-result]").locator(".ct-error")
    expect(error).to_be_visible()


def test_ac19_unsubscribed_org_gets_404_and_no_nav(browser, app_url, fresh_user):
    user = fresh_user()  # deliberately NOT granted the compliant subscription
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])

    resp = page.request.get("/core/tools")
    assert resp.status == 404, resp.status

    page.goto("/core/dashboard")
    assert page.locator('.sidebar a[href="/compliant"]').count() == 0
    context.close()


def test_ac19_old_dilution_url_is_gone(admin_page: Page):
    assert admin_page.request.get("/dilution-calculator").status == 404
    assert admin_page.request.post("/api/dilution-calculator/solve", data={}).status == 404


def test_bottle_loss_basis_preserves_inputs(admin_page: Page, enable_profile):
    enable_profile(admin_page, industry_module="nz_alcohol")
    page = admin_page
    page.goto("/core/tools?tool=bottle-yield")
    basis = page.get_by_label("Apply loss", exact=True)
    expect(basis).to_have_value("0")
    page.locator("#pc-n0").fill("7.14")
    page.locator('[data-unit="0"]').select_option("mL")
    answer = page.locator(".pc-answer strong")
    expect(answer).to_have_text("10")
    basis.select_option(label="Once per batch")
    expect(answer).to_have_text("9")
    expect(page.locator(".pc-output")).to_contain_text("Batch loss")
    expect(page.locator("#pc-n0")).to_have_value("7140")
    expect(page.locator('[data-unit="0"]')).to_have_value("mL")
    basis.select_option(label="Per bottle or can")
    expect(answer).to_have_text("10")


def test_spirit_temperature_modes_agree_with_api(admin_page: Page, enable_profile):
    from tests.e2e.conftest import csrf_headers

    page = admin_page
    enable_profile(page, industry_module="nz_alcohol")
    page.goto("/core/tools?tool=dilution")
    expect(page.locator('#pc-mode option[value="4"]')).to_have_count(1)
    page.select_option("#pc-mode", "4")
    for i, value in enumerate((65, 25, 20, 25, 40, 15)):
        page.fill(f"#pc-n{i}", str(value))
    out = page.locator(".pc-output")
    response = page.request.post(
        "/api/compliant/tools/dilution/solve",
        headers=csrf_headers(page),
        data=dict(
            solve_for="final_volume_ml",
            starting_volume_ml=20000,
            starting_abv=65,
            final_abv=40,
            sample_temp_c=25,
            bulk_temp_c=25,
            water_temp_c=15,
        ),
    )
    assert response.ok
    result = response.json()
    assert result["water_to_add_ml"] == pytest.approx(11926.305, abs=0.001)
    expect(out).to_contain_text(f"{result['water_to_add_ml'] / 1000:.3f} L")
    page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true})")
    page.locator("[data-copy]").click()
    assert "11.926" in page.locator(".pc-result textarea").input_value()
    page.fill("#pc-n1", "41")
    expect(page.locator(".pc-result textarea")).to_have_count(0)
    expect(page.locator("[data-copy]")).to_be_disabled()
    page.goto("/core/tools?tool=absolute-alcohol")
    page.select_option("#pc-mode", "3")
    for i, value in enumerate((65, 25, 20, 25)):
        page.fill(f"#pc-n{i}", str(value))
    expect(out).to_contain_text("12.601 LAL")
    expect(out).to_contain_text("63.293 % ABV")
