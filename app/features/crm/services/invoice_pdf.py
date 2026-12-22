"""The PDF of a Biz-E invoice, drawn in Biz-E with reportlab (SALES-NX-PRINT).

Laid out like a Xero invoice (founder decision 2): the title top left and the logo top right; the
customer's billing details on the left and the business's name, address and GST number on the right;
a row with the amount due, dates, number and reference; the lines; the totals on the right; how to pay
below. Every piece of user-entered text is escaped before it reaches a ``Paragraph`` (reportlab reads
``Paragraph`` text as markup).
"""

from __future__ import annotations

from html import escape
from io import BytesIO
from pathlib import Path

from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.features.crm.services.invoice_document import InvoiceDocument, money_with_symbol
from app.observability import get_logger

logger = get_logger(__name__)

# Helvetica has no macrons: "Kōwhai" would print as "K■whai". DejaVu Sans (bundled, Bitstream Vera
# licence: app/features/crm/fonts/LICENSE-DejaVu.txt) covers every letter of te reo Māori and more.
_FONT_DIR = Path(__file__).resolve().parents[1] / "fonts"
FONT, FONT_BOLD = "InvoiceSans", "InvoiceSans-Bold"


def _register_fonts() -> tuple[str, str]:
    try:
        if FONT not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(FONT, str(_FONT_DIR / "DejaVuSans.ttf")))
            pdfmetrics.registerFont(TTFont(FONT_BOLD, str(_FONT_DIR / "DejaVuSans-Bold.ttf")))
        return FONT, FONT_BOLD
    except Exception:  # noqa: BLE001 - a missing font file must never stop the invoice
        logger.warning("invoice_pdf_font_missing", font_dir=str(_FONT_DIR))
        return "Helvetica", "Helvetica-Bold"


_REGULAR, _BOLD_FONT = _register_fonts()
INK = colors.HexColor("#111827")
MUTED = colors.HexColor("#4b5563")
RULE = colors.HexColor("#9ca3af")
LOGO_MAX_W = 60 * mm
LOGO_MAX_H = 22 * mm

_BASE = ParagraphStyle("base", fontName=_REGULAR, fontSize=9, leading=12.5, textColor=INK)
_RIGHT = ParagraphStyle("right", parent=_BASE, alignment=TA_RIGHT)
_BOLD = ParagraphStyle("bold", parent=_BASE, fontName=_BOLD_FONT)
_BOLD_RIGHT = ParagraphStyle("bold_right", parent=_RIGHT, fontName=_BOLD_FONT)
_LABEL = ParagraphStyle("label", parent=_BASE, fontSize=8.5, textColor=MUTED)
_FIGURE = ParagraphStyle("figure", parent=_BASE, fontName=_BOLD_FONT, fontSize=11, leading=14)
_TITLE = ParagraphStyle("title", parent=_BASE, fontName=_BOLD_FONT, fontSize=22, leading=26)
_STAMP = ParagraphStyle("stamp", parent=_BASE, fontName=_BOLD_FONT, fontSize=11, textColor=colors.HexColor("#b91c1c"))
_HEAD = ParagraphStyle("head", parent=_BASE, fontSize=9, textColor=MUTED)
_HEAD_R = ParagraphStyle("head_r", parent=_HEAD, alignment=TA_RIGHT)
_DUE = ParagraphStyle("due", parent=_BASE, fontName=_BOLD_FONT, fontSize=13, leading=16, alignment=TA_RIGHT)


def _p(text: str | None, style: ParagraphStyle = _BASE) -> Paragraph:
    return Paragraph(escape("" if text is None else str(text)), style)


def _block(lines: list[str | None], style: ParagraphStyle = _BASE) -> Paragraph:
    return Paragraph("<br/>".join(escape(line) for line in lines if line), style)


def _logo(logo: bytes | None):
    if not logo:
        return Spacer(1, 1)
    try:
        # reportlab decodes the image only when it draws the page, past this try. Decode it here
        # first, so a logo saved before uploads were fully decoded (a truncated JPEG) is skipped
        # instead of failing the whole download.
        with PILImage.open(BytesIO(logo)) as decoded:
            decoded.load()
        image = Image(BytesIO(logo))
        scale = min(LOGO_MAX_W / image.imageWidth, LOGO_MAX_H / image.imageHeight, 1)
        image.drawWidth, image.drawHeight = image.imageWidth * scale, image.imageHeight * scale
        image.hAlign = "RIGHT"
        return image
    except Exception:  # noqa: BLE001 - a logo that won't draw must never stop the invoice
        logger.warning("invoice_pdf_logo_unreadable")
        return Spacer(1, 1)


def render_invoice_pdf(doc: InvoiceDocument, logo: bytes | None = None) -> bytes:
    buffer = BytesIO()
    page = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"{doc.title} {doc.number or ''}".strip(),
        author=doc.business_name,
    )
    width = page.width
    story: list = []

    title_cell = [_p(doc.title, _TITLE)]
    if doc.stamp:
        title_cell.append(_p(doc.stamp.upper(), _STAMP))
    head = Table([[title_cell, _logo(logo)]], colWidths=[width * 0.5, width * 0.5])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    story += [head, Spacer(1, 8 * mm)]

    bill_to = [_p("Bill to", _BOLD), _block([doc.customer_name, *doc.customer_address])]
    contact = [line for line in (doc.customer_email, doc.customer_phone) if line]
    if contact:
        bill_to += [Spacer(1, 2 * mm), _block(contact)]
    issuer_lines = [doc.legal_name, *doc.business_address, doc.business_email, doc.business_phone]
    issuer = [_p(doc.business_name, _BOLD_RIGHT), _block(issuer_lines, _RIGHT)]
    if doc.gst_number:
        issuer += [Spacer(1, 2 * mm), _p(f"GST: {doc.gst_number}", _RIGHT)]
    parties = Table([[bill_to, issuer]], colWidths=[width * 0.55, width * 0.45])
    parties.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (0, 0), 0)]))
    story += [parties, Spacer(1, 7 * mm)]

    facts = [
        ("Amount due", money_with_symbol(doc.amount_due, doc.currency)),
        ("Issue date", doc.issue_date),
        ("Due date", doc.due_date or "—"),
        ("Invoice number", doc.number or "Draft"),
    ]
    if doc.reference:
        facts.append(("Reference", doc.reference))
    strip = Table([[[_p(label, _LABEL), _p(value, _FIGURE)] for label, value in facts]])
    strip.setStyle(TableStyle([("LEFTPADDING", (0, 0), (0, 0), 0), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [strip, Spacer(1, 6 * mm)]

    header = [_p("Description", _HEAD), _p("Quantity", _HEAD_R), _p("Price", _HEAD_R)]
    widths = [0.52, 0.13, 0.13]
    if doc.show_gst:
        header.append(_p("GST", _HEAD_R))
        widths.append(0.1)
    header.append(_p("Amount", _HEAD_R))
    widths.append(1 - sum(widths))
    rows = [header]
    for line in doc.lines:
        description = line.description if not line.item_code else f"{line.item_code} · {line.description}"
        row = [_p(description), _p(line.quantity, _RIGHT), _p(line.unit_price, _RIGHT)]
        if doc.show_gst:
            row.append(_p(line.gst, _RIGHT))
        row.append(_p(line.amount, _RIGHT))
        rows.append(row)
    table = Table(rows, colWidths=[width * w for w in widths], repeatRows=1, splitInRow=1)
    table.setStyle(
        TableStyle(
            [
                ("LINEABOVE", (0, 0), (-1, 0), 1.2, MUTED),
                ("LINEBELOW", (0, 0), (-1, -1), 0.5, RULE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story += [table, Spacer(1, 4 * mm)]

    totals = [[_p("Subtotal"), _p(doc.subtotal, _RIGHT)]]
    if doc.show_gst:
        totals.append([_p("Total GST 15%"), _p(doc.gst_total, _RIGHT)])
    total_row = len(totals)
    totals.append([_p("Total", _BOLD), _p(doc.total, ParagraphStyle("tr", parent=_RIGHT, fontName=_BOLD_FONT))])
    if doc.amount_paid:
        totals.append([_p("Less amount paid"), _p(doc.amount_paid, _RIGHT)])
    totals.append([_p("Amount due"), _p(money_with_symbol(doc.amount_due, doc.currency), _DUE)])
    sums = Table(totals, colWidths=[width * 0.22, width * 0.18], hAlign="RIGHT")
    sums.setStyle(
        TableStyle(
            [
                ("LINEABOVE", (0, len(totals) - 1), (-1, len(totals) - 1), 0.5, RULE),
                ("LINEABOVE", (0, total_row), (-1, total_row), 0.5, RULE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story += [sums, Spacer(1, 8 * mm)]

    if doc.payment_instructions:
        story += [_p("How to pay", _BOLD), _block(doc.payment_instructions), Spacer(1, 5 * mm)]
    if doc.footer_note:
        story += [_block(doc.footer_note, _LABEL)]

    page.build(story)
    return buffer.getvalue()
