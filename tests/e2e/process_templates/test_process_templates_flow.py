"""E2E coverage for the industry process template catalogue
(.agents/specs/process_templates.md).

Unit/API-level coverage (capability policy, provenance string, tenant isolation,
execution lineage, sample_only override, analytics events) already lives in
tests/test_process_templates.py -- 27 green tests. This file proves the same feature
through a real browser: the chooser a user actually clicks, the catalogue page they
browse, and the wizard page they land on after copying a template. It does not
re-derive the service/repository-layer assertions the unit suite already owns.

Covers:
- AC1: the scratch/template chooser at /core/flows/create/start.
- AC2, AC3: an org without Compliant enabled sees an empty catalogue and cannot obtain
  a real template id for a family it isn't permitted.
- AC5, AC10, AC12: the catalogue page lists template cards, family filtering narrows
  them, and the preview panel shows the advisory string.
- AC6, AC13: copying a template lands the browser on the wizard summary page with the
  copied process's step visible.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from app.features.process_templates.catalog.registry import TEMPLATE_CUSTOMISE_ADVISORY
from tests.e2e.conftest import assert_clean_page, csrf_headers

pytestmark = pytest.mark.e2e

_DISTILLERY_TEMPLATE_ID = "distillery_receive_ingredient_lot"
_DISTILLERY_TEMPLATE_NAME = "Receive ingredient lot"
_DISTILLERY_OUTPUT_NAME = "Raw material lot"


# --------------------------------------------------------------------------------------
# AC1: scratch/template chooser.
# --------------------------------------------------------------------------------------


def test_ac1_chooser_renders_both_choices_at_its_own_url(logged_in_page: Page):
    page = logged_in_page
    response = page.goto("/core/flows/create/start")
    assert response is not None and response.status == 200

    scratch_link = page.get_by_role("link", name="Start from scratch")
    template_link = page.get_by_role("link", name="Start from a template")
    expect(scratch_link).to_be_visible()
    expect(template_link).to_be_visible()

    # The scratch card must point at the existing, unmodified wizard entry route --
    # not a variant of it -- per the spec's AC1 regression note.
    assert scratch_link.get_attribute("href") == "/core/flows/create"
    assert template_link.get_attribute("href") == "/core/flows/create/template-catalog"
    assert_clean_page(page)


def test_ac1_scratch_card_reaches_the_unmodified_wizard_entry(logged_in_page: Page):
    """Positive control for the AC1 regression this feature caused during build: the
    chooser's scratch link must still land on the wizard's normal fresh-start page,
    exactly like a bare GET /core/flows/create always has."""
    page = logged_in_page
    page.goto("/core/flows/create/start")
    page.get_by_role("link", name="Start from scratch").click()
    page.wait_for_url(re.compile(r"/core/flows/create/process-overview"))
    assert "fresh=1" in page.url


# --------------------------------------------------------------------------------------
# AC2, AC3: capability gating -- an org without Compliant enabled.
# --------------------------------------------------------------------------------------


def test_ac2_org_without_compliant_sees_empty_catalogue(no_compliant_page: Page):
    page = no_compliant_page
    response = page.goto("/core/flows/create/template-catalog")
    assert response is not None and response.status == 200

    api_resp = page.request.get("/api/core/process-templates")
    assert api_resp.status == 200
    body = api_resp.json()
    assert body["families"] == []
    assert body["templates"] == []

    expect(page.locator("[data-pt-empty]")).to_be_visible()
    expect(page.locator("[data-pt-card-grid]")).to_be_empty()
    # Only the "All available templates" chip -- no family leaked to an unpermitted org.
    expect(page.locator("[data-pt-family-filters] .pt-family-chip")).to_have_count(1)
    assert_clean_page(page)


def test_ac3_direct_template_id_404s_for_org_without_permitted_family(no_compliant_page: Page):
    """A real catalogue id for a family this org isn't permitted cannot be obtained by
    manipulating the URL directly -- the client-side leak this feature explicitly
    guards against."""
    page = no_compliant_page
    resp = page.request.get(f"/api/core/process-templates/{_DISTILLERY_TEMPLATE_ID}")
    assert resp.status == 404


def test_ac6_copy_404s_for_org_without_permitted_family(no_compliant_page: Page):
    """Same tenant-boundary rule as AC3, proven against the mutating copy endpoint
    itself, not just the read-only detail route -- a client cannot obtain an
    inapplicable-family template by skipping straight to POST .../copy either."""
    page = no_compliant_page
    resp = page.request.post(
        f"/api/core/process-templates/{_DISTILLERY_TEMPLATE_ID}/copy",
        headers=csrf_headers(page),
    )
    assert resp.status == 404


# --------------------------------------------------------------------------------------
# AC5, AC10, AC12: catalogue page, family filter, preview advisory.
# --------------------------------------------------------------------------------------


def test_ac12_catalogue_page_lists_cards_for_a_compliant_org(compliant_page: Page):
    page = compliant_page
    response = page.goto("/core/flows/create/template-catalog")
    assert response is not None and response.status == 200

    expect(page.locator("[data-pt-empty]")).to_be_hidden()
    card = page.get_by_role("button", name=re.compile(_DISTILLERY_TEMPLATE_NAME))
    expect(card).to_be_visible()
    assert_clean_page(page)


def test_ac5_family_filter_narrows_the_card_grid(compliant_page: Page):
    """Asserts both directions — test-evaluator finding: only checking that the
    Distillery card disappears would still pass if the filter simply cleared every
    card regardless of family (a "filter" that hides everything narrows a
    Distillery-only search too). The Winery card staying visible is what proves this
    is a real family filter, not a blanket clear.
    """
    page = compliant_page
    page.goto("/core/flows/create/template-catalog")
    expect(page.get_by_role("button", name=re.compile(_DISTILLERY_TEMPLATE_NAME))).to_be_visible()

    page.locator("[data-pt-family-filters]").get_by_role("button", name="Winery / Vineyard").click()
    expect(page.get_by_role("button", name=re.compile(_DISTILLERY_TEMPLATE_NAME))).to_have_count(0)
    expect(page.get_by_role("button", name=re.compile("Grape intake"))).to_be_visible()


def test_ac5_unknown_family_filter_returns_empty_list_not_400(compliant_page: Page):
    """The filter is a UI convenience, not a validated enum boundary: a family value
    that doesn't exist in the catalogue narrows to nothing rather than erroring, so a
    stale/mistyped `?family=` query never breaks the page."""
    page = compliant_page
    resp = page.request.get("/api/core/process-templates?family=not_a_real_family")
    assert resp.status == 200
    body = resp.json()
    assert body["templates"] == []
    # The org's own permitted families are still reported -- the filter narrows
    # templates, it does not change which families this org may see.
    assert len(body["families"]) == 3


def test_ac10_preview_panel_shows_the_fixed_customise_advisory(compliant_page: Page):
    """Compares against a literal copy of the wording, not the imported
    `TEMPLATE_CUSTOMISE_ADVISORY` constant — test-evaluator finding: importing the
    production constant as "expected" makes a wording corruption move expected and
    actual together, so the test can never fail no matter what the string says.
    """
    expected_advisory = (
        "This template accelerates setup. It is not legal, food-safety, Customs, or Council "
        "advice — review and customise every label, unit and prompt against your own SOPs and "
        "regulatory obligations before use."
    )
    page = compliant_page
    page.goto("/core/flows/create/template-catalog")
    page.get_by_role("button", name=re.compile(_DISTILLERY_TEMPLATE_NAME)).click()

    expect(page.get_by_role("heading", name=_DISTILLERY_TEMPLATE_NAME)).to_be_visible()
    expect(page.locator("[data-pt-preview-body]")).to_contain_text(expected_advisory)


# --------------------------------------------------------------------------------------
# AC6, AC13: copy a template, land on the wizard summary with its step visible.
# --------------------------------------------------------------------------------------


def test_ac13_using_a_template_lands_on_wizard_summary_with_the_copied_step(compliant_page: Page):
    page = compliant_page
    page.goto("/core/flows/create/template-catalog")
    page.get_by_role("button", name=re.compile(_DISTILLERY_TEMPLATE_NAME)).click()
    expect(page.locator("[data-pt-preview-body]")).to_contain_text(TEMPLATE_CUSTOMISE_ADVISORY)

    page.get_by_role("button", name="Use this template").click()
    page.wait_for_url(re.compile(r"/core/flows/create/summary\?id="))

    process_id = re.search(r"id=([0-9a-f-]+)", page.url).group(1)

    # The copy is a draft org-owned process -- proven at the API level (AC6's provenance
    # string is already unit-tested); here we only need enough to anchor the browser
    # assertion below to the process the click actually created.
    get_resp = page.request.get(f"/api/core/processes/{process_id}")
    assert get_resp.status == 200
    assert get_resp.json()["is_draft"] is True

    panel = page.locator("#flow-compliance-panel")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text(_DISTILLERY_TEMPLATE_NAME)
    expect(panel).to_contain_text(_DISTILLERY_OUTPUT_NAME)
    assert_clean_page(page)


# --------------------------------------------------------------------------------------
# AC7: mandatory cross-tenant probe -- a template-sourced process is tenant-scoped too.
# --------------------------------------------------------------------------------------


def test_ac7_second_org_cannot_reach_a_template_sourced_process(cross_tenant_pages: dict[str, Page]):
    """Copying a template creates an ordinary org-owned draft `Process` -- proves the
    existing `ProcessRepository.get_process_by_id` org filter (no new isolation logic
    per AC7) holds for template-sourced processes exactly as it does for scratch ones.
    """
    page_a, page_b = cross_tenant_pages["a"], cross_tenant_pages["b"]

    copy_resp = page_a.request.post(
        f"/api/core/process-templates/{_DISTILLERY_TEMPLATE_ID}/copy",
        headers=csrf_headers(page_a),
    )
    assert copy_resp.status == 201, f"org A could not copy the template: {copy_resp.status} {copy_resp.text()}"
    process_id = copy_resp.json()["process_id"]

    # Org A can see its own copy.
    own_resp = page_a.request.get(f"/api/core/processes/{process_id}")
    assert own_resp.status == 200

    # Org B, a total stranger to org A, gets 404 -- not 403, so existence isn't leaked.
    cross_resp = page_b.request.get(f"/api/core/processes/{process_id}")
    assert cross_resp.status == 404


# --------------------------------------------------------------------------------------
# NAMEID-STARTER-PACK: a pack finds its own workflow by id, whatever it is called now.
# --------------------------------------------------------------------------------------


def test_using_a_pack_again_after_a_rename_names_the_renamed_workflow(compliant_page: Page):
    page = compliant_page
    first = page.request.post("/api/core/process-templates/starter-packs/cider/apply", headers=csrf_headers(page))
    assert first.status == 201, first.text()
    process_id = first.json()["process_id"]
    renamed = page.request.put(
        f"/api/core/processes/{process_id}", data={"name": "Orchard cider"}, headers=csrf_headers(page)
    )
    assert renamed.status == 200, renamed.text()

    page.goto("/core/flows/create/template-catalog")
    card = page.locator(".pt-pack-card").filter(has_text="Cider: fruit to package")
    card.get_by_role("button", name="Use this pack").click()
    modal = page.locator("[data-pt-preview-modal]")
    expect(modal.get_by_role("heading", level=2)).to_have_text("Orchard cider is already in your workflows")
    expect(modal.get_by_role("link", name="Review the workflow")).to_have_attribute(
        "href", f"/core/flows/create/summary?id={process_id}"
    )
    names = [p["name"] for p in page.request.get("/api/core/processes").json().get("processes", [])]
    assert names.count("Orchard cider") == 1 and "Cider: fruit to package" not in names
    assert_clean_page(page)
