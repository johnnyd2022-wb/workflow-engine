"""Raising an invoice from a customer's page, and acting on its row: in a browser.

Closes the "Customer / invoice CRUD (e2e)" and "CRM invoice row actions (e2e)" deferrals in
.agents/reports/e2e/coverage-index.md. Customers made in Biz-E are covered by
test_crm_contact_sync_ui.py; this covers the other write path, the form that sends an invoice
to Xero. tests/test_crm.py::TestCRMInvoiceCreation covers the service. What only a browser
shows is the form itself: that what a person types is what reaches Xero, always as a draft
(CRM-INVOICE-UX, founder 2026-12-08: Biz-E never creates or authorises an approved invoice), that
a refusal is read out rather than swallowed, and that a long invoice's lines, totals and Save
draft can be scrolled to and read at phone and laptop widths. The same goes for the row's own
buttons, View and Download.

Same harness as test_crm_contact_sync_ui.py: Playwright routes every request into the Flask
test client, and Xero is faked at the XeroAPIClient boundary. Opening the form also asks Xero
for the customer's payment terms, so that is faked too, and the fixture fails any test in
which the app builds a Xero API client the fake did not answer: nothing here may reach
api.xero.com, even with a placeholder token.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.features.crm.services import xero_api_client as xero_api_client_module
from tests import test_crm as crm_fixtures
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_crm import _xero_bad_request
from tests.test_crm_contact_sync import _connect, _xero_contact
from tests.test_xero_sync_service import _xero_invoice

pytestmark = pytest.mark.e2e

# `.example` is reserved, so a link that did get followed could not reach a real host.
ONLINE_INVOICE_URL = "https://invoices.xero.example/{}"
INVOICE_PDF = b"%PDF-1.4\n% a stand-in for the invoice Xero would render\n%%EOF\n"

db = crm_fixtures.db
org = crm_fixtures.org
user = crm_fixtures.user
client = contact_sync_ui.client
sales_page = contact_sync_ui.sales_page


class FakeXeroInvoices:
    """Stands in for Xero's invoices API.

    Xero answers a create with the invoice it made, and the app pulls it back on the sync it
    runs straight afterwards, so the invoice a test sees listed is built from what the form
    sent, not from anything the test hard-codes.
    """

    def __init__(self):
        self.created: list[dict] = []
        self.xero_ids: list[str] = []  # Xero's id for each invoice created, in order
        self.fail_with: Exception | None = None
        # What a row's View and Download ask Xero for, and a failure for both.
        self.viewed: list[str] = []
        self.downloaded: list[str] = []
        self.fail_row_action_with: Exception | None = None
        self.unfaked: list[str] = []
        self.credit_note_syncs: list[dict] = []
        self._xero_invoices: list[SimpleNamespace] = []

    def install(self, monkeypatch):
        fake = self

        def create_invoice(_client, **sent):
            if fake.fail_with:
                raise fake.fail_with
            fake.created.append(sent)
            invoice = _xero_invoice(f"xero-inv-{uuid4()}", f"INV-{len(fake.created):04d}")
            fake.xero_ids.append(invoice.invoice_id)
            total = sum(line["quantity"] * line["unit_amount"] for line in sent["line_items"])
            invoice.contact = SimpleNamespace(contact_id=sent["contact_xero_id"])
            # create_invoice takes no status: everything Biz-E sends Xero is a draft.
            assert "status" not in sent
            invoice.status = "DRAFT"
            invoice.date, invoice.due_date = sent["invoice_date"], sent["due_date"]
            invoice.sub_total = invoice.total = invoice.amount_due = total
            invoice.total_tax = 0
            invoice.line_items = [
                SimpleNamespace(
                    line_item_id=f"{invoice.invoice_id}-{n}",
                    description=line["description"],
                    item_code=line["item_code"],
                    quantity=line["quantity"],
                    unit_amount=line["unit_amount"],
                    line_amount=line["quantity"] * line["unit_amount"],
                    account_code="200",
                    tax_type="OUTPUT2",
                    tax_amount=0,
                    discount_rate=None,
                    tracking=None,
                )
                for n, line in enumerate(sent["line_items"])
            ]
            fake._xero_invoices.append(invoice)
            return invoice

        def get_online_invoice_url(_client, *, xero_invoice_id):
            if fake.fail_row_action_with:
                raise fake.fail_row_action_with
            fake.viewed.append(xero_invoice_id)
            return ONLINE_INVOICE_URL.format(xero_invoice_id)

        def get_invoice_pdf(_client, *, xero_invoice_id):
            if fake.fail_row_action_with:
                raise fake.fail_row_action_with
            fake.downloaded.append(xero_invoice_id)
            return INVOICE_PDF

        def unfaked(_client):
            # The app swallows a failed Xero call, so raising here would pass unseen.
            # Recording it is what lets the fixture fail the test afterwards.
            fake.unfaked.append("a Xero API client was built for a call the fake does not answer")
            raise AssertionError(fake.unfaked[-1])

        def fetch_all_credit_notes(_client, **kwargs):
            # Invoice refresh also syncs credits. This scenario has no credit notes;
            # keep the real-client guard for every other unexpected API call.
            fake.credit_note_syncs.append(kwargs)
            return []

        xero_client = xero_api_client_module.XeroAPIClient
        monkeypatch.setattr(xero_client, "create_invoice", create_invoice)
        monkeypatch.setattr(xero_client, "get_online_invoice_url", get_online_invoice_url)
        monkeypatch.setattr(xero_client, "get_invoice_pdf", get_invoice_pdf)
        monkeypatch.setattr(xero_client, "get_all_contacts", lambda self, **kw: [])
        monkeypatch.setattr(xero_client, "get_all_invoices", lambda self, **kw: list(fake._xero_invoices))
        monkeypatch.setattr(xero_client, "fetch_all_credit_notes", fetch_all_credit_notes)
        monkeypatch.setattr(xero_client, "get_contact_payment_terms", lambda self, contact_xero_id: None)
        monkeypatch.setattr(xero_client, "_get_api_client", unfaked)
        return self

    def approve_in_xero(self, xero_invoice_id):
        """Someone approves the draft in Xero itself; the next sync brings that status in."""
        next(i for i in self._xero_invoices if i.invoice_id == xero_invoice_id).status = "AUTHORISED"


@pytest.fixture()
def xero_invoices(monkeypatch):
    fake = FakeXeroInvoices().install(monkeypatch)
    worker = _a_running_sync_worker()
    try:
        yield fake
    finally:
        _stop(worker)
    assert fake.unfaked == [], "the app reached for Xero somewhere this test did not fake"


def _a_running_sync_worker():
    """The sync line on the page reports the worker down when no worker has beaten its heartbeat
    lately, and then re-checks only every 30 s, longer than SYNC_WAIT_MS. The real worker beats
    from its own thread; here it beats once, before the page opens, so a test never depends on
    a heartbeat some earlier test happened to leave in the database."""
    from app.features.xero_sync.services.settings import XeroSyncSettings
    from app.features.xero_sync.services.worker import XeroSyncWorker

    worker = XeroSyncWorker(settings=XeroSyncSettings(enabled=True), worker_id=f"e2e-invoice-ui-{uuid4().hex[:8]}")
    worker.beat()
    return worker


def _stop(worker):
    from app.features.xero_sync.models.heartbeat import XeroSyncHeartbeat

    db = worker.session_factory()
    try:
        db.query(XeroSyncHeartbeat).filter(XeroSyncHeartbeat.worker_id == worker.worker_id).delete()
        db.commit()
    finally:
        db.close()


def _run_queued_sync(org):
    """Creating an invoice queues a Xero sync (XERO-BG-SYNC); run it as the worker would. The page follows
    the queued sync and reloads its invoices when it finishes (js/xero-sync-status.js)."""
    from app.features.xero_sync.services.settings import XeroSyncSettings
    from app.features.xero_sync.services.worker import XeroSyncWorker

    outcomes = XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[org.id])
    assert [o.status for o in outcomes] == ["done"], outcomes


# The page polls the queued sync every 4 s; allow two polls.
SYNC_WAIT_MS = 12_000


def _open_the_invoice_form(page, contact):
    page.goto(f"https://crm.test/crm/customers/{contact.id}")
    page.get_by_role("tab", name=re.compile(r"^Invoices")).click()
    page.get_by_role("button", name="New invoice").click()
    form = page.get_by_role("dialog", name="New invoice")
    expect(form).to_be_visible()
    return form


def _fill_the_line(form, description, quantity, unit_price):
    form.get_by_label("Description, line 1").fill(description)
    form.get_by_label("Quantity, line 1").fill(quantity)
    form.get_by_label("Unit price, line 1").fill(unit_price)


def _click_and_read_the_alert(page, button):
    """Click, read what the page said, and let the page finish with it.

    The alert is raised after the request fails, so the click returns before it does; waiting
    for the dialog itself is what orders the assertions after the failure. The page is not done
    when the alert is dismissed, though: the code after it (closing the form, resetting the
    button) and the framework's re-render still have to run, and an assertion made in that gap
    sees a half-updated page. Two animation frames run after both.
    """
    # A waiter alone leaves the dialog open, and an alert raised inside the click handler then
    # blocks the click for good; the listener is what dismisses it.
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_event("dialog") as raised:
        button.click()
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
    return raised.value.message


def test_the_xero_form_takes_typing_from_the_moment_it_opens(xero_invoices, sales_page, db, org):
    """The shared invoice sheet opens first and hands over to the Xero form. While the sheet is open the
    page behind it is inert, and a form shown before that is lifted drops what is typed into it."""
    page = sales_page
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")
    page.goto(f"https://crm.test/crm/customers/{contact.id}")
    page.get_by_role("tab", name=re.compile(r"^Invoices")).click()
    # Products already loaded, as on a second opening: the form has nothing to wait for but the sheet.
    page.evaluate(
        """() => {
            const customer = Alpine.$data(document.querySelector('.customer-page'));
            customer.lineItemOptions = [{ description: 'Botanical gin', item_code: 'GIN' }];
            const form = document.querySelector('.cd-invoice-sheet');
            Alpine.effect(() => {
                if (customer.showInvoiceModal) window.inertWhenShown = Boolean(form.closest('[inert]'));
            });
        }"""
    )

    page.get_by_role("button", name="New invoice").click()

    page.wait_for_function("() => window.inertWhenShown !== undefined")
    assert page.evaluate("() => window.inertWhenShown") is False
    form = page.locator(".cd-invoice-sheet")
    _fill_the_line(form, "Botanical gin, 700ml case", "2", "75")
    expect(form.get_by_label("Description, line 1")).to_have_value("Botanical gin, 700ml case")


def test_a_draft_invoice_reaches_xero_as_typed_and_is_listed(xero_invoices, sales_page, db, org):
    page = sales_page
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")

    form = _open_the_invoice_form(page, contact)
    expect(form.get_by_role("button", name="Save draft")).to_be_visible()
    _fill_the_line(form, "Botanical gin, 700ml case", "2", "75")
    form.get_by_role("button", name="Save draft").click()

    expect(form).to_be_hidden()
    _run_queued_sync(org)
    row = page.locator(".crm-invoice-row").filter(has_text="INV-0001")
    expect(row).to_have_count(1, timeout=SYNC_WAIT_MS)
    expect(row.locator(".crm-badge")).to_have_text("DRAFT")

    (sent,) = xero_invoices.created
    assert xero_invoices.credit_note_syncs, "invoice refresh must include the credit-note stream"
    assert "status" not in sent  # drafted unconditionally by XeroAPIClient.create_invoice
    assert sent["contact_xero_id"] == contact.xero_contact_id
    assert [(line["description"], line["quantity"], line["unit_amount"]) for line in sent["line_items"]] == [
        ("Botanical gin, 700ml case", 2.0, 75.0)
    ]


def test_the_form_offers_no_way_to_make_an_approved_invoice(xero_invoices, sales_page, db, org):
    """Founder, 2026-12-08: invoices made in Biz-E are drafts, approved in Xero. Before, a
    "Create Invoice As" select offered Authorised and the button became "Create & Authorise"."""
    page = sales_page
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")

    form = _open_the_invoice_form(page, contact)

    expect(form.locator("option[value=AUTHORISED]")).to_have_count(0)
    expect(form.get_by_role("button", name=re.compile("Authoris"))).to_have_count(0)
    expect(form.get_by_role("button", name="Save draft")).to_be_visible()
    expect(form).to_contain_text("Saved to Xero as a draft")


def test_a_form_with_no_line_is_stopped_before_it_reaches_xero(xero_invoices, sales_page, db, org):
    """[CONTROL] the form's own check: nothing is sent, and the person is told why."""
    page = sales_page
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")
    posted = []
    page.on("request", lambda r: posted.append(r.url) if r.method == "POST" and r.url.endswith("/invoices") else None)

    form = _open_the_invoice_form(page, contact)
    told = _click_and_read_the_alert(page, form.get_by_role("button", name="Save draft"))

    assert told == "At least one line item is required."
    expect(form).to_be_visible()
    # The server also refuses an empty invoice, with almost the same words, so what is
    # asserted is that the form never asked it.
    assert posted == []
    assert xero_invoices.created == []


def test_a_xero_failure_is_read_out_and_keeps_what_was_typed(xero_invoices, sales_page, db, org):
    page = sales_page
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")
    xero_invoices.fail_with = RuntimeError("no usable reply")

    form = _open_the_invoice_form(page, contact)
    _fill_the_line(form, "Botanical gin, 700ml case", "2", "75")
    told = _click_and_read_the_alert(page, form.get_by_role("button", name="Save draft"))

    assert told == "Xero could not be reached. Try again in a moment."
    # The form is still open with the line in it and the button is ready again, so a retry is
    # one click, not a retype. (While sending the button reads "Saving…" and is disabled.)
    expect(form).to_be_visible()
    expect(form.get_by_role("button", name="Save draft")).to_be_enabled()
    expect(form.get_by_label("Description, line 1")).to_have_value("Botanical gin, 700ml case")
    assert xero_invoices.created == []
    expect(page.locator(".crm-invoice-row")).to_have_count(0)


def test_a_xero_refusal_is_read_out_in_xeros_words(xero_invoices, sales_page, db, org):
    """Xero turning the invoice down (not unreachable) says why, and the form stays open."""
    page = sales_page
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")
    xero_invoices.fail_with = _xero_bad_request("Account code '999' is not a valid code")

    form = _open_the_invoice_form(page, contact)
    _fill_the_line(form, "Botanical gin, 700ml case", "2", "75")
    told = _click_and_read_the_alert(page, form.get_by_role("button", name="Save draft"))

    assert told == "Xero refused this: Account code '999' is not a valid code"
    expect(form).to_be_visible()
    assert xero_invoices.created == []


# --- the row's own buttons: View, Download ---------------------------------------------------


def _a_listed_invoice(page, xero_invoices, db, org, status):
    """Raise an invoice through the form, so the row under test is one the page itself listed. An
    AUTHORISED one was approved in Xero afterwards and came back with the next sync."""
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")
    form = _open_the_invoice_form(page, contact)
    _fill_the_line(form, "Botanical gin, 700ml case", "2", "75")
    form.get_by_role("button", name="Save draft").click()
    expect(form).to_be_hidden()
    _run_queued_sync(org)
    row = page.locator(".crm-invoice-row").filter(has_text="INV-0001")
    expect(row.locator(".crm-badge")).to_have_text("DRAFT", timeout=SYNC_WAIT_MS)
    if status == "AUTHORISED":
        from app.features.xero_sync.services.queue import enqueue_sync

        (xero_id,) = xero_invoices.xero_ids
        xero_invoices.approve_in_xero(xero_id)
        enqueue_sync(db, org.id, "incremental", triggered_by="scheduled")
        db.commit()
        _run_queued_sync(org)
        page.reload()
        page.get_by_role("tab", name=re.compile(r"^Invoices")).click()
        row = page.locator(".crm-invoice-row").filter(has_text="INV-0001")
        expect(row.locator(".crm-badge")).to_have_text("AUTHORISED")
    return row


def _open_the_row(row):
    # View and Download live in the row's accordion; the number is part of the header that opens it.
    row.locator(".crm-invoice-number").click()


def _record_window_opens(page):
    """Replace window.open with a recorder, so a link the page opens is read, never followed."""
    page.evaluate("() => { window.__opened = []; window.open = (...args) => { window.__opened.push(args); } }")


def test_a_draft_row_offers_no_authorise_button(xero_invoices, sales_page, db, org):
    """Founder, 2026-12-08: Biz-E never authorises invoices. The row's Authorise button and the
    route behind it were removed for now (review-later RL-INVOICE-AUTHORISE)."""
    row = _a_listed_invoice(sales_page, xero_invoices, db, org, "DRAFT")
    _open_the_row(row)

    expect(row.get_by_role("button", name=re.compile(r"Authoris"))).to_have_count(0)
    expect(row.get_by_role("button", name="View", exact=True)).to_be_visible()


def test_view_opens_the_online_invoice_in_a_tab_that_cannot_reach_back(xero_invoices, sales_page, db, org):
    page = sales_page
    row = _a_listed_invoice(page, xero_invoices, db, org, "AUTHORISED")
    _open_the_row(row)
    _record_window_opens(page)

    row.get_by_role("button", name="View", exact=True).click()

    page.wait_for_function("() => window.__opened.length > 0")
    (xero_id,) = xero_invoices.xero_ids
    assert xero_invoices.viewed == [xero_id]
    # noopener and noreferrer: Xero's page gets no handle on this one and no URL to it.
    assert page.evaluate("() => window.__opened") == [
        [ONLINE_INVOICE_URL.format(xero_id), "_blank", "noopener,noreferrer"]
    ]


def test_a_view_xero_cannot_answer_opens_nothing_and_says_so(xero_invoices, sales_page, db, org):
    page = sales_page
    row = _a_listed_invoice(page, xero_invoices, db, org, "AUTHORISED")
    _open_the_row(row)
    _record_window_opens(page)
    xero_invoices.fail_row_action_with = RuntimeError("no usable reply")

    told = _click_and_read_the_alert(page, row.get_by_role("button", name="View", exact=True))

    assert told == "Xero could not be reached. Try again in a moment."
    assert page.evaluate("() => window.__opened") == []


def test_download_saves_the_invoices_pdf_under_its_number(xero_invoices, sales_page, db, org):
    page = sales_page
    row = _a_listed_invoice(page, xero_invoices, db, org, "AUTHORISED")
    _open_the_row(row)

    with page.expect_download() as downloading:
        row.get_by_role("button", name="Download", exact=True).click()

    download = downloading.value
    assert download.suggested_filename == "INV-0001.pdf"
    assert Path(download.path()).read_bytes() == INVOICE_PDF
    assert xero_invoices.downloaded == xero_invoices.xero_ids


def test_download_of_a_draft_says_to_approve_it_in_xero_first(xero_invoices, sales_page, db, org):
    """Xero renders no PDF for a draft, so the page says what to do instead of saving nothing."""
    page = sales_page
    row = _a_listed_invoice(page, xero_invoices, db, org, "DRAFT")
    _open_the_row(row)

    told = _click_and_read_the_alert(page, row.get_by_role("button", name="Download", exact=True))

    assert told == "Xero does not provide PDFs for draft invoices. Approve the invoice in Xero, then download."
    assert xero_invoices.downloaded == []


# --- CRM-INVOICE-UX (founder, 2026-12-08): "I cannot scroll down or see the values" ------------
#
# Before: the New invoice sheet's body was a flex column whose children could shrink, so with a
# few lines the line cards were squashed to fit and clipped by their own overflow: hidden, the
# body never scrolled, and the totals sat behind a "Preview Invoice" toggle. On a phone an open
# invoice's six-column table was cut off at the right by its card. Both are checked here the way a
# person meets them: scroll to each thing, then require that it is on screen and not clipped.

# Anything visible that an ancestor with overflow other than visible cuts off, after scrolling it
# into view. Returns a description of each, so a failure says what could not be seen.
#
# scrollIntoView also scrolls a box with overflow: hidden, which a person cannot do, and would bring
# a clipped element back into view; so every such box is put back at the top before measuring. A
# number wider than its own input (part of a price cut off) counts as cut too; long free text in a
# text input scrolls inside it, as text inputs do.
_CLIPPED_JS = """(root) => {
    const cut = [];
    const label = (el) => (el.value || el.textContent || el.getAttribute("aria-label") || "").trim().slice(0, 30);
    const pinUnscrollable = (el) => {
        for (let up = el.parentElement; up && up !== document.documentElement; up = up.parentElement) {
            const style = getComputedStyle(up);
            if (["hidden", "clip"].includes(style.overflowY)) up.scrollTop = 0;
            if (["hidden", "clip"].includes(style.overflowX)) up.scrollLeft = 0;
        }
    };
    for (const el of root.querySelectorAll("input, select, button, td, dd, dt, strong")) {
        const box = el.getBoundingClientRect();
        if (!box.width || !box.height || getComputedStyle(el).visibility === "hidden") continue;
        el.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
        pinUnscrollable(el);
        if (el.type === "number" && el.value && el.scrollWidth > el.clientWidth + 1) {
            cut.push(`input "${label(el)}" is wider than its box (${el.scrollWidth} > ${el.clientWidth})`);
            continue;
        }
        const rect = el.getBoundingClientRect();
        for (let up = el.parentElement; up && up !== document.documentElement; up = up.parentElement) {
            // A fixed box (the sheet) is laid out against the viewport: nothing above it clips it.
            if (getComputedStyle(up).position === "fixed") break;
            if (getComputedStyle(up).overflow === "visible") continue;
            const edge = up.getBoundingClientRect();
            if (rect.top < edge.top - 1 || rect.bottom > edge.bottom + 1 || rect.left < edge.left - 1 || rect.right > edge.right + 1) {
                cut.push(`${el.tagName.toLowerCase()} "${label(el)}" cut by ${up.tagName.toLowerCase()}.${String(up.className).split(" ")[0]} (${Math.round(rect.top)}-${Math.round(rect.bottom)} vs ${Math.round(edge.top)}-${Math.round(edge.bottom)}, ${Math.round(rect.left)}-${Math.round(rect.right)} vs ${Math.round(edge.left)}-${Math.round(edge.right)})`);
                break;
            }
        }
    }
    return cut;
}"""

LONG_INVOICE = [
    ("Harbour Gin 700 mL", "24", "42.50"),
    ("Navy Strength Gin 500 mL", "12", "48"),
    ("Kawakawa Bitters 200 mL", "18", "19.50"),
    ("Feijoa Liqueur 500 mL", "6", "36"),
    ("Summer Cup 700 mL, a limited release for the hospitality trade", "6", "39"),
    ("Gift pack: Harbour Gin with two copa glasses", "4", "69"),
    ("Boysenberry Liqueur 500 mL", "6", "34"),
    ("Freight: Wellington CBD", "1", "35"),
]
LONG_INVOICE_TOTAL = "$2,912.00"  # 1020 + 576 + 351 + 216 + 234 + 276 + 204 + 35; no tax rates known yet


def _no_sideways_scroll(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "the page scrolls sideways"


@pytest.mark.parametrize(
    "viewport", [{"width": 375, "height": 812}, {"width": 1280, "height": 800}], ids=["375", "1280"]
)
def test_a_long_invoice_can_be_scrolled_to_every_value_its_totals_and_save(
    xero_invoices, sales_page, db, org, viewport
):
    page = sales_page
    page.set_viewport_size(viewport)
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")

    form = _open_the_invoice_form(page, contact)
    for n, (description, quantity, unit_price) in enumerate(LONG_INVOICE, start=1):
        if n > 1:
            form.get_by_role("button", name="+ Add a line").click()
            # The page puts the cursor in the new line a tick after the click. Typing that starts sooner than any
            # person could would land in the wrong field.
            expect(form.get_by_label(f"Description, line {n}")).to_be_focused()
        line = f"line {n}"
        form.get_by_label(f"Description, {line}").fill(description)
        form.get_by_label(f"Quantity, {line}").fill(quantity)
        form.get_by_label(f"Unit price, {line}").fill(unit_price)

    # Every field, value and total in the sheet can be scrolled to and read whole.
    assert form.locator(".crm-task-sheet__body").evaluate(_CLIPPED_JS) == []
    last = form.locator(".cd-invoice-line").last
    last.scroll_into_view_if_needed()
    expect(last.get_by_label("Unit price, line 8")).to_be_in_viewport()
    expect(last.get_by_label("Unit price, line 8")).to_have_value("35")
    expect(last.locator("[data-cd-line-amount]")).to_contain_text("$35.00")
    totals = form.locator("[data-cd-invoice-totals]")
    totals.scroll_into_view_if_needed()
    expect(totals).to_be_in_viewport()  # and the clip check above proves each figure is shown whole
    expect(totals.locator("[data-cd-total=subtotal]")).to_have_text(LONG_INVOICE_TOTAL)
    expect(totals.locator("[data-cd-total=total]")).to_have_text(LONG_INVOICE_TOTAL)
    save = form.get_by_role("button", name="Save draft")
    expect(save).to_be_in_viewport(ratio=1)  # the footer stays on screen wherever the body is scrolled
    if viewport["width"] <= 480:
        _no_sideways_scroll(page)

    save.click()
    expect(form).to_be_hidden()
    _run_queued_sync(org)
    row = page.locator(".crm-invoice-row").filter(has_text="INV-0001")
    expect(row.locator(".crm-badge")).to_have_text("DRAFT", timeout=SYNC_WAIT_MS)
    (sent,) = xero_invoices.created
    assert [(line["description"], line["quantity"], line["unit_amount"]) for line in sent["line_items"]] == [
        (d, float(q), float(u)) for d, q, u in LONG_INVOICE
    ]

    # The listed invoice, opened: every line, its amount and the totals are readable at this width.
    _open_the_row(row)
    detail = row.locator(".cd-invoice-detail")
    expect(detail).to_be_visible()
    assert detail.evaluate(_CLIPPED_JS) == []
    expect(detail.locator("tbody tr")).to_have_count(len(LONG_INVOICE))
    last_line = detail.locator("tbody tr").last
    last_line.scroll_into_view_if_needed()
    expect(last_line).to_contain_text("Freight: Wellington CBD")
    expect(last_line).to_contain_text("$35.00")
    total = detail.locator(".cd-invoice-totals__grand dd")
    total.scroll_into_view_if_needed()
    expect(total).to_be_in_viewport(ratio=1)
    expect(total).to_have_text(LONG_INVOICE_TOTAL)
    if viewport["width"] <= 480:
        _no_sideways_scroll(page)


# Review of !816 at 375px: a five-figure unit price showed as "2345.67" (its first digit under the
# input's spin buttons and edge), and with a nine-figure total the footer's "Total" label was pushed off the sheet's left edge, because the
# total and both buttons did not fit on one row.
_FOOTER_OUTSIDE_JS = """(footer) => {
    const edge = footer.getBoundingClientRect();
    const out = [];
    for (const el of footer.querySelectorAll("span, strong, button")) {
        const rect = el.getBoundingClientRect();
        if (!rect.width) continue;
        if (rect.left < edge.left - 1 || rect.right > edge.right + 1 || rect.left < 0 || rect.right > innerWidth + 1) {
            out.push(`${el.tagName.toLowerCase()} "${el.textContent.trim().slice(0, 20)}" at ${Math.round(rect.left)}-${Math.round(rect.right)} vs ${Math.round(edge.left)}-${Math.round(edge.right)}`);
        }
    }
    return out;
}"""


def test_on_a_phone_a_large_price_and_the_sheet_footer_are_read_whole(xero_invoices, sales_page, db, org):
    page = sales_page
    page.set_viewport_size({"width": 375, "height": 812})
    _connect(db, org.id)
    contact = _xero_contact(db, org.id, name="Harbour Spirits Co.")

    form = _open_the_invoice_form(page, contact)
    # Bigger than most invoices on purpose: the footer must hold any figure, not just a typical one.
    _fill_the_line(form, "A year's barrel stock, sold whole", "1200", "123456.78")

    assert form.locator(".crm-task-sheet__body").evaluate(_CLIPPED_JS) == []
    expect(form.get_by_label("Unit price, line 1")).to_have_value("123456.78")
    footer = form.locator(".cd-invoice-sheet__footer")
    expect(footer).to_contain_text("$148,148,136.00")
    assert footer.evaluate(_FOOTER_OUTSIDE_JS) == []
    expect(form.get_by_role("button", name="Save draft")).to_be_in_viewport(ratio=1)
    _no_sideways_scroll(page)
