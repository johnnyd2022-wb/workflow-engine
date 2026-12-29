"""Answering a sale that an old entry may have under another number: it's there, or it is owed
(EXCISE-OLD-ROW-ANSWER)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal

import pytest

from app.core.db.models.audit_log import AuditLog
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.modules.nz_alcohol import excise, late_removals
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_duty_paid import charged
from tests.test_excise_old_rows import AUG, BATCH, JUL, LATER, OCT, SEP, SHAPES, books, make_old  # noqa: F401
from tests.test_excise_site_switch import TODAY, switch  # noqa: F401 -- shared fixture

URL = "/api/compliant/nz-alcohol/excise/left-out"
ANSWERS = pytest.mark.parametrize("owed", [False, True], ids=["it is there", "it is owed"])


def _answer(db, org_id, month, row, owed, today=LATER, **licence):
    made = late_removals.leave_out(
        db,
        org_id,
        month,
        "monthly",
        record=row["record"],
        belongs_to=date.fromisoformat(row["belongs_to"]),
        quantity=Decimal(row["quantity"]),
        reason="Checked",
        user_id=None,
        today=today,
        owed=owed,
        **licence,
    )
    db.commit()
    return made


@pytest.fixture
def doubtful(books, request):
    """July is an old entry. Its sale of 6 has a new number, and a date in July still or in the open September."""
    sale = books.sell(6, JUL, "INV-900")
    books.lodge(JUL, BATCH)
    books.change(sale, "INV-901", request.param)
    books.sale = sale
    yield books
    books.db.rollback()
    books.db.query(ExciseLeftOutRemoval).filter_by(org_id=books.org_id).delete()
    books.db.commit()


in_july = pytest.mark.parametrize("doubtful", [date(2026, 7, 20)], indirect=True)
in_an_open_month = pytest.mark.parametrize("doubtful", [date(2026, 9, 20)], indirect=True)


@in_july
@ANSWERS
def test_an_answer_settles_a_sale_in_the_lodged_month(doubtful, owed):
    (row,) = doubtful.draft(AUG)["to_check"]
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed)
    assert doubtful.says(AUG) == (6 if owed else 0, [])
    assert charged(doubtful.lodge(AUG)) == (6 if owed else 0)
    assert doubtful.says(SEP) == (0, [])


@in_an_open_month
@ANSWERS
def test_an_answer_settles_a_sale_moved_to_an_open_month(doubtful, owed):
    (row,) = doubtful.draft(AUG)["to_check"]
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed)
    assert [doubtful.says(month) for month in (AUG, SEP)] == [(0, []), (6 if owed else 0, [])]
    for month in (AUG, SEP):
        doubtful.lodge(month)
    assert doubtful.says(OCT) == (0, [])


@in_july
@ANSWERS
def test_an_answer_holds_when_the_sale_is_edited_later(doubtful, owed):
    """Only the 2 extra are owed on top of what the answer settled."""
    (row,) = doubtful.draft(AUG)["to_check"]
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed)
    doubtful.change(doubtful.sale, "INV-902", units=8)
    assert doubtful.says(AUG) == (8 if owed else 2, [])


@in_july
def test_a_sale_found_on_an_old_entry_can_grow_back_to_what_that_has(doubtful):
    """The entry has 6. The sale is down to 2 when somebody finds it there, then up to 8: 4 more may be on it too, so
    they are asked about. The entry has no room for the last 2, so those are owed."""
    doubtful.change(doubtful.sale, "INV-902", units=2)
    (row,) = doubtful.draft(AUG)["to_check"]
    assert row["quantity"] == "2"
    _answer(doubtful.db, doubtful.org_id, AUG, row, False)
    doubtful.change(doubtful.sale, "INV-902", units=8)
    assert doubtful.says(AUG) == (2, [("INV-902", "4", "78.97")])
    (row,) = doubtful.draft(AUG)["to_check"]
    _answer(doubtful.db, doubtful.org_id, AUG, row, False)
    assert doubtful.says(AUG) == (2, [])


def _two_more(books, *, same_batch=False):
    """2 more on the same invoice, from another batch or a separate line."""
    other = books.lot if same_batch else books.world["lot"]("VAT45", 100)
    books.db.add(
        SalesFifoAllocation(
            org_id=books.org_id,
            xero_invoice_id=books.sale.xero_invoice_id,
            xero_line_key="l2" if same_batch else "l1",
            inventory_item_id=other.id,
            product_name=other.name,
            quantity=2,
            unit=other.unit,
        )
    )
    books.db.commit()


@in_july
@pytest.mark.parametrize("first", ["6", "2"])
@pytest.mark.parametrize("there", ["6", "2"])
def test_a_later_yes_keeps_what_was_said_to_be_owed(doubtful, first, there):
    """Codex on !1084: both batches answered before lodging, one "No, charge for it" and one "Yes, it's there"."""
    _two_more(doubtful)
    for units in (first, {"6": "2", "2": "6"}[first]):
        (row,) = [row for row in doubtful.draft(AUG)["to_check"] if row["quantity"] == units]
        _answer(doubtful.db, doubtful.org_id, AUG, row, owed=units != there)
    assert doubtful.says(AUG) == (8 - int(there), [])
    assert charged(doubtful.lodge(AUG)) == 8 - int(there)
    assert doubtful.says(SEP) == (0, [])


@in_july
@pytest.mark.parametrize("first", ["6", "2"])
@pytest.mark.parametrize("paid", ["6", "2"])
def test_leaving_one_batch_out_keeps_the_other_owed(doubtful, first, paid):
    """Codex on !1084: both are owed, then the duty on one is paid separately."""
    _two_more(doubtful)
    for units in (first, {"6": "2", "2": "6"}[first]):
        (row,) = [row for row in doubtful.draft(AUG)["to_check"] if row["quantity"] == units]
        _answer(doubtful.db, doubtful.org_id, AUG, row, owed=True)
    (row,) = [row for row in doubtful.draft(AUG)["adjustments"] if row["quantity"] == paid]
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed=None)
    assert doubtful.says(AUG) == (8 - int(paid), [])


@in_july
@pytest.mark.parametrize("first", ["6", "2"])
@pytest.mark.parametrize("six_is_there", [True, False])
def test_an_answer_is_only_for_the_units_it_was_asked_about(doubtful, first, six_is_there):
    """Codex on !1084: 2 more are then sold from another batch. Whichever is answered first, the other stays in
    question, is charged for only if its own answer says so, and is never charged for again."""
    db, org_id = doubtful.db, doubtful.org_id
    _two_more(doubtful)
    owed = {"6": not six_is_there, "2": True}
    rows = {row["quantity"]: row for row in doubtful.draft(AUG)["to_check"]}
    assert set(rows) == {"6", "2"}
    second = {"6": "2", "2": "6"}[first]
    _answer(db, org_id, AUG, rows[first], owed[first])
    charged_first = int(first) if owed[first] else 0
    assert doubtful.says(AUG)[0] == charged_first
    assert [row["quantity"] for row in doubtful.draft(AUG)["to_check"]] == [second]
    # It stays in question over an entry lodged meanwhile.
    assert charged(doubtful.lodge(AUG)) == charged_first
    (row,) = doubtful.draft(SEP)["to_check"]
    _answer(db, org_id, SEP, row, owed[second])
    assert doubtful.says(SEP) == (int(second) if owed[second] else 0, [])
    doubtful.lodge(SEP)
    assert doubtful.says(OCT) == (0, [])


@in_july
def test_an_answer_somebody_else_has_already_given_is_refused(doubtful):
    """Codex on !1084: two people have the same question open. One says it is owed. The other's "Yes, it's there" is
    out of date and must not take it off the entry."""
    db, client = doubtful.db, doubtful.world["client"]
    (row,) = doubtful.draft(AUG)["to_check"]
    body = {
        "period_start": "2026-08-01",
        "reason": "Checked",
        **{k: row[k] for k in ("record", "belongs_to", "quantity")},
    }
    assert client.post(URL, json={**body, "owed": True}).status_code == 201
    assert client.post(URL, json={**body, "owed": False}).status_code == 409
    db.expire_all()
    assert doubtful.says(AUG) == (6, [])
    # Leaving a late sale out because its duty was paid another way still works, and answers no question.
    assert client.post(URL, json=body).status_code == 201
    db.expire_all()
    assert doubtful.says(AUG) == (0, [])


@in_july
def test_a_question_is_not_answered_by_leaving_a_late_sale_out(doubtful):
    (row,) = doubtful.draft(AUG)["to_check"]
    body = {
        "period_start": "2026-08-01",
        "reason": "Checked",
        **{k: row[k] for k in ("record", "belongs_to", "quantity")},
    }
    assert doubtful.world["client"].post(URL, json=body).status_code == 409


@in_july
def test_putting_it_back_charges_for_it(doubtful):
    (row,) = doubtful.draft(AUG)["to_check"]
    left = _answer(doubtful.db, doubtful.org_id, AUG, row, owed=False)
    late_removals.put_back(doubtful.db, doubtful.org_id, left.id, None)
    doubtful.db.commit()
    assert doubtful.says(AUG) == (6, [])


@in_july
def test_only_a_sale_to_check_can_be_called_owed(doubtful):
    """One already in the totals would only be marked as left out and put back, for nothing."""
    (row,) = doubtful.draft(AUG)["to_check"]
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed=True)
    (late,) = doubtful.draft(AUG)["adjustments"]
    with pytest.raises(late_removals.NotOnEntryError):
        _answer(doubtful.db, doubtful.org_id, AUG, late, owed=True)


@ANSWERS
def test_a_licence_answers_for_an_entry_lodged_as_one_site(switch, owed):
    sale = switch.sell(6, JUL, number="INV-900")
    make_old(switch.lodge(JUL), BATCH)
    sale.invoice_number, sale.date = "INV-901", AUG.replace(day=20)
    switch.db.commit()
    switch.several()
    one = switch.licence("CCA-1", switch.main)
    (row,) = switch.draft(AUG, one)["to_check"]
    _answer(switch.db, switch.org_id, AUG, row, owed, TODAY, licence_id=one.id)
    drafts = [switch.draft(month, one) for month in (AUG, SEP)]
    assert [(charged(d), d["to_check"]) for d in drafts] == [(6 if owed else 0, []), (0, [])]


@pytest.fixture
def ended(switch):
    """The licence ended with July, which was lodged as one site: INV-901 has no entry to be asked about on."""
    sale = switch.sell(6, JUL, number="INV-900")
    make_old(switch.lodge(JUL), BATCH)
    sale.invoice_number, sale.date = "INV-901", date(2026, 7, 20)
    switch.db.commit()
    switch.several()
    switch.licence("CCA-1", switch.main, until="2026-07-31")
    return switch


def _left(books, today=None):
    today = today or TODAY
    paid = DutyPaid(books.db, books.org_id)
    return excise.not_on_an_entry(books.db, books.org_id, "monthly", today, paid)


@ANSWERS
def test_a_sale_no_entry_can_show_is_answered_on_the_summary(ended, owed):
    (row,) = _left(ended)
    assert (row["reference"], row["still"], row["licence"]) == ("INV-901", "to_check", "CCA-1")
    kept = _answer(ended.db, ended.org_id, None, row, owed, TODAY)
    assert str(kept.licence_id) == row["licence_id"] and "still" not in kept.removal
    assert _left(ended) == []
    if owed:  # which gives the licence one more entry, for it to go on
        assert charged(ended.draft(AUG, DutyPaid(ended.db, ended.org_id).register[0])) == 6


def test_a_late_sale_with_no_licence_registered_is_said_to_be_paid(switch):
    """Several sites on, no licence yet: there is no entry for a sale July was lodged without."""
    switch.lodge(JUL)
    switch.sell(6, JUL, number="INV-LATE")
    switch.several()
    (row,) = _left(switch)
    assert (row["reference"], row["still"], row["licence_id"]) == ("INV-LATE", "to_charge", None)
    _answer(switch.db, switch.org_id, None, row, None, TODAY)
    assert _left(switch) == []


def test_the_summary_saves_an_answer(ended, world):
    (row,) = _left(ended, date.today())
    body = {"reason": "Already on the July 2026 entry", "owed": False}
    body |= {key: row[key] for key in ("record", "belongs_to", "quantity")}
    answer = world["client"].post(URL, json=body)
    assert (answer.status_code, answer.get_json()) == (201, {"draft": None})
    assert world["client"].post(URL, json=body).status_code == 409
    ended.db.expire_all()
    assert _left(ended, date.today()) == []


@in_july
@ANSWERS
def test_the_page_saves_the_answer_and_who_gave_it(doubtful, owed):
    db, client = doubtful.db, doubtful.world["client"]
    (row,) = doubtful.draft(AUG)["to_check"]
    body = {"period_start": "2026-08-01", "reason": "Not on the July 2026 entry", "owed": owed}
    body |= {key: row[key] for key in ("record", "belongs_to", "quantity")}
    assert client.post(URL, json={**body, "quantity": "5"}).status_code == 409
    answer = client.post(URL, json=body)
    assert answer.status_code == 201
    draft = answer.get_json()["draft"]
    assert draft["to_check"] == [] and charged(draft) == (6 if owed else 0)
    db.expire_all()
    kept = db.query(ExciseLeftOutRemoval).filter_by(org_id=doubtful.org_id).one()
    assert kept.left_out_by and bool(kept.put_back_by) is owed
    log = db.query(AuditLog).filter_by(org_id=doubtful.org_id, entity="excise_left_out_removal").one()
    assert log.meta_data["owed"] is owed


@in_july
@pytest.mark.parametrize("remaining", [0, 1])
@pytest.mark.parametrize("same_batch", [False, True])
def test_shrinking_an_unanswered_line_keeps_confirmed_duty(doubtful, remaining, same_batch):
    _two_more(doubtful, same_batch=same_batch)
    row = next(r for r in doubtful.draft(AUG)["to_check"] if r["quantity"] == "6")
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed=True)
    if remaining:
        doubtful.db.query(SalesFifoAllocation).filter_by(
            org_id=doubtful.org_id, xero_invoice_id=doubtful.sale.xero_invoice_id, quantity=2
        ).update({"quantity": remaining})
        doubtful.db.commit()
    else:
        doubtful.change(doubtful.sale, units=6)
    assert doubtful.says(AUG)[0] == 6
    assert [r["quantity"] for r in doubtful.draft(AUG)["to_check"]] == (["1"] if remaining else [])
    assert charged(doubtful.lodge(AUG)) == 6
    assert doubtful.says(SEP)[0] == 0


@in_july
def test_removing_the_answered_batch_keeps_the_surviving_question(doubtful):
    _two_more(doubtful)
    row = next(r for r in doubtful.draft(AUG)["to_check"] if r["quantity"] == "2")
    _answer(doubtful.db, doubtful.org_id, AUG, row, owed=True)
    doubtful.change(doubtful.sale, units=6)
    assert doubtful.says(AUG)[0] == 0
    assert [r["quantity"] for r in doubtful.draft(AUG)["to_check"]] == ["6"]
