"""The call-list builder's CSV formatter keeps every venue, or says why it can't (WB AUDIT-CALL-LIST-CSV)."""

import csv
import io
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / ".claude/agents/skills/call-list-builder/scripts/format_call_list.py"
HEADINGS = "Store Name,Address,Phone,Priority,Suburb"
VENUE = "Café Kōwhai,1 Test Street,000 000,High,Ponsonby"


def run(tmp_path, *lines, encoding="utf-8"):
    raw = tmp_path / "raw.csv"
    raw.write_bytes("\r\n".join(lines).encode(encoding))
    env = {"PYTHONIOENCODING": "utf-8"}
    done = subprocess.run(
        [sys.executable, SCRIPT, raw, "--region", "Auckland"], capture_output=True, encoding="utf-8", env=env
    )
    return done, list(csv.DictReader(io.StringIO(done.stdout)))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_a_venue_survives_with_or_without_a_byte_order_mark(tmp_path, encoding):
    done, rows = run(tmp_path, HEADINGS, VENUE, encoding=encoding)
    assert done.returncode == 0, done.stderr
    assert [(row["Store Name"], row["Phone"], row["Priority"]) for row in rows] == [("Café Kōwhai", "000 000", "High")]
    assert "rows_written=1" in done.stderr


@pytest.mark.parametrize(
    "headings, named",
    [
        ("Shop,Address,Phone,Priority,Suburb", "Store Name or Bar Name"),
        ("Store Name,Address,Phone,Priority,Area", "Suburb"),
        ("", "Store Name or Bar Name"),
    ],
)
def test_a_missing_column_is_refused_by_name(tmp_path, headings, named):
    done, _ = run(tmp_path, headings, VENUE if headings else "")
    assert done.returncode == 2 and done.stdout == ""
    assert f"has no column for: {named}" in done.stderr


def test_another_encoding_is_refused_in_plain_words(tmp_path):
    done, _ = run(tmp_path, HEADINGS, "Café,1 Test Street,000 000,High,Ponsonby", encoding="cp1252")
    assert done.returncode == 2 and done.stdout == ""
    assert "is not UTF-8" in done.stderr and "Traceback" not in done.stderr


def test_a_short_row_is_kept_and_a_nameless_one_is_counted(tmp_path):
    done, rows = run(tmp_path, HEADINGS, "Short Shop,2 Test Street", ",3 Test Street,000 000,Low,Ponsonby")
    assert done.returncode == 0, done.stderr
    assert [row["Store Name"] for row in rows] == ["Short Shop"]
    assert "rows_without_a_name_dropped=1" in done.stderr
