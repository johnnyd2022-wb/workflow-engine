"""A waiting sale's alert says what to do in words, whatever the reason (ALERT-REASON-WORDS)."""

import re
from datetime import date
from pathlib import Path

import pytest

from app.features.crm.services import mapping_rules, sales_traceability_service
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.crm.services.waiting_words import UNKNOWN, WORDS
from app.features.inventory.checks.stock_integrity import run_stock_integrity_check
from tests.factories import OrganisationFactory

LINE = {"invoice_id": "i", "invoice_number": "INV-1", "line_key": "1"}
CODES = [*WORDS, "a_new_code", None]


def _line(code):
    if code == "pick_batches":
        return {**LINE, "reason": "returned_conflict", "conflict": "pick_batches"}
    return {**LINE, "reason": code}


@pytest.fixture
def alerts(db, monkeypatch):
    org = OrganisationFactory()
    org.go_live_date = date(2026, 1, 1)
    db.commit()

    def run(*lines):
        monkeypatch.setattr(SalesTraceabilityService, "_unmatched_sales_lines", lambda *_a, **_k: list(lines))
        return run_stock_integrity_check(org.id, db).data["system_alerts"]

    return run


@pytest.mark.parametrize("code", CODES)
def test_an_alert_says_what_to_do_and_shows_no_code(alerts, code):
    (alert,) = alerts(_line(code))
    status, action = WORDS.get(code, UNKNOWN)
    said, restricted = alert["description"], alert["restricted"]["show"]["description"]
    assert said.startswith(status) and said.endswith(f" {action}.")
    assert restricted.startswith(status) and restricted.endswith("Someone with sales access can match or correct it.")
    for text in (said, restricted):
        assert "_" not in text and "Reason:" not in text and ".." not in text and "?." not in text


def test_people_without_sales_access_get_one_alert_for_each_thing_to_do(alerts):
    lines = [_line("returned_conflict"), _line("pick_batches"), _line("pick_batches")]
    shown = {(a["restricted"]["show"]["id"], a["restricted"]["show"]["title"]) for a in alerts(*lines)}
    assert shown == {
        ("sales-unmatched:returned_conflict", "1 sale needs a batch match"),
        ("sales-unmatched:pick_batches", "2 sales need a batch match"),
    }


def test_every_reason_the_code_gives_has_words():
    source = "".join(Path(m.__file__).read_text() for m in (sales_traceability_service, mapping_rules))
    given = set()
    for said in re.findall(r"""(?:\breason = |"reason": )([^\n]+)""", source):
        given |= set(re.findall(r'"([a-z_]+)"', re.sub(r'strategy == "\w+"|\w+\["reason"\]|"message".*', "", said)))
    assert {"unmapped", "choose_site", "awaiting_assignment", "mapping_off", "credited"} <= given
    assert given <= set(WORDS), given - set(WORDS)
