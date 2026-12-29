"""A record too long for one page no longer stops the inspector pack or the NP3 register from being made."""

from io import BytesIO

import pytest
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate

from app.features.compliant.licensing_pack_pdf import build_licensing_pack_pdf
from app.features.compliant.np3_evidence_pdf import _log_table, _styles

LONG = "First words. " + "Incident logged. " * 230 + "Last words."  # 3,933 characters; the log takes 4,000


def _entry(number: int, description: str) -> dict:
    return {
        "occurred_at": "2026-12-24T18:00:00",
        "kind_label": "Incident",
        "location": f"Bar {number}",
        "description": description,
        "action_taken": "None",
        "staff_name": "Ana",
        "reference": f"REF{number}",
    }


def _pages(content: bytes) -> list[str]:
    return [" ".join(page.extract_text().split()) for page in PdfReader(BytesIO(content)).pages]


def _pack(*descriptions: str) -> list[str]:
    log = [_entry(number, text) for number, text in enumerate(descriptions)]
    data = {"licences": [], "managers": [], "checks": [], "log": log}
    return _pages(build_licensing_pack_pdf("Test Bar", data, [], "Ana"))


def test_the_inspector_pack_holds_all_of_a_very_long_incident():
    text = " ".join(_pack("Short one.", LONG, "After it."))
    assert text.count("Incident logged.") == 230
    assert "First words." in text and "Last words." in text and "After it." in text


def test_ordinary_incidents_are_never_cut_in_two():
    pages = _pack(*[f"Begin{n} " + "some words about it " * 20 + f"End{n}" for n in range(30)])
    assert len(pages) > 2
    for n in range(30):
        assert any(f"Begin{n} " in page and f"End{n} " in f"{page} " for page in pages), n


@pytest.mark.parametrize("before", range(9, 15))
def test_a_very_long_incident_leaves_the_ordinary_ones_whole(before):
    """Codex on !1100: with one long incident in the table, an ordinary one was cut in two as well."""
    ordinary = [f"Begin{n} " + "Customer refused service. " * 9 + f"End{n}" for n in range(before + 6)]
    pages = _pack(*ordinary[:before], LONG, *ordinary[before:])
    assert "Last words." in " ".join(pages)
    for n in range(before + 6):
        assert any(f"Begin{n} " in page and f"End{n} " in f"{page} " for page in pages), n


def test_the_np3_register_holds_all_of_a_very_long_note():
    story, content = [], BytesIO()
    _log_table(story, ["Employee", "Notes"], [["Ana", LONG], ["Bo", "After it."]], [30 * mm, 35 * mm], _styles())
    SimpleDocTemplate(content, pagesize=A4, topMargin=18 * mm, bottomMargin=18 * mm).build(story)
    text = " ".join(_pages(content.getvalue()))
    assert text.count("Incident") == text.count("logged.") == 230
    assert "First words." in text and "Last" in text and "After it." in text
