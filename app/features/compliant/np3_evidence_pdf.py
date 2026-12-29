"""Build the human-readable NP3 evidence register PDF.

The register is deliberately assembled on the server.  That keeps uploaded evidence in
the exported record (rather than leaving an auditor with a list of links that need an
active session), and preserves the same category/check order as the NP3 workspace.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from html import escape
from io import BytesIO
from typing import Any

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.core.utils.time import nz_date_words
from app.features.compliant.modules.nz_alcohol.np3_audit import (
    NP3_TRAINING_CATEGORIES,
    training_category_key,
    training_category_label,
)
from app.features.compliant.pdf_rows import table_of_text

_LEGACY_COMPETENCY = {"observed-competent": "Competent", "refresher-needed": "Refresher needed"}

_PAGE_WIDTH, _PAGE_HEIGHT = A4
_DOCUMENTATION_CONTROL = "documentation-record-keeping"


def _styles() -> dict[str, ParagraphStyle]:
    styles = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "NP3RegisterTitle",
            parent=styles["Title"],
            fontName="Helvetica-Bold",
            fontSize=25,
            leading=31,
            textColor=colors.HexColor("#123f3a"),
            alignment=TA_CENTER,
        ),
        "subtitle": ParagraphStyle(
            "NP3RegisterSubtitle",
            parent=styles["Normal"],
            fontSize=10,
            leading=15,
            textColor=colors.HexColor("#52606d"),
            alignment=TA_CENTER,
        ),
        "brand": ParagraphStyle(
            "NP3RegisterBrand",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=16,
            textColor=colors.HexColor("#123f3a"),
        ),
        "section": ParagraphStyle(
            "NP3RegisterSection",
            parent=styles["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=17,
            leading=22,
            textColor=colors.HexColor("#123f3a"),
            spaceBefore=6,
            spaceAfter=10,
        ),
        "check": ParagraphStyle(
            "NP3RegisterCheck",
            parent=styles["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=17,
            textColor=colors.HexColor("#172033"),
            spaceBefore=5,
            spaceAfter=6,
        ),
        "label": ParagraphStyle(
            "NP3RegisterLabel",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#175c52"),
            spaceBefore=6,
            spaceAfter=2,
        ),
        "body": ParagraphStyle(
            "NP3RegisterBody",
            parent=styles["Normal"],
            fontSize=9.4,
            leading=14,
            textColor=colors.HexColor("#27364a"),
            spaceAfter=4,
        ),
        "muted": ParagraphStyle(
            "NP3RegisterMuted",
            parent=styles["Normal"],
            fontSize=8.5,
            leading=12,
            textColor=colors.HexColor("#5d6778"),
            spaceAfter=4,
        ),
        "table": ParagraphStyle(
            "NP3RegisterTable",
            parent=styles["Normal"],
            fontSize=7.3,
            leading=9,
            textColor=colors.HexColor("#27364a"),
        ),
        "table_header": ParagraphStyle(
            "NP3RegisterTableHeader",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.3,
            leading=9,
            textColor=colors.HexColor("#123f3a"),
        ),
        "placeholder": ParagraphStyle(
            "NP3RegisterPlaceholder",
            parent=styles["Normal"],
            fontSize=6.5,
            leading=8,
            alignment=TA_CENTER,
            textColor=colors.HexColor("#8a94a3"),
        ),
    }


def _text(value: Any) -> str:
    return escape("" if value is None else str(value)).replace("\n", "<br/>")


def _paragraph(story: list[Any], text: Any, style: ParagraphStyle) -> None:
    if text not in (None, "", {}, []):
        story.append(Paragraph(_text(text), style))


def _header_footer(canvas, document) -> None:
    canvas.saveState()
    canvas.setStrokeColor(colors.HexColor("#dce4e9"))
    canvas.line(18 * mm, 13 * mm, _PAGE_WIDTH - 18 * mm, 13 * mm)
    canvas.setFont("Helvetica", 7.5)
    canvas.setFillColor(colors.HexColor("#5d6778"))
    canvas.drawString(18 * mm, 8.5 * mm, "NP3 register")
    canvas.drawRightString(_PAGE_WIDTH - 18 * mm, 8.5 * mm, f"Page {document.page}")
    canvas.restoreState()


def _segment_with_footer(story: list[Any], page_offset: int = 0) -> bytes:
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title="NP3 register",
        author="Workflow Engine",
    )

    def numbered_footer(canvas, doc) -> None:
        original_page = doc.page
        doc.page = original_page + page_offset
        try:
            _header_footer(canvas, doc)
        finally:
            doc.page = original_page

    document.build(story, onFirstPage=numbered_footer, onLaterPages=numbered_footer)
    return buffer.getvalue()


def _append_document(writer: PdfWriter, story: list[Any]) -> None:
    writer.append(BytesIO(_segment_with_footer(story, len(writer.pages))))


def _date_only(value: Any) -> str:
    """Render a log date without exposing an irrelevant submission timestamp."""
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            try:
                return date.fromisoformat(value).isoformat()
            except ValueError:
                return value
    return "Not recorded"


def _table_cell(value: Any, styles: dict[str, ParagraphStyle], *, header: bool = False) -> Paragraph:
    return Paragraph(_text(value), styles["table_header" if header else "table"])


def _log_table(
    story: list[Any],
    headers: list[str],
    records: list[list[Any]],
    widths: list[float],
    styles: dict[str, ParagraphStyle],
) -> None:
    data = [[_table_cell(header, styles, header=True) for header in headers]]
    data.extend([_table_cell(value, styles) for value in record] for record in records)
    table = table_of_text(data, widths, A4[1] - 36 * mm - 20)  # less the margins and padding
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8f1ef")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#c9d8d5")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(table)


def _employee_log_answers(story: list[Any], row: dict[str, Any], styles: dict[str, ParagraphStyle]) -> bool:
    """Render roster log records using the employee selected in the evidence itself."""
    control_id = row.get("control_id")
    if control_id not in {"staff-competency", "health-and-sickness"}:
        return False
    entries = row.get("log_entries") or []
    if not entries:
        return False

    if control_id == "staff-competency":
        # One row per person per training date, listing what they completed that day.
        order = {key: index for index, (key, _label, _controls) in enumerate(NP3_TRAINING_CATEGORIES)}
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in entries:
            fields = entry.get("fields") or {}
            employee = entry.get("employee_name") or "Not recorded"
            event_date = _date_only(fields.get("event_date"))
            group = grouped.setdefault((employee, event_date), {"topics": {}, "results": [], "notes": []})
            topic = fields.get("training_topic")
            if topic:
                key = training_category_key(topic)
                group["topics"][key] = training_category_label(topic)
            # Entries written before the register was simplified may still carry these.
            result = _LEGACY_COMPETENCY.get(fields.get("competency_result", ""), "Competent")
            if result not in group["results"]:
                group["results"].append(result)
            if fields.get("review_notes") and fields["review_notes"] not in group["notes"]:
                group["notes"].append(fields["review_notes"])
        records = [
            [
                employee,
                event_date,
                "; ".join(
                    label for _key, label in sorted(group["topics"].items(), key=lambda t: (order.get(t[0], 99), t[1]))
                )
                or "Not recorded",
                "; ".join(group["results"]),
                "; ".join(group["notes"]),
            ]
            for (employee, event_date), group in grouped.items()
        ]
        # Newest first within each person.
        records.sort(key=lambda record: record[1], reverse=True)
        records.sort(key=lambda record: record[0].casefold())
        _log_table(
            story,
            ["Employee", "Date", "Training / task", "Competency", "Notes"],
            records,
            [28 * mm, 20 * mm, 78 * mm, 24 * mm, 30 * mm],
            styles,
        )
        return True

    records = []
    for entry in entries:
        fields = entry.get("fields") or {}
        records.append(
            [
                entry.get("employee_name") or "Not recorded",
                _date_only(fields.get("event_date")),
                fields.get("food_safety_decision") or "Not recorded",
                _date_only(fields.get("return_review_date")) if fields.get("return_review_date") else "Not recorded",
                fields.get("manager_notes") or "",
            ]
        )
    _log_table(
        story,
        ["Employee", "Date", "Decision", "Return review", "Notes"],
        records,
        [30 * mm, 20 * mm, 43 * mm, 42 * mm, 35 * mm],
        styles,
    )
    return True


def _answers(story: list[Any], row: dict[str, Any], styles: dict[str, ParagraphStyle]) -> None:
    history = row.get("history") or []
    story.append(Paragraph("Recorded answers", styles["label"]))
    if _employee_log_answers(story, row, styles):
        # The table holds the log. Whatever isn't in it, or says how an entry was closed, still has to be shown.
        history = [event for event in history if event.get("closed") or not event.get("log_entry")]
        if not history:
            return
    if not history:
        story.append(Paragraph("No user response has been recorded for this check yet.", styles["muted"]))
        return
    for event in history:
        title = event.get("title") or "Recorded response"
        when = event.get("created_at") or "Date not recorded"
        signed = event.get("signed_off_by") or ""
        _paragraph(story, f"{title} · {when}" + (f" · {signed}" if signed else ""), styles["body"])
        _paragraph(story, event.get("how_we_meet"), styles["body"])
        if closed := event.get("closed"):
            _paragraph(
                story,
                f"Closed {nz_date_words(datetime.fromisoformat(str(closed['at'])))} by {closed['by']}: {closed['note']}",
                styles["body"],
            )
        for key, value in (event.get("evidence_fields") or {}).items():
            label = str(key).replace("_", " ").capitalize()
            _paragraph(story, f"{label}: {value}", styles["body"])


def _core_evidence(story: list[Any], row: dict[str, Any], styles: dict[str, ParagraphStyle]) -> None:
    evidence = row.get("derived_evidence") or []
    if not evidence:
        return
    story.append(Paragraph("Linked operational evidence", styles["label"]))
    for item in evidence:
        _paragraph(story, f"{item.get('title') or 'Operational evidence'} — {item.get('detail') or ''}", styles["body"])


def _leaves(node: Any) -> int:
    """How many pages a PDF's page tree lists, readable or not."""
    node = node.get_object() if node is not None else None
    if not isinstance(node, dict) or "/Kids" not in node:
        return 1
    return sum(_leaves(kid) for kid in node["/Kids"])


def _reads_whole(content: bytes) -> bool:
    """Every page of this PDF can go into the pack. pypdf drops a page it can't make sense of without
    saying so, and can fail after adding some, so it is tried on a scratch document first."""
    reader = PdfReader(BytesIO(content))
    scratch = PdfWriter()
    scratch.append(reader)
    return 0 < len(scratch.pages) == _leaves(reader.trailer["/Root"]["/Pages"])


def _image_story(evidence: dict[str, Any], styles: dict[str, ParagraphStyle]) -> tuple[list[Any], bool]:
    story: list[Any] = [Paragraph("Uploaded evidence", styles["label"])]
    _paragraph(story, f"{evidence['file_name']} · {evidence['mime_type']}", styles["body"])
    try:
        image = Image(BytesIO(evidence["content"]))
        image._restrictSize(170 * mm, 190 * mm)
        # Only drawing reads the whole image, and a damaged one must not stop the pack: draw it once here.
        _segment_with_footer([image])
        story.extend([Spacer(1, 3 * mm), image])
        return story, True
    except Exception:
        story.append(
            Paragraph(
                "This image could not be rendered, but its original file is embedded with this PDF.", styles["muted"]
            )
        )
    return story, False


def _attachment_cover(evidence: dict[str, Any], styles: dict[str, ParagraphStyle], note: str) -> list[Any]:
    return [
        Paragraph("Uploaded evidence", styles["section"]),
        Paragraph(_text(evidence["file_name"]), styles["check"]),
        Paragraph(_text(note), styles["body"]),
        Paragraph(
            _text(f"File type: {evidence['mime_type']} · SHA-256: {evidence.get('checksum_sha256') or 'not recorded'}"),
            styles["muted"],
        ),
    ]


_PRODUCT_IMAGE_SIZE = 24 * mm


def _product_photo(jpeg: bytes | None, styles: dict[str, ParagraphStyle]) -> Any:
    """The product's photo inside a fixed square, or the same square drawn empty (no photo)."""
    if jpeg:
        photo = Image(BytesIO(jpeg))
        photo._restrictSize(_PRODUCT_IMAGE_SIZE, _PRODUCT_IMAGE_SIZE)
        return photo
    frame = Table(
        [[Paragraph("No photo", styles["placeholder"])]],
        colWidths=[_PRODUCT_IMAGE_SIZE],
        rowHeights=[_PRODUCT_IMAGE_SIZE],
    )
    frame.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f3f6f8")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#dce4e9")),
                ("ROUNDEDCORNERS", [2 * mm] * 4),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return frame


def _products_story(
    products: list[dict[str, Any]], images: dict[str, bytes], styles: dict[str, ParagraphStyle]
) -> list[Any]:
    """Finished products, so a verifier can match a bottle on the shelf to the records."""
    story: list[Any] = [Paragraph("Finished products", styles["section"]), Spacer(1, 2 * mm)]
    _paragraph(story, "Each product made by a Production workflow, with its photo from Production.", styles["muted"])
    rows = [
        [
            _product_photo(images.get(str(product.get("process_id"))), styles),
            [
                Paragraph(_text(product.get("label") or product.get("name")), styles["check"]),
                Paragraph(_text(f"Made by the {product.get('workflow')} workflow"), styles["muted"]),
            ],
        ]
        for product in products
    ]
    table = Table(rows, colWidths=[_PRODUCT_IMAGE_SIZE + 6 * mm, None])
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 3 * mm),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3 * mm),
                ("LINEBELOW", (0, 0), (-1, -2), 0.35, colors.HexColor("#dce4e9")),
            ]
        )
    )
    story.append(table)
    return story


def build_np3_evidence_register_pdf(
    audit: dict[str, Any],
    uploaded_evidence: list[dict[str, Any]],
    record_files: dict[str, dict[str, Any]] | None = None,
    product_images: dict[str, bytes] | None = None,
) -> bytes:
    """Return a printable, self-contained NP3 evidence register.

    Images are rendered inside the documentation/record-keeping check.  Uploaded PDFs
    are appended at that same point as their original pages.  A non-renderable upload is
    retained as a PDF attachment and given a readable cover page with its checksum.  Files
    attached to a check's own attestations and log entries (``record_files``, keyed by file
    id) are placed the same way at the check they belong to.
    """
    styles = _styles()
    writer = PdfWriter()
    verification = audit.get("verification") or {}
    cover = [
        Paragraph("● biz-e", styles["brand"]),
        Paragraph("Production control for manufacturing teams", styles["muted"]),
        Spacer(1, 82 * mm),
        Paragraph("NP3 register", styles["title"]),
        Spacer(1, 6 * mm),
        Paragraph("Verification evidence, answers and supporting files", styles["subtitle"]),
        Spacer(1, 18 * mm),
        Paragraph(_text(f"Prepared {datetime.now(UTC).strftime('%d %B %Y, %H:%M UTC')}"), styles["subtitle"]),
        Paragraph(_text(f"Organisation: {audit.get('org_name') or 'Not recorded'}"), styles["subtitle"]),
        Paragraph(_text(f"Verification date: {verification.get('date') or 'Not set'}"), styles["subtitle"]),
    ]
    _append_document(writer, cover)
    if audit.get("products"):
        # ``product_images`` holds small JPEGs keyed by workflow id; a product without one gets the drawn square.
        _append_document(writer, _products_story(audit["products"], product_images or {}, styles))

    category = None
    story: list[Any] = []
    for row in audit.get("rows") or []:
        if row.get("category") != category:
            category = row.get("category")
            # Only break when continuing an open segment -- `story` is already empty right after
            # an uploaded PDF forced a segment split, and that split already starts a fresh page.
            if story:
                story.append(PageBreak())
            story.extend([Paragraph(_text(category), styles["section"]), Spacer(1, 2 * mm)])
        story.append(Paragraph(_text(row.get("topic")), styles["check"]))
        _paragraph(story, row.get("requirement_summary"), styles["body"])
        _paragraph(story, f"Current status: {str(row.get('state') or '').title()}", styles["muted"])
        _answers(story, row, styles)
        _core_evidence(story, row, styles)
        story.append(Spacer(1, 6 * mm))
        attachments = list(uploaded_evidence) if row.get("control_id") == _DOCUMENTATION_CONTROL else []
        # Files attached to this check's own attestations and log entries, oldest record first.
        for item in reversed([*(row.get("history") or []), *(row.get("log_entries") or [])]):
            for attached in item.get("files") or []:
                attachments.append((record_files or {}).get(attached["id"]) or {**attached, "content": None})
        for evidence in attachments:
            mime_type = (evidence.get("mime_type") or "").lower()
            content = evidence.get("content")
            if not content:
                story.extend(
                    _attachment_cover(
                        evidence,
                        styles,
                        "The original uploaded file was unavailable when this register was generated.",
                    )
                )
                continue
            if mime_type in {"image/jpeg", "image/jpg", "image/png"}:
                image_story, rendered = _image_story(evidence, styles)
                story.extend(image_story)
                if not rendered:
                    writer.add_attachment(evidence["file_name"], content)
                continue
            _append_document(writer, story)
            story = []
            _append_document(
                writer, _attachment_cover(evidence, styles, "The original PDF pages follow this cover sheet.")
            )
            if mime_type == "application/pdf":
                try:
                    whole = _reads_whole(content)
                except Exception:
                    whole = False
                if whole:
                    writer.append(BytesIO(content))
                    continue
                _append_document(
                    writer,
                    _attachment_cover(
                        evidence, styles, "The PDF could not be rendered. Its original file is embedded below."
                    ),
                )
            writer.add_attachment(evidence["file_name"], content)
    if story:
        _append_document(writer, story)

    output = BytesIO()
    writer.write(output)
    return output.getvalue()
