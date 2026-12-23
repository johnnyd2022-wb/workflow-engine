"""Real HTTPS/CSRF portal publishing and sign-in regression; Chromium stays in E2E."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import csrf_headers, login_through_ui
from tests.e2e.page_load_audit import audit_current_page

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", [320, 390])
def test_publish_invite_and_customer_readonly_portal_at_phone_width(browser, app_url, fresh_user, db, width):
    admin = fresh_user(UserRole.ADMIN)
    contexts = []
    try:
        staff_context = browser.new_context(
            base_url=app_url, ignore_https_errors=True, viewport={"width": width, "height": 844}
        )
        contexts.append(staff_context)
        page = staff_context.new_page()
        login_through_ui(page, admin["email"], admin["password"])
        customer = page.request.post(
            "/api/core/contract-customers",
            headers=csrf_headers(page),
            data={"name": f"Brand <script>alert(1)</script> {uuid4().hex[:8]}"},
        )
        assert customer.status == 201
        customer_id = customer.json()["customer"]["id"]
        created = page.request.post(
            "/api/core/contract-orders",
            headers=csrf_headers(page),
            data={
                "customer_id": customer_id,
                "reference": f"E2E-{uuid4().hex[:8]}",
                "due_date": "2026-12-01",
                "status": "confirmed",
                "duty_responsibility": "producer_licensee",
                "lines": [{"product_name": "Gin", "quantity": "600", "unit": "bottles", "materials_source": "mixed"}],
            },
        )
        assert created.status == 201
        order = created.json()["order"]
        page.goto(f"/core/contracts/{order['id']}/portal-sharing")
        upload = page.locator("form[data-upload]")
        upload.locator('[name="title"]').fill("Lab result <b>shared</b>")
        upload.locator('[name="document"]').set_input_files(
            {"name": "coa.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4\nShared laboratory result"}
        )
        with page.expect_response("**/portal-documents") as uploaded:
            upload.get_by_role("button", name="Upload copy").click()
        assert uploaded.value.status == 201
        expect(page.locator('form[data-publication] [name="document_ids"]')).to_have_count(1)
        document_id = page.locator('form[data-publication] [name="document_ids"]').input_value()
        publish = page.locator("form[data-publication]")
        publish.locator('[name="stage_label"]').fill("Packed <script>alert(2)</script>")
        publish.locator('[name="actual_abv"]').fill("40.2")
        publish.locator('[name="spec_abv"]').fill("40")
        publish.locator('[name="document_ids"]').check()
        scheduled = publish.locator('[data-live-milestone="scheduled"]')
        scheduled.locator('[name="live_key"]').check()
        scheduled.locator('[name="live_label"]').fill("In our <i>plan</i>")
        publish.locator('[name="share_materials"]').check()
        expect(publish.locator("[data-live-facts] input:checked")).to_have_count(0)  # nothing on by default
        publish.locator('[name="share_quantities"]').check()
        publish.locator('[name="share_delivery"]').check()
        publish.get_by_role("button", name="Publish update").click()
        expect(page.get_by_text("Last revision: 1")).to_be_visible()
        # The next update starts from what is shared now.
        expect(page.locator('[data-live-milestone="scheduled"] [name="live_key"]')).to_be_checked()
        expect(page.locator('[data-live-milestone="packed"] [name="live_key"]')).not_to_be_checked()
        expect(page.locator('[name="share_quantities"]')).to_be_checked()
        expect(page.locator('[name="live_ready_dates"]')).not_to_be_checked()
        page.goto(f"/core/contracts/{order['id']}")
        expect(page.locator('[data-milestone="scheduled"]')).to_have_attribute("data-status", "pending")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        page.goto(f"/core/contracts/{order['id']}/portal-sharing")
        approval = page.request.post(
            f"/api/core/contract-orders/{order['id']}/portal-approvals",
            headers=csrf_headers(page),
            data={"document_id": document_id, "prompt": "Approve the shared label proof"},
        )
        assert approval.status == 201, approval.text()
        page.reload()
        for subject in ("Smaple 2", "Sample 2"):
            page.locator('form[data-ask-subject] [name="subject"]').fill(subject)
            # The page reloads itself after each one. Wait for that, or the next click lands before its script is ready.
            with page.expect_event("load"):
                page.get_by_role("button", name="Ask for approval").click()
            expect(page.locator("[data-approval]", has_text=subject)).to_be_visible()
        with page.expect_event("load"):
            page.locator("[data-approval]", has_text="Smaple 2").get_by_role("button", name="Withdraw request").click()
        expect(page.locator("[data-approval]", has_text="Smaple 2")).to_have_count(0)
        email = f"portal-e2e-{uuid4().hex[:8]}@brand.test"
        invite = page.locator("form[data-invite]")
        invite.locator('[name="email"]').fill(email)
        invite.get_by_role("button", name="Create invitation").click()
        expect(page.locator("[data-invite-result]")).to_be_visible()
        link = page.locator("[data-invite-result]").inner_text().removeprefix("Invitation: ")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

        customer_context = browser.new_context(
            base_url=app_url, ignore_https_errors=True, viewport={"width": width, "height": 844}
        )
        contexts.append(customer_context)
        portal = customer_context.new_page()
        portal.goto(link)
        assert "#" not in portal.url
        if width == 390:
            audit_current_page(portal, "/portal/invite (valid invitation)", url=link)
        if directory := os.environ.get("MOBILE_AUDIT_SCREENSHOTS"):
            portal.screenshot(path=str(Path(directory) / f"portal__invite__valid-{width}.png"), full_page=True)
        password = "E2E-Portal-Password-2026"
        portal.locator('[name="password"]').fill(password)
        portal.get_by_role("button", name="Create portal account").click()
        expect(portal.get_by_role("heading", name="Your orders", exact=True)).to_be_visible()
        if width == 390:
            audit_current_page(portal, "/portal")
        if directory := os.environ.get("MOBILE_AUDIT_SCREENSHOTS"):
            Path(directory).mkdir(parents=True, exist_ok=True)
            portal.screenshot(path=str(Path(directory) / f"portal-{width}.png"), full_page=True)
        portal.get_by_role("link", name=order["reference"], exact=True).click()
        expect(portal.get_by_role("heading", name=order["reference"], exact=True)).to_be_visible()
        if width == 390:
            audit_current_page(portal, "/portal/orders/<order_id>")
        if directory := os.environ.get("MOBILE_AUDIT_SCREENSHOTS"):
            portal.screenshot(path=str(Path(directory) / f"portal__orders__seeded-{width}.png"), full_page=True)
        expect(portal.get_by_text("Shared actual ABV: 40.2%")).to_be_visible()
        expect(portal.locator("[data-live-milestones] li")).to_have_text(["In our <i>plan</i> Not yet"])
        expect(portal.get_by_text("No materials received yet")).to_be_visible()
        expect(portal.get_by_text("Approve the shared label proof")).to_be_visible()
        portal.get_by_role("button", name="Approve proof").click()
        expect(portal.locator("form[data-approval-api]")).to_have_count(1)
        expect(portal.get_by_text("Smaple 2")).to_have_count(0)
        portal.get_by_role("button", name="Approve", exact=True).click()
        expect(portal.locator("form[data-approval-api]")).to_have_count(0)
        assert "approved" in portal.get_by_role("heading", name="10. What's waiting on you").locator("..").inner_text()
        expect(portal.get_by_text("Order declaration: producer licensee responsible for excise.")).to_be_visible()
        expect(portal.get_by_text("Nothing has left yet")).to_be_visible()
        expect(portal.locator("[data-quantity] dd")).to_have_text(
            ["Ordered 600 bottles", "Made 0 bottles", "Sent to you 0 bottles", "Still to make 600 bottles"]
        )
        portal.locator('textarea[name="body"]').fill("Can you confirm the bottling date? <b>Thanks</b>")
        portal.get_by_role("button", name="Send message").click()
        expect(portal.locator('[data-message="customer"]')).to_have_count(1)
        assert "<b>Thanks</b>" in portal.locator('[data-message="customer"]').inner_text()
        expect(portal.get_by_role("heading", name="Order timeline", exact=True)).to_be_visible()
        expect(portal.locator('[data-timeline-kind="proof_response"]')).to_have_count(2)
        expect(portal.locator('[data-timeline-kind="message"]')).to_have_count(1)
        assert portal.locator("h2").count() == 10
        assert portal.locator("main script").count() == 0
        assert portal.locator("main b").count() == 0
        assert portal.locator('a[href^="/core/"]').count() == 0
        assert portal.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        with portal.expect_download() as download:
            portal.get_by_role("link", name="Lab result <b>shared</b>").click()
        assert download.value.suggested_filename.endswith(".pdf")
        assert portal.request.get("/api/core/processes").status == 403
        # Finish the synthetic source order so the customer can request a repeat.
        from uuid import UUID

        from app.features.contract_manufacturing.models.orders import ContractOrder

        db.query(ContractOrder).filter_by(org_id=admin["org_id"], id=UUID(order["id"])).update({"status": "completed"})
        db.commit()
        published = page.request.post(
            f"/api/core/contract-orders/{order['id']}/portal-publications", headers=csrf_headers(page), data={}
        )
        assert published.status == 201
        portal.reload()
        portal.locator('textarea[name="note"]').fill("Same run, new label <b>please</b>")
        with portal.expect_response("**/reorder") as reordered:
            portal.get_by_role("button", name="Request reorder", exact=True).click()
        assert reordered.value.status == 201
        expect(portal.get_by_text("Reorder requested", exact=False)).to_be_visible()
        expect(portal.get_by_role("button", name="Request reorder", exact=True)).to_have_count(0)
        expect(portal.locator('[data-timeline-kind="reorder_requested"]')).to_have_count(1)
        # The label proof is no longer shared, so its answer is gone; the sample was never a document.
        expect(portal.locator('[data-timeline-kind="proof_response"]')).to_have_count(1)
        expect(portal.locator('[data-timeline-kind="proof_response"]')).to_contain_text("Customer approved: Sample 2")
        assert portal.locator("main b").count() == 0
        assert portal.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        page.reload()
        expect(page.get_by_text("Customer requested a repeat order", exact=False)).to_be_visible()
        portal.get_by_role("button", name="Sign out", exact=True).click()
        expect(portal.get_by_role("heading", name="Sign in to your orders")).to_be_visible()
        portal.locator('[name="email"]').fill(email)
        portal.locator('[name="password"]').fill(password)
        portal.get_by_role("button", name="Sign in", exact=True).click()
        expect(portal.get_by_role("heading", name="Your orders", exact=True)).to_be_visible()
        assert portal.request.get("/api/core/processes").status == 403
    finally:
        for context in contexts:
            context.close()


def test_a_lab_result_is_published_only_with_its_batch_and_a_person_saying_it_passed(browser, app_url, fresh_user, db):
    from uuid import UUID

    from app.features.contract_manufacturing.models.orders import ContractOrderExecution
    from tests.factories import ExecutionFactory, ProcessFactory

    admin = fresh_user(UserRole.ADMIN)
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 390, "height": 844})
    try:
        page = context.new_page()
        login_through_ui(page, admin["email"], admin["password"])

        def post(path, **options):
            response = page.request.post(path, headers=csrf_headers(page), **options)
            assert response.status == 201, response.text()
            return response.json()

        customer = post("/api/core/contract-customers", data={"name": f"Brand {uuid4().hex[:8]}"})["customer"]
        order = post(
            "/api/core/contract-orders",
            data={
                "customer_id": customer["id"],
                "reference": f"E2E-{uuid4().hex[:8]}",
                "due_date": "2026-12-01",
                "status": "confirmed",
                "duty_responsibility": "producer_licensee",
                "lines": [
                    {"product_name": "Gin", "quantity": "600", "unit": "bottles", "materials_source": "producer"}
                ],
            },
        )["order"]
        org_id = UUID(admin["org_id"])
        batch = ExecutionFactory(org_id=org_id, process_id=ProcessFactory(org_id=org_id).id)
        db.add(
            ContractOrderExecution(
                org_id=org_id,
                order_id=UUID(order["id"]),
                line_id=UUID(order["lines"][0]["id"]),
                execution_id=batch.id,
            )
        )
        db.commit()
        post(
            f"/api/core/contract-orders/{order['id']}/portal-documents",
            multipart={
                "title": "Methanol test",
                "document": {"name": "coa.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4\nresult"},
            },
        )
        page.goto(f"/core/contracts/{order['id']}/portal-sharing")
        publish = page.locator("form[data-publication]")
        expect(publish.locator("[data-live-facts] input:checked")).to_have_count(0)
        expect(publish.locator('[name="lab_results_final"]')).not_to_be_checked()
        publish.get_by_label("Methanol test", exact=True).check()
        publish.get_by_label("Methanol test is a lab result for").select_option(str(batch.id))
        publish.locator('[name="share_quality"]').check()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        publish.get_by_role("button", name="Publish update").click()
        expect(page.locator(".contract-error")).to_have_text("Confirm that the lab results are final and passed")
        expect(page.locator(".contract-error")).to_be_in_viewport()
        publish.locator('[name="lab_results_final"]').check()
        with page.expect_response("**/portal-publications") as published:
            publish.get_by_role("button", name="Publish update").click()
        assert published.value.status == 201
        expect(page.get_by_text("Last revision: 1")).to_be_visible()
        # Choices that keep themselves up to date stay on; a lab result is chosen afresh each time.
        expect(page.locator('[name="share_quality"]')).to_be_checked()
        expect(page.locator('[name="lab_batch"]')).to_have_value("")
        expect(page.locator('[name="lab_results_final"]')).not_to_be_checked()
    finally:
        context.close()


def test_portal_invite_checks_password_bytes_before_submit(browser, app_url):
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    try:
        page = context.new_page()
        sent = []

        def unexpected_request(route):
            sent.append(route.request.url)
            route.fulfill(status=400, json={"error": "Reached the server"})

        page.route("**/portal/api/accept", unexpected_request)
        page.goto("/portal/invite#test-invitation")
        page.get_by_label("New password").fill("é" * 37)
        page.get_by_role("button", name="Create portal account").click()
        expect(page.locator("[data-error]")).to_have_text("Use a password of no more than 72 UTF-8 bytes.")
        assert sent == []
    finally:
        context.close()
