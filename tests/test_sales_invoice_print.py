"""Printing a biz-e invoice (spec sales_without_xero, Print and PDF; SALES-NX-PRINT).

AC8 (PDF and print page carry the same document; Xero invoices still go to Xero), AC9 for print and
PDF, AC10 for printing and the logo, AC15 (logo upload), plus the F1 title and the layout of founder
decision 2. Every request goes through the real routes and access policy. The fixtures are
``tests/test_sales_bize_invoices.py``'s: an org with no Xero tenant whose Xero client refuses to be
built.
"""

from __future__ import annotations

import re
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from PIL import Image
from pypdf import PdfReader

from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.bize_invoices import LOGO_MAX_BYTES
from app.features.crm.services.invoice_document import customer_address_lines
from tests import test_sales_bize_invoices as invoices
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft, _drop_org, _line

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _image(fmt: str, size=(240, 80)) -> bytes:
    out = BytesIO()
    Image.new("RGB", size, (13, 148, 136)).save(out, format=fmt)
    return out.getvalue()


def _set_up(db, shop, **fields):
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    values = {
        "trading_name": "Whistle Test",
        "address": "Unit 1, 2 Test Lane\nGracefield\nLower Hutt 5010",
        "email": "accounts@example.test",
        "phone": "04 000 0000",
        "payment_instructions": "Bank account for payment: 00-0000-0000000-00\nPlease use the invoice number as the reference.",
        "footer_note": "Thanks for your business.",
        **fields,
    }
    for key, value in values.items():
        setattr(settings, key, value)
    contact = shop.contact
    contact.email_address = "buyer@example.test"
    contact.phone_number = "021 000 000"
    contact.addresses = [
        {"type": "STREET", "line1": "9 Street Rd", "city": "Wellington", "postal_code": "6011"},
        {"type": "POBOX", "line1": "PO Box 12", "city": "Lower Hutt", "postal_code": "5040", "country": "New Zealand"},
    ]
    db.commit()
    return settings


def _approved(shop, **fields):
    invoice = _draft(
        shop,
        lines=[
            _line(shop, quantity=3, unit_amount="45.50", description="Wildflower Gin 700ml"),
            {"description": "Freight", "quantity": 1, "unit_amount": "12.00", "gst": False},
        ],
        reference="PO 77",
        **fields,
    )
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def _pdf_text(data: bytes) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(data)).pages)


def _visible_text(html: str) -> str:
    """What a reader sees: no tags, attributes, styles or scripts."""
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


# --- AC8: the PDF and the print page --------------------------------------------------------------


def test_ac8_the_pdf_is_drawn_in_biz_e_with_every_field_of_the_xero_layout(db, shop, xero_calls):
    _set_up(db, shop)
    invoice = _approved(shop)

    resp = shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf" and resp.data[:5] == b"%PDF-"
    assert "attachment" in resp.headers["Content-Disposition"] and "BZ-0001.pdf" in resp.headers["Content-Disposition"]
    assert resp.headers["Cache-Control"] == "private, no-store"
    inline = shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf?inline=1")
    assert inline.status_code == 200 and "inline" in inline.headers["Content-Disposition"]

    text = _pdf_text(resp.data)
    for expected in (
        "Tax invoice",
        "Whistle Test",  # trading name
        "Whistle Test Ltd",  # legal name, as it differs
        "Gracefield",
        "GST: 123-456-789",
        "BZ-0001",
        "PO 77",
        "Corner Store",
        "PO Box 12",  # billing (postal) address, as Xero prints it
        "Lower Hutt 5040",
        "buyer@example.test",
        "Wildflower Gin 700ml",
        "Freight",
        "136.50",  # 3 x 45.50
        "No GST",
        "Subtotal",
        "148.50",  # 136.50 + 12.00
        "Total GST 15%",
        "20.48",  # 15% of 136.50, half-up
        "168.98",
        "$168.98",  # amount due
        "Bank account for payment: 00-0000-0000000-00",
        "Thanks for your business.",
    ):
        assert expected in text, expected
    assert not UUID_RE.search(text), "no UUID is ever shown"
    assert xero_calls == []


def test_ac8_the_print_page_shows_the_same_document_with_customer_left_and_business_right(db, shop):
    _set_up(db, shop)
    invoice = _approved(shop)

    resp = shop.client.get(f"/crm/invoices/{invoice['id']}/print")
    assert resp.status_code == 200, resp.data[:300]
    assert resp.headers["Cache-Control"] == "private, no-store"
    html = resp.get_data(as_text=True)
    visible = _visible_text(html)
    pdf_text = _pdf_text(shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf").data)
    for expected in (
        "Tax invoice",
        "Whistle Test Ltd",
        "GST: 123-456-789",
        "BZ-0001",
        "PO 77",
        "Corner Store",
        "PO Box 12",
        "Wildflower Gin 700ml",
        "Freight",
        "136.50",
        "20.48",
        "168.98",
        "Bank account for payment: 00-0000-0000000-00",
    ):
        assert expected in visible, expected
        assert expected in pdf_text, expected
    assert not UUID_RE.search(visible), "no UUID is ever shown"

    # Decision 2: the customer's details come first (top left), the business's after (top right).
    bill_to, issuer = html.index("data-bill-to"), html.index("data-from")
    assert bill_to < issuer
    assert html.index("Corner Store") < issuer < html.index("Gracefield")
    assert ".ip-from { text-align: right; }" in shop.client.get("/crm/static/css/invoice-print.css").get_data(
        as_text=True
    )
    assert 'href="/api/crm/invoices/' in html and "Download PDF" in html
    assert len(re.findall(r"<tr data-line>", html)) == 2


def test_f1_an_org_not_registered_for_gst_prints_invoice_with_no_gst_anywhere(db, shop):
    _set_up(db, shop, gst_registered=False, gst_number=None)
    invoice = _approved(shop)
    pdf_text = _pdf_text(shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf").data)
    visible = _visible_text(shop.client.get(f"/crm/invoices/{invoice['id']}/print").get_data(as_text=True))
    for text in (pdf_text, visible):
        assert "Invoice" in text and "Tax invoice" not in text
        assert "GST" not in text, "no GST number, column or total"
        assert "148.50" in text  # total = subtotal, no GST


def test_a_draft_prints_marked_draft_with_no_number_and_a_void_marked_void(db, shop):
    _set_up(db, shop)
    draft = _draft(shop)
    pdf_text = _pdf_text(shop.client.get(f"/api/crm/invoices/{draft['id']}/pdf").data)
    page = shop.client.get(f"/crm/invoices/{draft['id']}/print").get_data(as_text=True)
    assert "DRAFT" in pdf_text and "BZ-" not in pdf_text
    assert 'data-status="draft"' in page and "BZ-" not in _visible_text(page)
    assert "draft-invoice.pdf" in shop.client.get(f"/api/crm/invoices/{draft['id']}/pdf").headers["Content-Disposition"]

    approved = _approved(shop)
    assert shop.client.post(f"/api/crm/invoices/{approved['id']}/void").status_code == 200
    pdf_text = _pdf_text(shop.client.get(f"/api/crm/invoices/{approved['id']}/pdf").data)
    assert "VOID" in pdf_text and approved["invoice_number"] in pdf_text


def test_user_text_is_escaped_in_the_pdf_and_the_page(db, shop):
    _set_up(db, shop, trading_name="Fish & <b>Chips</b>")
    shop.contact.name = 'Shop <script>alert("x")</script> & Co'
    db.commit()
    invoice = _draft(shop, lines=[{"description": "<i>Tasting</i> & glasses", "quantity": 1, "unit_amount": "5"}])
    resp = shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf")
    assert resp.status_code == 200
    text = _pdf_text(resp.data)
    assert "Fish & <b>Chips</b>" in text and "<i>Tasting</i> & glasses" in text
    html = shop.client.get(f"/crm/invoices/{invoice['id']}/print").get_data(as_text=True)
    assert "<script>alert" not in html and "&lt;script&gt;" in html


def test_macrons_print_in_the_pdf(db, shop):
    # Helvetica has no ō: without the bundled font "Kōwhai" came out as "K■whai".
    _set_up(db, shop, trading_name="Kōwhai Spirits")
    shop.contact.name = "Ōtaki Bottle Store"
    db.commit()
    invoice = _draft(shop, lines=[{"description": "Mānuka smoked gin", "quantity": 1, "unit_amount": "5"}])
    text = _pdf_text(shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf").data)
    for word in ("Kōwhai Spirits", "Ōtaki Bottle Store", "Mānuka smoked gin"):
        assert word in text, word


def test_the_view_link_of_a_biz_e_invoice_is_its_print_page(shop, xero_calls):
    invoice = _draft(shop)
    resp = shop.client.get(f"/api/crm/invoices/{invoice['id']}/view-url")
    assert resp.status_code == 200 and resp.get_json() == {"view_url": f"/crm/invoices/{invoice['id']}/print"}
    assert xero_calls == []


def test_ac8_a_xero_invoice_pdf_is_still_fetched_from_xero_and_has_no_print_page(db, shop, monkeypatch):
    fetched, pins = [], []
    monkeypatch.setattr(
        xero_api_client_module.XeroAPIClient,
        "__init__",
        lambda self, db, org_id, *, expected_tenant_id=None: pins.append(expected_tenant_id),
    )
    monkeypatch.setattr(
        xero_api_client_module.XeroAPIClient,
        "get_invoice_pdf",
        lambda self, xero_invoice_id: fetched.append(xero_invoice_id) or b"%PDF-from-xero",
    )
    xero = XeroInvoice(
        org_id=shop.org_id,
        source="xero",
        xero_tenant_id="tenant-x",
        xero_invoice_id=f"xero-{uuid4()}",
        invoice_number="INV-0001",
        invoice_type="ACCREC",
        status="AUTHORISED",
        contact_id=shop.contact.id,
    )
    db.add(xero)
    db.commit()
    resp = shop.client.get(f"/api/crm/invoices/{xero.id}/pdf")
    assert resp.status_code == 200 and resp.data == b"%PDF-from-xero"
    assert fetched == [xero.xero_invoice_id]
    assert pins == ["tenant-x"], "asked only of the Xero organisation the invoice came from"
    assert shop.client.get(f"/crm/invoices/{xero.id}/print").status_code == 404


# --- AC9, AC10 ------------------------------------------------------------------------------------


def test_ac9_the_document_is_scoped_to_the_org_without_the_request_tenant_filter(db, shop):
    from app.features.crm.services.bize_invoices import InvoiceNotFoundError
    from app.features.crm.services.invoice_document import build_invoice_document

    invoice = _draft(shop)
    assert build_invoice_document(db, shop.org_id, UUID(invoice["id"])).customer_name == "Corner Store"
    with pytest.raises(InvoiceNotFoundError):
        build_invoice_document(db, uuid4(), UUID(invoice["id"]))


def test_ac9_another_org_gets_404_for_print_and_pdf_and_never_sees_the_logo(db, shop, flask_app):  # noqa: F811
    _set_up(db, shop)
    invoice = _approved(shop)
    assert (
        shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(_image("PNG")), "l.png")}).status_code
        == 200
    )
    other = OrganisationFactory()
    db.commit()
    try:
        stranger = user_client(db, flask_app, other)
        assert stranger.get(f"/crm/invoices/{invoice['id']}/print").status_code == 404
        assert stranger.get(f"/api/crm/invoices/{invoice['id']}/pdf").status_code == 404
        assert stranger.get(f"/api/crm/invoices/{invoice['id']}/view-url").status_code == 404
        assert stranger.get(f"/api/crm/invoices/{uuid4()}/view-url").status_code == 404
        assert stranger.get("/api/crm/invoice-settings/logo").status_code == 404
        assert stranger.get("/crm/invoices/not-a-uuid/print").status_code == 404
        assert stranger.get("/api/crm/invoices/not-a-uuid/pdf").status_code == 404
    finally:
        _drop_org(db, other.id)


def test_ac10_a_view_only_user_can_print_but_only_sales_manage_changes_the_logo(db, shop, flask_app):  # noqa: F811
    invoice = _draft(shop)
    viewer = user_client(db, flask_app, shop.org, permissions=["sales.view"])
    assert viewer.get(f"/crm/invoices/{invoice['id']}/print").status_code == 200
    assert viewer.get(f"/api/crm/invoices/{invoice['id']}/pdf").status_code == 200
    assert (
        viewer.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(_image("PNG")), "l.png")}).status_code
        == 403
    )
    assert viewer.delete("/api/crm/invoice-settings/logo").status_code == 403
    recorder = user_client(db, flask_app, shop.org, permissions=["sales.view", "sales.record"])
    assert (
        recorder.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(_image("PNG")), "l.png")}).status_code
        == 403
    )
    db.expire_all()
    assert db.query(SalesInvoiceSettings.logo).filter(SalesInvoiceSettings.org_id == shop.org_id).scalar() is None
    nobody = user_client(db, flask_app, shop.org, permissions=["production.view"])
    assert nobody.get(f"/crm/invoices/{invoice['id']}/print").status_code == 403
    assert nobody.get(f"/api/crm/invoices/{invoice['id']}/pdf").status_code == 403


# --- AC15: the logo -------------------------------------------------------------------------------


def _stored_logo(db, shop):
    db.expire_all()
    return (
        db.query(SalesInvoiceSettings.logo, SalesInvoiceSettings.logo_mime)
        .filter(SalesInvoiceSettings.org_id == shop.org_id)
        .one()
    )


@pytest.mark.parametrize("fmt, mime", [("PNG", "image/png"), ("JPEG", "image/jpeg")])
def test_ac15_a_png_or_jpeg_logo_is_stored_served_and_printed(db, shop, fmt, mime):
    _set_up(db, shop)
    content = _image(fmt)
    resp = shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(content), "anything.bin")})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["settings"]["has_logo"] is True
    assert tuple(_stored_logo(db, shop)) == (content, mime)

    served = shop.client.get("/api/crm/invoice-settings/logo")
    assert served.status_code == 200 and served.data == content
    assert served.mimetype == mime
    assert served.headers["X-Content-Type-Options"] == "nosniff"
    assert served.headers["Cache-Control"] == "private, no-store"

    invoice = _draft(shop)
    page = shop.client.get(f"/crm/invoices/{invoice['id']}/print").get_data(as_text=True)
    assert '<img class="ip-logo" src="/api/crm/invoice-settings/logo"' in page
    pdf = PdfReader(BytesIO(shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf").data))
    assert pdf.pages[0].images, "the logo is drawn on the PDF"

    assert shop.client.delete("/api/crm/invoice-settings/logo").status_code == 200
    assert tuple(_stored_logo(db, shop)) == (None, None)
    assert shop.client.get("/api/crm/invoice-settings/logo").status_code == 404
    page = shop.client.get(f"/crm/invoices/{invoice['id']}/print").get_data(as_text=True)
    assert "ip-logo" not in page
    assert not PdfReader(BytesIO(shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf").data)).pages[0].images


@pytest.mark.parametrize(
    "content, name, mimetype, status",
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "logo.png", "image/png", 400),
        (b"<html><body>hi</body></html>", "logo.jpg", "image/jpeg", 400),
        (b"\x89PNG\r\n\x1a\n" + b"not really a png" * 10, "logo.png", "image/png", 400),
        (b"\xff\xd8\xff" + b"not really a jpeg" * 10, "logo.jpg", "image/jpeg", 400),
        (b"GIF89a" + b"\x00" * 64, "logo.gif", "image/gif", 400),
        (b"", "logo.png", "image/png", 400),
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * LOGO_MAX_BYTES, "big.png", "image/png", 413),
    ],
    ids=["svg-renamed", "html-renamed", "png-header-only", "jpeg-header-only", "gif", "empty", "over-512kb"],
)
def test_ac15_a_logo_that_is_not_a_small_png_or_jpeg_is_refused_and_nothing_stored(
    db, shop, content, name, mimetype, status
):
    resp = shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(content), name, mimetype)})
    assert resp.status_code == status, resp.get_json()
    assert tuple(_stored_logo(db, shop)) == (None, None)


def _damaged_png() -> bytes:
    """A PNG whose header reads fine but whose image data fails its checksum."""
    png = bytearray(_image("PNG"))
    at = png.index(b"IDAT") + 8
    png[at] ^= 0xFF
    return bytes(png)


def test_ac15_a_png_whose_data_is_damaged_is_refused(db, shop):
    resp = shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(_damaged_png()), "l.png")})
    assert resp.status_code == 400, resp.get_json()
    assert tuple(_stored_logo(db, shop)) == (None, None)


def test_ac15_a_logo_just_under_the_limit_is_accepted_and_one_byte_over_is_not(db, shop):
    # A real PNG padded to exactly the limit with a trailing chunk-free tail still decodes.
    png = _image("PNG")
    exact = png + b"\x00" * (LOGO_MAX_BYTES - len(png))
    assert len(exact) == LOGO_MAX_BYTES
    assert (
        shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(exact), "l.png")}).status_code == 200
    )
    over = exact + b"\x00"
    resp = shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(over), "l.png")})
    assert resp.status_code == 413
    assert _stored_logo(db, shop).logo == exact, "the refused upload changed nothing"


def test_ac15_a_logo_upload_without_a_file_is_400(shop):
    assert shop.client.put("/api/crm/invoice-settings/logo", data={}).status_code == 400


# --- addresses and the settings page ---------------------------------------------------------------


def test_the_billing_address_prefers_the_postal_address_then_the_street(shop):
    contact = shop.contact
    contact.addresses = [{"type": "STREET", "line1": "9 Street Rd", "city": "Wellington", "postal_code": "6011"}]
    assert customer_address_lines(contact) == ["9 Street Rd", "Wellington 6011"]
    contact.addresses.append({"type": "POBOX", "line1": "PO Box 12", "region": "Hutt", "country": "NZ"})
    assert customer_address_lines(contact) == ["PO Box 12", "Hutt", "NZ"]
    contact.addresses = None
    assert customer_address_lines(contact) == []


def test_sales_settings_shows_invoice_details_to_an_org_that_issues_in_biz_e(db, shop):
    html = shop.client.get("/crm/configuration").get_data(as_text=True)
    assert "data-ss-invoice-details" in html and "data-ss-logo-input" in html
    assert 'data-invoice-details="true"' in html


def test_sales_settings_hides_invoice_details_from_a_xero_org_that_never_set_them_up(db, flask_app):  # noqa: F811
    from app.core.utils.time import utc_now
    from app.features.crm.models.xero_tenant import XeroTenant

    org = OrganisationFactory()
    db.commit()
    try:
        db.add(XeroTenant(org_id=org.id, xero_tenant_id=str(uuid4()), xero_tenant_name="X", connected_at=utc_now()))
        db.commit()
        html = user_client(db, flask_app, org).get("/crm/configuration").get_data(as_text=True)
        assert "data-ss-invoice-details" not in html and 'data-invoice-details="false"' in html
    finally:
        from app.features.crm.models.xero_tenant import XeroTenant as Tenant

        db.rollback()
        db.query(Tenant).filter(Tenant.org_id == org.id).delete(synchronize_session=False)
        db.commit()
        _drop_org(db, org.id)


# --- review-nx !847 (Codex, 2026-12-16) -----------------------------------------------------------
# 1. A reprint keeps the GST registration and number the invoice was approved under.
# 2. A unit price prints at the precision it was saved with (up to 4 places).
# 3. A line too tall for one page splits across pages instead of failing the PDF.
# 4. A JPEG cut short is refused on upload, and one already saved never stops a PDF.


def _both(shop, invoice_id) -> tuple[str, str]:
    pdf = shop.client.get(f"/api/crm/invoices/{invoice_id}/pdf")
    assert pdf.status_code == 200, pdf.data[:300]
    page = shop.client.get(f"/crm/invoices/{invoice_id}/print")
    assert page.status_code == 200
    return _pdf_text(pdf.data), _visible_text(page.get_data(as_text=True))


def test_a_reprint_keeps_the_gst_and_gst_number_it_was_issued_with(db, shop):
    settings = _set_up(db, shop)
    issued = _approved(shop)
    assert issued["total_tax"] == pytest.approx(20.48)

    # De-registering afterwards rewrites no issued invoice.
    settings.gst_registered, settings.gst_number = False, None
    db.commit()
    for text in _both(shop, issued["id"]):
        for expected in ("Tax invoice", "GST: 123-456-789", "Total GST 15%", "20.48", "168.98", "15%"):
            assert expected in text, expected

    # And an invoice issued while not registered stays a plain invoice after registering.
    plain = _approved(shop)
    assert plain["total_tax"] == 0
    settings.gst_registered, settings.gst_number = True, "987-654-321"
    db.commit()
    for text in _both(shop, plain["id"]):
        assert "Tax invoice" not in text and "GST" not in text
        assert "148.50" in text
    # The earlier invoice still shows the number it was issued under, not the new one.
    assert all("123-456-789" in text and "987-654-321" not in text for text in _both(shop, issued["id"]))


def test_an_invoice_approved_before_gst_was_kept_still_shows_the_gst_it_charged(db, shop):
    settings = _set_up(db, shop)
    issued = _approved(shop)
    row = db.get(XeroInvoice, UUID(issued["id"]))
    row.issuer_gst_registered = row.issuer_gst_number = None  # as approved before this revision
    settings.gst_registered = False
    db.commit()
    for text in _both(shop, issued["id"]):
        assert "Tax invoice" in text and "20.48" in text and "Total GST 15%" in text


def _edit_gin_price(shop, issued, unit_amount, **gin):
    """PATCH the approved invoice's lines by their saved ids, changing only the gin's price."""
    gin_line, freight = issued["line_items"]
    resp = shop.client.patch(
        f"/api/crm/invoices/{issued['id']}",
        json={
            "line_items": [
                {
                    **_line(shop, quantity=3, unit_amount=unit_amount, description="Wildflower Gin 700ml"),
                    "id": gin_line["id"],
                    **gin,
                },
                {"id": freight["id"], "description": "Freight", "quantity": 1, "unit_amount": "12.00"},
            ]
        },
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def test_editing_an_issued_invoice_after_deregistering_keeps_the_gst_it_was_issued_with(db, shop):
    settings = _set_up(db, shop)
    issued = _approved(shop)
    assert (issued["sub_total"], issued["total_tax"], issued["total"]) == pytest.approx((148.50, 20.48, 168.98))
    settings.gst_registered, settings.gst_number = False, None
    db.commit()

    # A price-only edit (no gst field) still charges GST on the gin, as the invoice was issued.
    edited = _edit_gin_price(shop, issued, "46.00")
    assert (edited["sub_total"], edited["total_tax"], edited["total"]) == pytest.approx((150.00, 20.70, 170.70))
    for text in _both(shop, issued["id"]):
        for expected in ("Tax invoice", "GST: 123-456-789", "Total GST 15%", "20.70", "170.70", "15%"):
            assert expected in text, expected
        assert "150.00" in text


def test_editing_an_issued_invoice_after_registering_adds_no_gst_and_prints_no_new_number(db, shop):
    settings = _set_up(db, shop, gst_registered=False, gst_number=None)
    issued = _approved(shop)
    assert issued["total_tax"] == 0
    settings.gst_registered, settings.gst_number = True, "987-654-321"
    db.commit()

    # Asking for GST on a line of an invoice issued unregistered charges none.
    edited = _edit_gin_price(shop, issued, "46.00", gst=True)
    assert (edited["sub_total"], edited["total_tax"], edited["total"]) == pytest.approx((150.00, 0, 150.00))
    for text in _both(shop, issued["id"]):
        assert "Tax invoice" not in text and "GST" not in text and "987-654-321" not in text
        assert "150.00" in text


def test_an_invoice_item_on_an_issued_invoice_keeps_the_gst_it_was_issued_with(db, shop):
    """The catalogue fills a line's blanks, but the invoice's own GST registration decides the GST."""
    settings = _set_up(db, shop)
    resp = shop.client.post(
        "/api/crm/invoice-items", json={"code": "TOUR", "description": "Tour", "unit_price": "100.00", "gst": True}
    )
    assert resp.status_code == 201, resp.get_json()
    item = resp.get_json()["item"]
    issued = _approved(shop, line_items=[{"invoice_item_id": item["id"], "quantity": 1}])
    assert issued["total_tax"] == pytest.approx(15)
    settings.gst_registered, settings.gst_number = False, None
    db.commit()

    kept = {"id": issued["line_items"][0]["id"], "invoice_item_id": item["id"], "quantity": 2}
    added = {"invoice_item_id": item["id"], "quantity": 1}
    resp = shop.client.patch(f"/api/crm/invoices/{issued['id']}", json={"line_items": [kept, added]})

    assert resp.status_code == 200, resp.get_json()
    edited = resp.get_json()["invoice"]
    assert (edited["sub_total"], edited["total_tax"], edited["total"]) == pytest.approx((300, 45, 345))
    for text in _both(shop, issued["id"]):
        assert "Tax invoice" in text and "345.00" in text


def test_editing_an_invoice_approved_before_gst_was_kept_fixes_the_gst_it_charged(db, shop):
    settings = _set_up(db, shop)
    issued = _approved(shop)
    row = db.get(XeroInvoice, UUID(issued["id"]))
    row.issuer_gst_registered = row.issuer_gst_number = None  # as approved before this revision
    settings.gst_registered = False
    db.commit()

    edited = _edit_gin_price(shop, issued, "46.00")
    assert edited["total_tax"] == pytest.approx(20.70)
    db.expire_all()
    row = db.get(XeroInvoice, UUID(issued["id"]))
    assert row.issuer_gst_registered is True
    for text in _both(shop, issued["id"]):
        assert "Tax invoice" in text and "20.70" in text and "Total GST 15%" in text


def test_a_four_place_unit_price_prints_as_saved_and_reconciles(db, shop):
    _set_up(db, shop)
    invoice = _draft(shop, lines=[_line(shop, quantity=1000, unit_amount="0.0125", description="Label")])
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200, resp.get_json()
    for text in _both(shop, invoice["id"]):
        assert "0.0125" in text and "12.50" in text
        assert not re.search(r"\b0\.01\b", text), "the price is never rounded to 2 places"
    # Whole-cent prices still print with 2 places, never 4.
    for text in _both(shop, _approved(shop)["id"]):
        assert "45.50" in text and "45.5000" not in text


def test_a_line_taller_than_a_page_splits_across_pages_and_keeps_every_word(db, shop):
    _set_up(db, shop)
    words = [f"word{i:04d}" for i in range(420)]
    description = " ".join(words)
    assert 3700 < len(description) <= 4000
    invoice = _draft(shop, lines=[_line(shop, quantity=1, unit_amount="10", description=description)])
    assert shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve").status_code == 200

    resp = shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf")
    assert resp.status_code == 200, resp.data[:300]
    pdf = PdfReader(BytesIO(resp.data))
    assert len(pdf.pages) >= 2
    text = _pdf_text(resp.data)
    assert [w for w in words if w not in text] == []


def _truncated_jpeg() -> bytes:
    """A real JPEG with its final part missing: Pillow's verify() passes it, decoding it fails."""
    out = BytesIO()
    Image.effect_noise((240, 80), 64).convert("RGB").save(out, format="JPEG", quality=95)
    data = out.getvalue()
    return data[: len(data) * 2 // 3]


def test_a_truncated_jpeg_logo_is_refused_and_a_saved_one_never_stops_the_pdf(db, shop):
    settings = _set_up(db, shop)
    jpeg = _truncated_jpeg()
    with Image.open(BytesIO(jpeg)) as image:
        image.verify()  # the trap: the structural check alone accepts it

    resp = shop.client.put("/api/crm/invoice-settings/logo", data={"logo": (BytesIO(jpeg), "l.jpg")})
    assert resp.status_code == 400, resp.get_json()
    assert tuple(_stored_logo(db, shop)) == (None, None)

    # One saved before uploads were fully decoded: the PDF still downloads, without the logo.
    settings = db.query(SalesInvoiceSettings).filter(SalesInvoiceSettings.org_id == shop.org_id).one()
    settings.logo, settings.logo_mime = jpeg, "image/jpeg"
    db.commit()
    invoice = _approved(shop)
    resp = shop.client.get(f"/api/crm/invoices/{invoice['id']}/pdf")
    assert resp.status_code == 200, resp.data[:300]
    pdf = PdfReader(BytesIO(resp.data))
    assert not pdf.pages[0].images
    assert "BZ-" in _pdf_text(resp.data)
