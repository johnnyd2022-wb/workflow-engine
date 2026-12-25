"""Create-wizard sequencing and open-redirect guard (AC10-AC13).

The 7-page wizard (process-overview -> step-name -> inputs -> outputs ->
evidence-and-prompts -> summary -> next-steps) is session-backed: `_flow_state_get`/
`_flow_state_reset` track a `max_step` per process id (or "new" when none exists yet) in
the Flask session, and `_maybe_enforce_flow_wizard_step` uses it to block URL-driven
skip-ahead. `_safe_flow_return_to` is the open-redirect guard on the wizard's "back to
where I was" link, and `_filtered_flow_query_args` is the allowlist that keeps redirects
from carrying arbitrary query params along for the ride.

`logged_in_page` gives every test its own browser context from a shared storage-state
*snapshot* (see conftest.py's `storage_state_path`) — each test's context starts from
that snapshot independently, so per-test session-cookie mutations here (the whole point
of this file) never leak into other tests.
"""

import re
import uuid

import pytest
from playwright.sync_api import Page, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from tests.e2e.conftest import csrf_headers

pytestmark = pytest.mark.e2e


def _create_process_with_step(page, name: str) -> tuple[str, str]:
    proc = page.request.post(
        "/api/core/processes",
        headers=csrf_headers(page),
        data={"name": name, "category": "manufacturing"},
    )
    assert proc.status == 201, f"process setup failed: {proc.status} {proc.text()}"
    pid = proc.json()["id"]
    step = page.request.post(
        f"/api/core/processes/{pid}/steps",
        headers=csrf_headers(page),
        data={"step_number": 1, "name": "Mix"},
    )
    assert step.status == 201, f"step setup failed: {step.status} {step.text()}"
    return pid, step.json()["id"]


# --------------------------------------------------------------------------------------
# AC10: wizard entry point.
# --------------------------------------------------------------------------------------


def test_ac10_no_id_starts_fresh_and_lands_on_process_overview(logged_in_page: Page):
    page = logged_in_page

    # The redirect itself (before any client JS runs) carries fresh=1 — checked via the
    # raw HTTP response, since create-process-modal.js strips it from the address bar
    # with history.replaceState once the page loads (confirmed below via page.goto).
    redirected = page.request.get("/core/flows/create", max_redirects=0)
    assert redirected.status in (301, 302, 303, 307, 308)
    assert "process-overview" in redirected.headers.get("location", "")
    assert "fresh=1" in redirected.headers.get("location", "")

    page.goto("/core/flows/create")
    assert "/core/flows/create/process-overview" in page.url


def test_ac10_existing_process_id_resumes_wizard_for_that_process(logged_in_page: Page):
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E Wizard Resume {uuid.uuid4().hex[:8]}")

    page.goto(f"/core/flows/create?id={pid}")
    assert "/core/flows/create/process-overview" in page.url
    assert f"id={pid}" in page.url
    assert "fresh=1" not in page.url


def test_ac10_unknown_process_id_is_404(logged_in_page: Page):
    page = logged_in_page
    resp = page.goto(f"/core/flows/create?id={uuid.uuid4()}")
    assert resp.status == 404


# --------------------------------------------------------------------------------------
# AC11: wizard step sequencing / skip-ahead guard.
# --------------------------------------------------------------------------------------


def test_ac11_skip_ahead_with_no_anchor_bounces_to_the_start(logged_in_page: Page):
    """A totally fresh session jumping straight to a late page (no ?id=, so no persisted
    anchor exists) is bounced back to the wizard's beginning."""
    page = logged_in_page
    resp = page.goto("/core/flows/create/outputs")
    assert resp.status == 200
    assert "/core/flows/create/process-overview" in page.url, f"expected a bounce to the start, landed on {page.url}"


def test_ac11_skip_ahead_past_max_step_bounces_to_furthest_allowed_page(logged_in_page: Page):
    """Once a wizard session exists, jumping more than one page ahead of max_step bounces
    back to max_step's page, not all the way to the start."""
    page = logged_in_page
    page.goto("/core/flows/create")  # started=True, max_step=1 (process-overview)
    assert "/core/flows/create/process-overview" in page.url

    resp = page.goto("/core/flows/create/summary")  # requested=6, max_step+1=2 -> bounce
    assert resp.status == 200
    assert "/core/flows/create/process-overview" in page.url, f"expected a bounce to max_step, landed on {page.url}"


def test_ac11_single_step_advance_is_allowed(logged_in_page: Page):
    """Advancing exactly one page ahead of max_step is normal forward navigation, not a
    skip — it must not bounce."""
    page = logged_in_page
    page.goto("/core/flows/create")  # max_step=1
    resp = page.goto("/core/flows/create/step-name")  # requested=2 == max_step+1, allowed
    assert resp.status == 200
    assert "/core/flows/create/step-name" in page.url, f"single-step advance was bounced: {page.url}"


def test_ac11_persisted_process_id_auto_initializes_without_bouncing(logged_in_page: Page):
    """A process created mid-wizard (e.g. via the API) is itself the anchor: the first
    navigation to any page for that id advances state in place instead of bouncing."""
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E Wizard Anchor {uuid.uuid4().hex[:8]}")

    resp = page.goto(f"/core/flows/create/summary?id={pid}")
    assert resp.status == 200
    assert "/core/flows/create/summary" in page.url, f"persisted process id was bounced away: {page.url}"
    assert f"id={pid}" in page.url


def test_ac11_persisted_process_id_reaches_next_steps_page(logged_in_page: Page):
    """Same auto-initialize behavior as the summary page above, exercised on the wizard's
    final page (next-steps: 'add another step or finish')."""
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E Wizard NextSteps {uuid.uuid4().hex[:8]}")

    resp = page.goto(f"/core/flows/create/next-steps?id={pid}")
    assert resp.status == 200
    assert "/core/flows/create/next-steps" in page.url


@pytest.mark.parametrize(
    "step,expected_path",
    [
        (1, "/core/flows/create/process-overview"),
        (2, "/core/flows/create/inputs"),
        (3, "/core/flows/create/outputs"),
        (4, "/core/flows/create/evidence-and-prompts"),
        (5, "/core/flows/create/process-overview"),
        (99, "/core/flows/create/process-overview"),
    ],
)
def test_legacy_numeric_step_shim_redirects_to_current_named_pages(logged_in_page: Page, step: int, expected_path: str):
    """/core/flows/create/step/<int> is a best-effort redirect shim for old bookmarks
    (ASSUMPTION in the spec). Note step=2 maps to 'inputs', not 'step-name' — steps 5+
    all fall through to process-overview rather than 404ing. Checked against the shim's
    own redirect Location header (max_redirects=0) so this is independent of the wizard
    sequencing guard the target page would separately apply."""
    page = logged_in_page
    resp = page.request.get(f"/core/flows/create/step/{step}", max_redirects=0)
    assert resp.status in (301, 302, 303, 307, 308)
    location_path = resp.headers.get("location", "").split("?")[0]
    assert location_path == expected_path, f"step {step} redirected to {location_path!r}, expected {expected_path!r}"


# --------------------------------------------------------------------------------------
# AC12: _safe_flow_return_to open-redirect guard.
# --------------------------------------------------------------------------------------

_BYPASS_PAYLOADS = [
    "//evil.com",
    "javascript:alert(1)",
    "/core/flows/../../admin",
    "\\\\evil.com",
    "/core/flows\\..\\..\\admin",
    "%5c..%5c..%5cadmin",
    "https://evil.com/core/flows",
    "data:text/html,<script>alert(1)</script>",
]


@pytest.mark.parametrize("payload", _BYPASS_PAYLOADS)
def test_ac12_return_to_bypass_payloads_fall_back_to_safe_default(logged_in_page: Page, payload: str):
    page = logged_in_page
    pid, sid = _create_process_with_step(page, f"E2E ReturnTo {uuid.uuid4().hex[:8]}")

    resp = page.request.get(
        "/core/flows/batches/start",
        params={"id": pid, "draft": "1", "step_id": sid, "return_to": payload},
    )
    assert resp.status == 200, f"page failed to render: {resp.status}"
    body = resp.text()
    assert f'"/core/flows?id={pid}"' in body, "expected the safe default return_to, got page body without it"
    assert "evil.com" not in body, f"bypass payload leaked into the page: {payload!r}"
    assert "javascript:" not in body.lower(), f"bypass payload leaked into the page: {payload!r}"
    assert "<script>alert" not in body, f"bypass payload leaked into the page: {payload!r}"


def test_ac12_return_to_allows_legit_wizard_path(logged_in_page: Page):
    """Positive control: a real /core/flows/... path is preserved, not replaced — proves
    the parametrized bypass test above is actually exercising the guard, not just always
    returning the default regardless of input."""
    page = logged_in_page
    pid, sid = _create_process_with_step(page, f"E2E ReturnTo Legit {uuid.uuid4().hex[:8]}")
    legit = f"/core/flows/create/summary?id={pid}"

    resp = page.request.get(
        "/core/flows/batches/start",
        params={"id": pid, "draft": "1", "step_id": sid, "return_to": legit},
    )
    assert resp.status == 200
    assert f'"{legit}"' in resp.text(), "a legitimate same-app return_to path was not preserved"


# --------------------------------------------------------------------------------------
# AC13: only {id, fresh} survive a wizard redirect's query string.
# --------------------------------------------------------------------------------------


def test_ac13_redirect_drops_unlisted_query_params(logged_in_page: Page):
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E QueryFilter {uuid.uuid4().hex[:8]}")

    resp = page.request.get(
        "/core/flows/create",
        params={"id": pid, "fresh": "1", "evil": "xss", "return_to": "//evil.com"},
        max_redirects=0,
    )
    assert resp.status in (301, 302, 303, 307, 308), f"expected a redirect, got {resp.status}"
    location = resp.headers.get("location", "")
    assert "evil" not in location, f"unlisted query param leaked into the redirect: {location}"
    assert f"id={pid}" in location
    assert "fresh=1" in location


# --------------------------------------------------------------------------------------
# Perf: the Inputs step is an inventory picker -- it must not pull the fat list.
# --------------------------------------------------------------------------------------


def test_inputs_step_loads_inventory_compact_not_the_full_list(logged_in_page: Page):
    """create-process-modal.js::loadInventoryItems used to fetch /api/core/inventory
    three times (process-scoped, ?type=raw_material, and unfiltered ~1 MB) then dedupe by
    name. It needs only name/unit/type, so it uses ?view=compact and drops the redundant
    raw-material call."""
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E InputsPerf {uuid.uuid4().hex[:8]}")

    inv_calls: list[str] = []
    page.on(
        "request",
        lambda r: inv_calls.append(r.url.split("/api/core/", 1)[1])
        if r.method == "GET" and "/api/core/inventory" in r.url
        else None,
    )

    page.goto(f"/core/flows/create/inputs?id={pid}")
    page.wait_for_load_state("networkidle")

    plain = [c for c in inv_calls if c.split("?")[0] == "inventory"]
    assert plain, f"no /api/core/inventory call on the Inputs step: {inv_calls}"
    assert all("view=compact" in c for c in plain), f"Inputs step fetched the fat inventory list: {inv_calls}"
    assert not any("type=raw_material" in c for c in inv_calls), f"redundant raw-material call still fires: {inv_calls}"


# --------------------------------------------------------------------------------------
# The Outputs step: add, check, remove and clear outputs (process-modal-outputs.js).
# --------------------------------------------------------------------------------------


def _use_the_outputs_step(page: Page) -> None:
    """Name, type, add, remove and clear outputs."""
    outputs = page.locator("#guided-outputs-list > div")
    count = page.locator("#guided-outputs-sticky-count")
    add = page.locator("#add-output-btn")
    expect(outputs).to_have_count(1)
    expect(count).to_have_text("1 output")
    expect(add).to_have_text("+ Add another output")

    first = outputs.first
    first.locator(".guided-output-name").fill("Strained base")
    expect(first.locator(".guided-output-name-display")).to_have_text("Strained base")
    first.get_by_role("button", name="Final product").click()
    expect(first).to_have_attribute("data-output-inventory-type", "final_product")

    add.click()
    expect(outputs).to_have_count(2)
    expect(count).to_have_text("2 outputs")
    expect(first.locator(".guided-output-content")).to_be_hidden()
    outputs.last.get_by_role("button", name="Remove").click()
    expect(count).to_have_text("1 output")
    expect(first.locator(".guided-output-name-display")).to_have_text("Strained base")

    page.locator("#guided-outputs-sticky-clear").click()
    expect(outputs).to_have_count(1)
    expect(outputs.first.locator(".guided-output-name")).to_have_value("")


def _check_the_expiry_and_ready_rules(page: Page) -> None:
    first = page.locator("#guided-outputs-list > div").first
    first.locator(".spa-advanced-toggle").click()
    expiry = first.locator(".guided-output-expiry-pane")
    ready = first.locator(".guided-output-ready-date-pane")
    expiry.get_by_role("button", name="Fixed period").click()
    expiry.locator(".guided-output-expiry-value").fill("5")
    expiry.locator(".guided-output-expiry-warning-value").fill("9")
    expect(expiry.locator(".guided-output-expiry-warning-error")).to_be_visible()
    ready.get_by_role("button", name="Fixed period").click()
    ready.locator(".guided-output-ready-date-value").fill("7")
    ready.locator(".guided-output-ready-date-warning-value").fill("9")
    expect(ready.locator(".guided-output-ready-date-warning-error")).to_be_visible()
    clash = first.locator(".guided-output-expiry-ready-validation-error")
    expect(clash).to_be_visible()
    expiry.locator(".guided-output-expiry-value").fill("30")
    expect(clash).to_be_hidden()


def test_outputs_step_works_when_opened_directly(logged_in_page: Page):
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    pid, _sid = _create_process_with_step(page, f"E2E Outputs {uuid.uuid4().hex[:8]}")

    page.goto(f"/core/flows/create/outputs?id={pid}")
    _use_the_outputs_step(page)
    _check_the_expiry_and_ready_rules(page)
    assert errors == []


def _follow_link_in_page(page: Page, href: str) -> None:
    """Click a link the way the app's own pages offer one: htmx swaps the page in, no full load."""
    page.evaluate("window.__sameDocument = true")
    page.evaluate(
        """href => {
          const link = Object.assign(document.createElement('a'), { href, textContent: 'Go' });
          document.getElementById('page-content').prepend(link);
          window.htmx.process(link);
          link.click();
        }""",
        href,
    )


def _assert_no_full_load(page: Page) -> None:
    assert page.evaluate("window.__sameDocument") is True, "expected an in-page visit, got a full load"


def test_outputs_step_works_after_a_boosted_visit(logged_in_page: Page):
    """A boosted visit swaps in the page and runs its scripts in list order, without a full
    load. The first output is there, and the expiry and ready-date rules work, as on a full load."""
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    pid, _sid = _create_process_with_step(page, f"E2E Outputs boosted {uuid.uuid4().hex[:8]}")

    page.goto("/core/flows")
    page.wait_for_load_state("networkidle")
    assert page.evaluate("typeof window.addGuidedOutput") == "undefined", "the wizard is already loaded here"
    _follow_link_in_page(page, f"/core/flows/create/outputs?id={pid}")
    page.wait_for_url("**/core/flows/create/outputs?*")
    _use_the_outputs_step(page)
    _check_the_expiry_and_ready_rules(page)
    _assert_no_full_load(page)
    assert errors == []


# --------------------------------------------------------------------------------------
# The Inputs step: stock, an earlier step's output and other materials (process-modal-inputs.js).
# --------------------------------------------------------------------------------------


def _create_process_to_add_inputs_to(page: Page, name: str) -> tuple[str, str]:
    """A workflow whose first step makes a base, and one item in stock: (process id, item name)."""
    pid, sid = _create_process_with_step(page, name)
    made = page.request.put(
        f"/api/core/processes/{pid}/steps/{sid}",
        headers=csrf_headers(page),
        data={"outputs": [{"name": "Strained base", "quantity": 5, "unit": "L"}]},
    )
    assert made.ok, f"output setup failed: {made.status} {made.text()}"
    item = f"E2E juniper {uuid.uuid4().hex[:8]}"
    stocked = page.request.post(
        "/api/core/inventory",
        headers=csrf_headers(page),
        data={"name": item, "quantity": "9", "unit": "kg", "inventory_type": "raw_material"},
    )
    assert stocked.ok, f"stock setup failed: {stocked.status} {stocked.text()}"
    return pid, item


def _use_the_inputs_step(page: Page, item: str) -> None:
    """Add one input of each kind, then remove and clear them. What is added can't be picked twice."""
    inputs = page.locator("#guided-inputs-list-unified > div")
    count = page.locator("#guided-inputs-sticky-count")
    card = page.locator(".guided-inventory-card", has_text=item)
    expect(count).to_have_text("0 inputs")

    card.locator(".card-expand-btn").click()
    card.get_by_role("button", name="Add as input").click()
    expect(card.locator("select")).to_have_value("kg")
    card.locator("input[type=number]").fill("2")
    card.get_by_role("button", name="Click to add").click()
    expect(inputs).to_have_count(1)
    expect(inputs.first.locator(".guided-input-name-display")).to_have_text(item)
    expect(inputs.first.locator(".guided-input-quantity")).to_have_value("2")
    expect(card).to_have_count(0)

    page.locator("#input-tab-previous-output").click()
    earlier = page.locator("#guided-previous-outputs-container button", has_text="Strained base")
    earlier.click()
    expect(inputs).to_have_count(2)
    expect(inputs.nth(1).locator(".guided-input-unit")).to_have_value("L")
    expect(earlier).to_have_count(0)

    page.locator("#input-tab-new").click()
    page.locator("#add-another-new-btn").click()
    expect(page.locator("#add-another-new-text")).to_have_text("+ Add another")
    expect(count).to_have_text("3 inputs")
    expect(inputs.nth(1).locator(".guided-input-content")).to_be_hidden()  # one open at a time
    inputs.last.locator(".guided-input-name").fill("Spring water")
    expect(inputs.last.locator(".guided-input-name-display")).to_have_text("Spring water")

    inputs.first.get_by_role("button", name="Remove").click()
    expect(count).to_have_text("2 inputs")
    page.locator("#input-tab-inventory").click()
    expect(card).to_have_count(1)  # removed, so it can be picked again

    page.locator("#guided-inputs-sticky-clear").click()
    expect(inputs).to_have_count(0)
    expect(count).to_have_text("0 inputs")
    page.locator("#input-tab-previous-output").click()
    expect(earlier).to_have_count(1)


def test_inputs_step_works_when_opened_directly(logged_in_page: Page):
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    pid, item = _create_process_to_add_inputs_to(page, f"E2E Inputs {uuid.uuid4().hex[:8]}")

    page.goto(f"/core/flows/create/inputs?id={pid}")
    _use_the_inputs_step(page, item)
    assert errors == []


def test_inputs_step_works_after_a_boosted_visit(logged_in_page: Page):
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    pid, item = _create_process_to_add_inputs_to(page, f"E2E Inputs boosted {uuid.uuid4().hex[:8]}")

    page.goto("/core/flows")
    page.wait_for_load_state("networkidle")
    assert page.evaluate("typeof window.addGuidedInput") == "undefined", "the wizard is already loaded here"
    _follow_link_in_page(page, f"/core/flows/create/inputs?id={pid}")
    page.wait_for_url("**/core/flows/create/inputs?*")
    _use_the_inputs_step(page, item)
    _assert_no_full_load(page)
    assert errors == []


# --------------------------------------------------------------------------------------
# The wizard starts on a boosted visit too, once, and lets go of the page when it is left.
# --------------------------------------------------------------------------------------

_WORKFLOW_NAME = "#guided-process-workflow-name"


def _open_wizard_from_chooser(page: Page) -> None:
    page.evaluate("window.__sameDocument = true")
    page.get_by_test_id("chooser-scratch").click()
    _wait_for_overview(page)
    _assert_no_full_load(page)


def _wait_for_overview(page: Page) -> None:
    page.wait_for_url("**/core/flows/create/process-overview")  # the wizard takes ?fresh=1 off when it starts
    expect(page.locator(_WORKFLOW_NAME)).to_be_visible()


def _saves_when_the_page_goes(page: Page) -> int:
    """How many times leaving the page would save the wizard: one per listener still attached."""
    return page.evaluate(
        """() => {
          let saves = 0;
          const real = Storage.prototype.setItem;
          Storage.prototype.setItem = function (key, value) {
            if (key.startsWith('process-flow-spa-wizard-')) saves += 1;
            return real.call(this, key, value);
          };
          window.dispatchEvent(new PageTransitionEvent('pagehide'));
          Storage.prototype.setItem = real;
          return saves;
        }"""
    )


def _saved_drafts(page: Page) -> list[str]:
    return page.evaluate("Object.keys(sessionStorage).filter(k => k.startsWith('process-flow-spa-wizard-'))")


@pytest.mark.parametrize("way_in", ["chooser", "template catalogue"])
def test_workflow_name_is_kept_after_starting_from_a_link(logged_in_page: Page, way_in: str):
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if way_in == "chooser":
        page.goto("/core/flows/create/start")
        page.get_by_test_id("chooser-scratch").click()
    else:
        page.goto("/core/flows/create/template-catalog")
        page.get_by_role("link", name="Start from scratch instead").click()
    page.wait_for_url("**/core/flows/create/process-overview*")
    page.wait_for_load_state("networkidle")

    page.locator(_WORKFLOW_NAME).fill("Winter gin")
    page.locator("[data-action=goFromProcessOverviewToStepName]").click()
    page.wait_for_url("**/core/flows/create/step-name*")
    page.locator(".flow-wizard-sticky-back").click()
    page.wait_for_url("**/core/flows/create/process-overview*")
    expect(page.locator(_WORKFLOW_NAME)).to_have_value("Winter gin")
    assert errors == []


def test_browser_back_and_forward_keep_the_workflow_name(logged_in_page: Page):
    page = logged_in_page
    page.goto("/core/flows/create/start")
    _open_wizard_from_chooser(page)
    page.locator(_WORKFLOW_NAME).fill("Half-typed gin")

    page.go_back()
    # htmx answers Back with a reload of the page it lands on; go on once it is listening there again.
    page.wait_for_function(
        "performance.getEntriesByType('navigation')[0].type === 'reload' && typeof window.onpopstate === 'function'"
    )
    expect(page.get_by_test_id("chooser-scratch")).to_be_visible()
    page.go_forward()
    _wait_for_overview(page)
    expect(page.locator(_WORKFLOW_NAME)).to_have_value("Half-typed gin")


def test_repeat_visits_start_the_wizard_once_and_leaving_lets_go(logged_in_page: Page):
    page = logged_in_page
    page.goto("/core/flows/create/start")
    for _visit in range(3):
        _open_wizard_from_chooser(page)
        # Leaving by a link in the app drops the draft, so each visit starts empty.
        expect(page.locator(_WORKFLOW_NAME)).to_have_value("")
        page.locator(_WORKFLOW_NAME).fill("Abandoned gin")
        assert _saves_when_the_page_goes(page) == 1

        _follow_link_in_page(page, "/core/processes")
        page.wait_for_url("**/core/processes")
        expect(page.locator(_WORKFLOW_NAME)).to_have_count(0)
        _assert_no_full_load(page)
        assert page.evaluate("[document.body.dataset.page, document.body.dataset.flowWizardPage]") == [None, None]
        assert _saves_when_the_page_goes(page) == 0
        assert _saved_drafts(page) == []

        _follow_link_in_page(page, "/core/flows/create/start")
        page.wait_for_url("**/core/flows/create/start")


def test_moving_between_stages_in_page_starts_each_stage_once(logged_in_page: Page):
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E Stages {uuid.uuid4().hex[:8]}")
    page.goto(f"/core/flows/create/evidence-and-prompts?id={pid}")  # a full load first
    page.wait_for_load_state("networkidle")

    for _visit in range(2):
        _follow_link_in_page(page, f"/core/flows/create/outputs?id={pid}")
        page.wait_for_url("**/core/flows/create/outputs?*")
        expect(page.locator("#guided-outputs-list > div")).to_have_count(1)
        assert page.evaluate("document.body.dataset.flowWizardPage") == "outputs"
        page.locator("#add-output-btn").click()
        expect(page.locator("#guided-outputs-list > div")).to_have_count(2)
        assert _saves_when_the_page_goes(page) == 1
        page.locator("#guided-outputs-sticky-clear").click()

        _follow_link_in_page(page, f"/core/flows/create/evidence-and-prompts?id={pid}")
        page.wait_for_url("**/core/flows/create/evidence-and-prompts?*")
        required = page.locator('[data-step4-mode-target="evidence"][data-value="required"]')
        required.click()
        expect(required).to_have_attribute("aria-pressed", "true")
        assert _saves_when_the_page_goes(page) == 1
        _assert_no_full_load(page)


def test_a_second_visit_before_the_first_has_loaded_starts_the_wizard_once(logged_in_page: Page):
    """Two quick visits queue the wizard's scripts twice. Only the visit on screen may start."""
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    pid, _sid = _create_process_with_step(page, f"E2E Quick {uuid.uuid4().hex[:8]}")
    url = f"/core/flows/create/outputs?id={pid}"
    page.goto("/core/flows")
    page.wait_for_load_state("networkidle")

    # Swap the second visit in as soon as the first is on the page, before its scripts have run.
    page.evaluate(
        """url => {
          window.__sameDocument = true;
          const visit = () => window.htmx.ajax('GET', url, { target: '#page-content', select: '#page-content > *' });
          window.__visits = 0;
          document.body.addEventListener('htmx:afterSettle', () => {
            window.__visits += 1;
            if (window.__visits === 1) visit();
          });
          visit();
        }""",
        url,
    )
    page.wait_for_function("window.__visits >= 2")
    page.wait_for_load_state("networkidle")
    _assert_no_full_load(page)
    expect(page.locator("#guided-outputs-list > div")).to_have_count(1)
    page.locator("#add-output-btn").click()
    expect(page.locator("#guided-outputs-list > div")).to_have_count(2)
    assert _saves_when_the_page_goes(page) == 1
    assert errors == []


def test_a_click_while_the_stage_is_still_loading_is_not_lost(logged_in_page: Page):
    """Its buttons are on screen before the workflow has loaded. They wait, rather than do nothing."""
    page = logged_in_page
    pid, sid = _create_process_with_step(page, f"E2E Early {uuid.uuid4().hex[:8]}")
    page.goto(f"/core/flows/create/outputs?id={pid}")
    page.wait_for_load_state("networkidle")
    waiting: list = []
    held = [True]
    page.route(f"**/api/core/processes/{pid}", lambda r: waiting.append(r) if held[0] else r.continue_())

    _follow_link_in_page(page, f"/core/flows/create/evidence-and-prompts?id={pid}")
    page.wait_for_url("**/core/flows/create/evidence-and-prompts?*")
    form = page.locator(".workflow-editor__form")
    required = page.locator('[data-step4-mode-target="evidence"][data-value="required"]')
    expect(required).to_be_visible()
    _until(page, waiting)
    expect(form).to_have_js_property("inert", True)
    with pytest.raises(PlaywrightTimeout):
        required.click(timeout=700)
    _let_go(waiting)
    required.click()
    expect(required).to_have_attribute("aria-pressed", "true")

    # Opening a saved step puts its own name in, so nothing can be typed there first and then overwritten.
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}", wait_until="commit")
    name = page.locator("#guided-step-name")
    _until(page, waiting)
    expect(form).to_have_js_property("inert", True)
    page.evaluate("document.getElementById('guided-step-name').focus()")
    page.keyboard.type("Lost")
    expect(name).to_have_value("")
    held[0] = False
    _let_go(waiting)
    expect(form).to_have_js_property("inert", False)
    expect(form).not_to_have_attribute("aria-busy", "true")
    expect(name).not_to_have_value("")
    name.click()
    page.keyboard.press("End")
    page.keyboard.type(" again")
    expect(name).to_have_value(re.compile("again$"))


def test_the_stage_opens_when_the_workflow_cannot_be_loaded(logged_in_page: Page):
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E Offline {uuid.uuid4().hex[:8]}")
    page.route(f"**/api/core/processes/{pid}", lambda route: route.abort())
    page.goto(f"/core/flows/create/evidence-and-prompts?id={pid}")
    required = page.locator('[data-step4-mode-target="evidence"][data-value="required"]')
    required.click()
    expect(required).to_have_attribute("aria-pressed", "true")


def test_a_slow_stage_says_so_and_opens_when_the_answer_comes(logged_in_page: Page):
    page = logged_in_page
    pid, _sid = _create_process_with_step(page, f"E2E Slow {uuid.uuid4().hex[:8]}")
    waiting: list = []
    page.clock.install()
    page.route(f"**/api/core/processes/{pid}", lambda route: waiting.append(route))
    page.goto(f"/core/flows/create/evidence-and-prompts?id={pid}", wait_until="commit")
    status = page.get_by_role("status").filter(has_text="this stage")
    expect(status).to_have_text(re.compile("Loading this stage"))
    _until(page, waiting)
    retry = page.get_by_role("button", name="Try again")
    expect(retry).to_be_hidden()
    page.clock.fast_forward(15_000)
    expect(page.locator("#workflow-editor-status")).to_contain_text("taking longer than usual")
    expect(retry).to_be_visible()
    form = page.locator(".workflow-editor__form")
    expect(form).to_have_js_property("inert", True)
    _let_go(waiting)
    expect(form).to_have_js_property("inert", False)
    expect(retry).to_be_hidden()


def test_a_step_that_cannot_be_loaded_is_not_opened_empty(logged_in_page: Page):
    page = logged_in_page
    pid, sid = _create_process_with_step(page, f"E2E Broken {uuid.uuid4().hex[:8]}")
    broken = [True]
    page.route(f"**/api/core/processes/{pid}", lambda r: r.abort() if broken[0] else r.continue_())
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    expect(page.locator("#workflow-editor-status")).to_contain_text("This step couldn't be loaded")
    form = page.locator(".workflow-editor__form")
    expect(form).to_have_js_property("inert", True)
    broken[0] = False
    page.get_by_role("button", name="Try again").click()
    expect(form).to_have_js_property("inert", False)
    expect(page.locator("#guided-step-name")).to_have_value("Mix")


def _until(page: Page, waiting: list) -> None:
    """The page has asked for the workflow and is waiting for the answer."""
    for _ in range(200):
        if waiting:
            return
        page.wait_for_timeout(50)
    raise AssertionError("the page never asked for the workflow")


def _let_go(waiting: list) -> None:
    while waiting:
        waiting.pop().continue_()
