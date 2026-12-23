"""Focused checks for the self-contained NP3 evidence-register PDF."""

from io import BytesIO

import pytest
from PIL import Image as PilImage
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NullObject
from reportlab.pdfgen.canvas import Canvas

from app.features.compliant.np3_evidence_pdf import build_np3_evidence_register_pdf


def _audit():
    return {
        "verification": {"date": "2026-09-19", "verifier": "Verifier", "location": "Site"},
        "rows": [
            {
                "category": "Documentation and record keeping",
                "control_id": "documentation-record-keeping",
                "topic": "Keep records",
                "requirement_summary": "Keep accurate records.",
                "state": "ready",
                "history": [
                    {
                        "title": "Daily review",
                        "created_at": "2026-09-19T08:30:00Z",
                        "signed_off_by": "Operations manager",
                        "how_we_meet": "The register is reviewed before production starts.",
                        "evidence_fields": {"review_result": "No gaps found"},
                    }
                ],
                "derived_evidence": [{"title": "Active Core evidence", "detail": "Evidence file retained in Core."}],
            },
            {
                "category": "Documentation and record keeping",
                "control_id": "delegation",
                "topic": "Delegation",
                "requirement_summary": "Record who is delegated.",
                "state": "ready",
                "history": [],
                "derived_evidence": [],
            },
            {
                "category": "Traceability",
                "control_id": "trace-and-recall",
                "topic": "Trace and recall",
                "requirement_summary": "Trace product to its inputs.",
                "state": "missing",
                "history": [],
                "derived_evidence": [],
            },
        ],
    }


def _png() -> bytes:
    image = PilImage.new("RGB", (80, 40), color="navy")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _pdf() -> bytes:
    output = BytesIO()
    canvas = Canvas(output)
    canvas.drawString(72, 720, "Original uploaded PDF evidence")
    canvas.save()
    return output.getvalue()


def test_register_pdf_orders_checks_and_includes_recorded_answers_and_images():
    output = build_np3_evidence_register_pdf(
        _audit(),
        [{"file_name": "cleaning-photo.png", "mime_type": "image/png", "content": _png(), "checksum_sha256": "a" * 64}],
    )

    reader = PdfReader(BytesIO(output))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)

    assert output.startswith(b"%PDF-")
    assert text.index("Documentation and record keeping") < text.index("Traceability")
    assert "The register is reviewed before production starts." in text
    assert "cleaning-photo.png" in text


def test_register_pdf_flows_checks_in_one_section_together_but_breaks_page_between_sections():
    output = build_np3_evidence_register_pdf(_audit(), [])
    reader = PdfReader(BytesIO(output))

    # cover, "Documentation and record keeping" (2 checks, compact -- not one page each),
    # then a fresh page for "Traceability".
    assert len(reader.pages) == 3
    assert "Page 1" in (reader.pages[0].extract_text() or "")
    assert "Page 2" in (reader.pages[1].extract_text() or "")
    assert "Page 3" in (reader.pages[2].extract_text() or "")
    same_section_page = reader.pages[1].extract_text() or ""
    assert "Keep records" in same_section_page and "Delegation" in same_section_page
    assert "Trace and recall" in (reader.pages[2].extract_text() or "")
    assert "Trace and recall" not in same_section_page  # a new category starts its own page


def test_register_pdf_appends_uploaded_pdf_and_embeds_non_renderable_upload():
    output = build_np3_evidence_register_pdf(
        _audit(),
        [
            {
                "file_name": "supplier-certificate.pdf",
                "mime_type": "application/pdf",
                "content": _pdf(),
                "checksum_sha256": "b" * 64,
            },
            {
                "file_name": "instrument-export.bin",
                "mime_type": "application/octet-stream",
                "content": b"binary evidence",
                "checksum_sha256": "c" * 64,
            },
        ],
    )

    reader = PdfReader(BytesIO(output))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)

    assert "Original uploaded PDF evidence" in text
    assert "instrument-export.bin" in text
    assert len(reader.pages) >= 5


def test_staff_training_is_one_row_per_person_per_date_with_names_and_competency():
    def entry(person, day, topic):
        return {
            "employee_name": person,
            "fields": {"event_date": day, "employee_name": person, "training_topic": topic},
        }

    audit = _audit()
    audit["rows"][0].update(
        control_id="staff-competency",
        topic="Competency in management",
        log_entries=[
            entry("Nikolai Scott", "2026-02-02", "cleaning-and-sanitising"),
            entry("Johnny Dempsey", "2025-02-02", "hand-washing-clean-clothing"),
            entry("Johnny Dempsey", "2026-02-02", "cleaning-and-sanitising"),
            entry("Johnny Dempsey", "2026-02-02", "hand-washing-clean-clothing"),
        ],
    )

    text = "\n".join(
        page.extract_text() for page in PdfReader(BytesIO(build_np3_evidence_register_pdf(audit, []))).pages
    )

    assert text.count("Johnny Dempsey") == 2  # one row per date, not one per training
    assert "Hand washing and wearing clean clothing; Cleaning and sanitising" in text.replace("\n", " ")
    assert "hand-washing-clean-clothing" not in text  # readable names, not stored keys
    assert text.count("Competent") >= 3
    assert text.index("Johnny Dempsey") < text.index("Nikolai Scott")


# --- an upload that can't be shown is said to be, and its original goes with the pack -----------

UPLOAD_WIDTH = 99  # no page of the register itself is this wide


def _upload(damage=None, pages=3) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(UPLOAD_WIDTH, 200)
    if damage:
        damage(writer)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _wrong_page_type(*numbers):
    def damage(writer):
        # Looked up before any is damaged: pypdf stops counting a page once its type is wrong.
        for page in [writer.pages[number].get_object() for number in numbers]:
            page[NameObject("/Type")] = NameObject("/Pagex")

    return damage


def _tree(writer):
    return writer._root_object["/Pages"].get_object()


def _no_pages(writer):
    _tree(writer)[NameObject("/Kids")] = ArrayObject()


def _missing_page(kid):
    def damage(writer):
        _tree(writer)["/Kids"][1] = kid

    return damage


def _pack(content, mime_type="application/pdf"):
    """The pack with this one upload: ``(its text, the upload's own pages in it, embedded files)``."""
    upload = {"file_name": "certificate", "mime_type": mime_type, "content": content}
    reader = PdfReader(BytesIO(build_np3_evidence_register_pdf(_audit(), [upload])))
    text = " ".join(" ".join((page.extract_text() or "").split()) for page in reader.pages)
    assert "Trace and recall" in text, "the rest of the register is still there"
    return text, sum(page.mediabox.width == UPLOAD_WIDTH for page in reader.pages), dict(reader.attachments)


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(_wrong_page_type(0, 1, 2), id="opens but has no readable page"),
        pytest.param(_no_pages, id="opens but lists no pages"),
        pytest.param(_wrong_page_type(1), id="one page of three unreadable"),
        pytest.param(_missing_page(NullObject()), id="one page of three missing"),
        pytest.param(_missing_page(DictionaryObject()), id="one page of three empty"),
    ],
)
def test_a_pdf_whose_pages_cannot_all_be_read_says_so_and_is_embedded(damage):
    content = _upload(damage)
    text, pages, embedded = _pack(content)
    assert "The PDF could not be rendered. Its original file is embedded below." in text
    assert pages == 0, "never part of a document passed off as all of it"
    assert embedded == {"certificate": [content]}


def test_a_pdf_that_fails_part_way_leaves_no_stray_pages(monkeypatch):
    append = PdfWriter.append

    def fails_after_a_page(self, source, *args, **kwargs):
        reader = source if isinstance(source, PdfReader) else PdfReader(source)
        if reader.pages[0].mediabox.width != UPLOAD_WIDTH:
            return append(self, source, *args, **kwargs)
        self.add_page(reader.pages[0])
        raise ValueError("second page is damaged")

    monkeypatch.setattr(PdfWriter, "append", fails_after_a_page)
    content = _upload()
    text, pages, embedded = _pack(content)
    assert "The PDF could not be rendered." in text and pages == 0
    assert embedded == {"certificate": [content]}


@pytest.mark.parametrize("image_format, mime_type", [("JPEG", "image/jpeg"), ("PNG", "image/png")])
def test_an_image_cut_short_does_not_stop_the_pack(image_format, mime_type):
    output = BytesIO()
    PilImage.effect_noise((300, 300), 60).convert("RGB").save(output, format=image_format)
    content = output.getvalue()[: len(output.getvalue()) // 2]
    text, _pages, embedded = _pack(content, mime_type)
    assert "This image could not be rendered, but its original file is embedded with this PDF." in text
    assert embedded == {"certificate": [content]}


def test_an_empty_upload_is_named_as_unavailable():
    text, pages, embedded = _pack(b"")
    assert "certificate" in text and "The original uploaded file was unavailable" in text
    assert (pages, embedded) == (0, {})


def test_a_sound_pdf_goes_in_whole_and_is_not_embedded_as_well():
    text, pages, embedded = _pack(_upload())
    assert (pages, embedded) == (3, {}) and "could not be rendered" not in text
