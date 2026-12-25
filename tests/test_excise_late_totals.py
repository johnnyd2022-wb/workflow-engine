"""A late sale is owed on the next entry: its own line, in the totals, once; and a person can leave it out or put it
back (EXCISE-LATE-NOT-IN-TOTAL)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.core.db.models.audit_log import AuditLog
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.modules.nz_alcohol import excise, late_removals
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from tests.product_outputs import output_for
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401
from tests.test_excise import world  # noqa: F401
from tests.test_excise_per_cca import AUG, two_ccas  # noqa: F401

SEPTEMBER, OCTOBER, NOVEMBER = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)
SOLD, TODAY = date(2026, 9, 28), date(2026, 12, 20)
URL = "/api/compliant/nz-alcohol/excise/left-out"
SUMS = {"total_duty": "duty", "total_levy": "levy", "total_gst": "gst_on_levy", "total": "total"}


def _draft(world, start, **licence):
    return excise.draft(world["db"], world["org"].id, start, "monthly", today=TODAY, **licence)


def _lodge(world, start, **licence):
    record = excise.lodge(world["db"], world["org"].id, start, "monthly", start, None, None, today=TODAY, **licence)
    world["db"].commit()
    return record


def _totals(draft):
    return Decimal(draft["total_lal"]), Decimal(draft["total_duty"]), Decimal(draft["entry"]["total_duty"])


def _adds_up(draft):
    """Every total is the sum of the lines a person can see, numbered in order."""
    lines = draft["entry"]["lines"]
    assert [line["line"] for line in lines] == list(range(1, len(lines) + 1))
    for total, part in SUMS.items():
        assert Decimal(draft["entry"][total]) == sum((Decimal(line[part]) for line in lines), Decimal("0")), total


def _leave_out(world, start, adjustment, reason="Amended September with Customs", **more):
    row = late_removals.leave_out(
        world["db"],
        world["org"].id,
        start,
        "monthly",
        record=adjustment["record"],
        belongs_to=date.fromisoformat(adjustment["belongs_to"]),
        quantity=Decimal(adjustment["quantity"]),
        reason=reason,
        user_id=None,
        today=TODAY,
        **more,
    )
    world["db"].commit()
    return row


def _put_back(world, row_id):
    row = late_removals.put_back(world["db"], world["org"].id, row_id, None)
    world["db"].commit()
    return row


@pytest.fixture
def late(world):
    """September is lodged with 12 bottles. INV-LATE, 2 bottles sold on 28 September, comes in after; October sold 10."""
    gin = world["lot"]("GIN", 50)
    world["sell"](gin, "12", date(2026, 9, 10), "INV-SEP")
    _lodge(world, SEPTEMBER)
    world["sell"](gin, "2", SOLD, "INV-LATE")
    world["sell"](gin, "10", date(2026, 10, 5), "INV-OCT")
    return {**world, "gin": gin}


def test_a_late_sale_has_its_own_line_and_is_in_every_total(late):
    october = _draft(late, OCTOBER)
    own, added = october["entry"]["lines"]
    # 10 x 0.7 L x 44% = 3.08 LAL and 2 x 0.7 L x 44% = 0.616 LAL, at $64.10.
    assert (own["statistical_lal"], own["duty"], own.get("late")) == ("3.080", "197.43", None)
    assert (added["statistical_lal"], added["duty"], added["units"]) == ("0.616", "39.49", "2")
    assert added["late"] == {
        "reference": "INV-LATE",
        "date": "2026-09-28",
        "belongs_to": "2026-09-01",
        "belongs_to_label": "September 2026",
        "kind": "sale",
    }
    assert _totals(october) == (Decimal("3.696"), Decimal("236.92"), Decimal("236.92"))
    assert Decimal(october["entry"]["total_levy"]) > Decimal(own["levy"])
    _adds_up(october)


def test_a_late_sale_is_charged_the_way_customs_charges_its_item(world):
    """A business's own wine rate is per litre of drink, for a late sale as for any other. Typed in lower case."""
    db, org = world["db"], world["org"]
    name = "House white - final product"
    db.add(
        AlcoholProductProfile(
            org_id=org.id,
            inventory_name=name,
            output_id=output_for(db, org.id, name),
            product_type="spirits",
            excise_category="wine",
            pack_volume_ml=Decimal("750"),
        )
    )
    db.add(
        ExciseRate(
            org_id=org.id, tariff_item="99.20.20l", rate_per_lal=Decimal("3.8999"), effective_from=date(2026, 7, 1)
        )
    )
    db.commit()
    wine = world["lot"]("W1", 20, abv="12.5", name=name)
    _lodge(world, SEPTEMBER)
    world["sell"](wine, "12", SOLD, "INV-WINE")
    october = _draft(world, OCTOBER)
    (line,) = october["entry"]["lines"]
    # 12 x 0.75 L = 9 L x $3.8999. Per litre of alcohol it would be $4.39.
    assert (line["basis"], line["duty"], line["late"]["reference"]) == ("per_litre", "35.10", "INV-WINE")
    assert october["adjustments"][0]["duty"] == "35.10" == october["entry"]["total_duty"]


def test_it_is_locked_in_the_entry_that_carries_it_and_owed_on_no_other(late):
    september = copy.deepcopy(_draft(late, SEPTEMBER))
    drafted = _draft(late, OCTOBER)
    record = _lodge(late, OCTOBER)
    assert record.nil_return is False
    for key in ("entry", "total_lal", "total_duty", "adjustments"):
        assert record.snapshot[key] == drafted[key], key
    november = _draft(late, NOVEMBER)
    assert november["adjustments"] == [] and _totals(november) == (0, 0, 0)
    assert _draft(late, SEPTEMBER)["entry"] == september["entry"]


def test_an_entry_with_only_a_late_sale_is_not_a_nil_return(world):
    gin = world["lot"]("GIN", 50)
    _lodge(world, SEPTEMBER)
    world["sell"](gin, "2", SOLD, "INV-LATE")
    october = _draft(world, OCTOBER)
    assert _totals(october) == (Decimal("0.616"), Decimal("39.49"), Decimal("39.49"))
    assert _lodge(world, OCTOBER).nil_return is False


def test_the_years_duty_counts_it_once_though_two_unlodged_entries_show_it(late):
    assert [len(_draft(late, start)["adjustments"]) for start in (OCTOBER, NOVEMBER)] == [1, 1]
    position = excise.position(late["db"], late["org"].id, None, today=TODAY)
    assert position["year"]["estimated_duty"] == "236.92"  # October's 197.43 and the late 39.49
    _lodge(late, NOVEMBER)  # November first: it carries the sale, and October no longer does
    assert _totals(_draft(late, OCTOBER))[2] == Decimal("197.43")
    position = excise.position(late["db"], late["org"].id, None, today=TODAY)
    # September's own 236.91 and November's 39.49.
    assert (position["year"]["lodged_duty"], position["year"]["estimated_duty"]) == ("276.40", "197.43")


@pytest.mark.parametrize("sold,duty", [(date(2026, 6, 28), "61.60"), (date(2026, 7, 28), "39.49")])
def test_duty_is_at_the_rate_on_the_day_it_sold(world, sold, duty):
    """The rate went from $100.00 to $64.10 on 1 July: the entry's own lines use its own start, a late one its sale's."""
    db, org = world["db"], world["org"]
    db.add(
        ExciseRate(
            org_id=org.id, tariff_item="2208.50.00", rate_per_lal=Decimal("100"), effective_from=date(2025, 7, 1)
        )
    )
    db.commit()
    gin = world["lot"]("GIN", 50)
    _lodge(world, sold.replace(day=1))
    world["sell"](gin, "2", sold, "INV-LATE")
    world["sell"](gin, "2", date(2026, 8, 5), "INV-AUG")
    august = _draft(world, date(2026, 8, 1))
    own, added = august["entry"]["lines"]
    assert (own["duty"], added["duty"], august["adjustments"][0]["rate_date"]) == ("39.49", duty, sold.isoformat())
    _adds_up(august)


def test_a_late_sale_with_no_rate_on_its_day_stops_the_entry(world):
    gin = world["lot"]("GIN", 50)
    june = date(2026, 6, 1)
    _lodge(world, june)
    world["sell"](gin, "2", date(2026, 6, 28), "INV-LATE")
    july = _draft(world, date(2026, 7, 1))
    assert [p["reason"] for p in july["problems"]] == ["No duty rate for this tariff item on the day it left"]
    assert july["entry"]["complete"] is False and _totals(july) == (0, 0, 0)
    with pytest.raises(ValueError, match="Resolve excise capture problems"):
        _lodge(world, date(2026, 7, 1))


# --- leaving one out, and putting it back ------------------------------------------------------------


def test_leaving_it_out_takes_its_duty_off_and_putting_it_back_adds_it(late):
    (adjustment,) = _draft(late, OCTOBER)["adjustments"]
    row = _leave_out(late, OCTOBER, adjustment)
    october = _draft(late, OCTOBER)
    assert october["adjustments"] == [] and _totals(october)[2] == Decimal("197.43")
    (left,) = october["left_out"]
    assert (left["reference"], left["reason"], left["duty"]) == ("INV-LATE", "Amended September with Customs", "39.49")
    _adds_up(october)
    _put_back(late, row.id)
    october = _draft(late, OCTOBER)
    assert october["left_out"] == [] and _totals(october)[2] == Decimal("236.92")
    assert late["db"].query(ExciseLeftOutRemoval).filter_by(org_id=late["org"].id).count() == 1  # still on record


def test_left_out_of_a_lodged_entry_it_stays_out_until_put_back_and_the_entry_never_changes(late):
    (adjustment,) = _draft(late, OCTOBER)["adjustments"]
    row = _leave_out(late, OCTOBER, adjustment)
    record = _lodge(late, OCTOBER)
    locked = copy.deepcopy(record.snapshot)
    assert [r["reference"] for r in locked["left_out"]] == ["INV-LATE"]
    november = _draft(late, NOVEMBER)
    assert (november["adjustments"], november["left_out"]) == ([], [])
    # Its duty was paid another way, so a stocktake still counts it as declared.
    assert _declared_lal(late) == Decimal("7.392")  # 24 bottles
    _put_back(late, row.id)
    assert [a["reference"] for a in _draft(late, NOVEMBER)["adjustments"]] == ["INV-LATE"]
    assert _declared_lal(late) == Decimal("6.776")
    _lodge(late, NOVEMBER)
    assert _declared_lal(late) == Decimal("7.392")
    october = _draft(late, OCTOBER)
    assert october["entry"] == locked["entry"] and october["left_out"][0]["put_back_at"]
    late["db"].expire_all()
    assert late["db"].get(ExciseLodgement, record.id).snapshot == locked


def _declared_lal(world):
    rows = excise.lodged_between(world["db"], world["org"].id, None, date.max)
    return sum(Decimal(row["measure"]) for row in rows)


def test_what_the_person_saw_must_still_be_true(late):
    (adjustment,) = _draft(late, OCTOBER)["adjustments"]
    with pytest.raises(late_removals.NotOnEntryError, match="has changed"):
        _leave_out(late, OCTOBER, {**adjustment, "quantity": "3"})
    late["db"].rollback()
    with pytest.raises(late_removals.NotOnEntryError, match="has changed"):
        _leave_out(late, OCTOBER, {**adjustment, "record": "sale:other"})
    late["db"].rollback()
    _lodge(late, OCTOBER)
    with pytest.raises(late_removals.NotOnEntryError, match="already recorded as lodged"):
        _leave_out(late, OCTOBER, adjustment)


def test_leaving_out_through_the_page_keeps_who_when_and_why(late):
    """August is lodged and September is over by the real clock, which the API uses."""
    db, org, client = late["db"], late["org"], late["client"]
    db.query(ExciseLodgement).filter_by(org_id=org.id).delete()
    db.commit()
    _lodge(late, AUG)
    late["sell"](late["gin"], "2", date(2026, 8, 20), "INV-AUG-LATE")
    (adjustment,) = _draft(late, SEPTEMBER)["adjustments"]
    body = {"period_start": "2026-09-01", "reason": "Amended August"}
    body |= {key: adjustment[key] for key in ("record", "belongs_to", "quantity")}
    assert client.post(URL, json={**body, "reason": "  "}).status_code == 400
    assert client.post(URL, json={**body, "quantity": "5"}).status_code == 409
    answer = client.post(URL, json=body)
    assert answer.status_code == 201
    (left,) = answer.get_json()["draft"]["left_out"]
    assert left["reason"] == "Amended August" and left["left_out_by"] and left["left_out_at"]

    assert client.delete(f"{URL}/{uuid4()}").status_code == 404
    assert client.delete(f"{URL}/not-an-id").status_code == 404
    for _ in range(2):  # a second click changes nothing
        assert client.delete(f"{URL}/{left['id']}").status_code == 200
    db.expire_all()
    row = db.query(ExciseLeftOutRemoval).filter_by(org_id=org.id).one()
    assert row.left_out_by and row.put_back_by and row.put_back_at
    log = db.query(AuditLog).filter_by(org_id=org.id, entity="excise_left_out_removal")
    assert {"create", "delete"} <= {entry.action for entry in log}


def test_another_business_cannot_see_or_put_back_a_left_out_sale(late, flask_app):
    db = late["db"]
    (adjustment,) = _draft(late, OCTOBER)["adjustments"]
    row_id = _leave_out(late, OCTOBER, adjustment).id
    other, client = _admin_client(db, flask_app)
    assert client.delete(f"{URL}/{row_id}").status_code == 404
    db.expire_all()
    assert db.get(ExciseLeftOutRemoval, row_id).put_back_at is None
    assert late_removals.left_out_facts(db, other.id, None) == []


def test_each_licence_owes_and_leaves_out_only_its_own(two_ccas):
    licences = {key: {"licence_id": two_ccas[key].id} for key in ("lma", "oss")}
    for licence in licences.values():
        _lodge(two_ccas, AUG, **licence)
    lot = next(
        i for i in two_ccas["repo"].list_inventory_items(two_ccas["org"].id) if i.supplier_batch_number == "BOND"
    )
    two_ccas["sell"](lot, "2", date(2026, 8, 30), "INV-LATE")
    duty = {key: _totals(_draft(two_ccas, SEPTEMBER, **licence))[2] for key, licence in licences.items()}
    assert duty == {"lma": 0, "oss": Decimal("39.49")}
    (adjustment,) = _draft(two_ccas, SEPTEMBER, **licences["oss"])["adjustments"]
    _leave_out(two_ccas, SEPTEMBER, adjustment, **licences["oss"])
    drafts = {key: _draft(two_ccas, SEPTEMBER, **licence) for key, licence in licences.items()}
    assert {key: len(d["left_out"]) for key, d in drafts.items()} == {"lma": 0, "oss": 1}
    assert _totals(drafts["oss"])[2] == 0
    db = two_ccas["db"]
    db.query(ExciseLeftOutRemoval).filter_by(org_id=two_ccas["org"].id).delete()
    db.commit()


# --- entries lodged before, and entries lodged again ---------------------------------------------------


def test_a_late_sale_an_older_entry_only_listed_is_still_owed_once(late):
    """Entries used to list late sales and leave their duty out of the total, so it was never declared."""
    db = late["db"]
    record = _lodge(late, OCTOBER)
    snapshot = copy.deepcopy(record.snapshot)
    for adjustment in snapshot["adjustments"]:
        for key in ("entry", "duty", "rate_date", "unit"):
            adjustment.pop(key)
    snapshot["entry"]["lines"] = snapshot["entry"]["lines"][:1]
    record.snapshot = snapshot
    flag_modified(record, "snapshot")
    db.commit()
    assert _declared_lal(late) == Decimal("6.776")
    (owed,) = _draft(late, NOVEMBER)["adjustments"]
    assert (owed["reference"], owed["duty"], owed["listed_on"]) == ("INV-LATE", "39.49", "October 2026")
    _lodge(late, NOVEMBER)
    assert _draft(late, date(2026, 12, 1))["adjustments"] == []
    assert _declared_lal(late) == Decimal("7.392")


@pytest.mark.parametrize("carried", [False, True], ids=["before-it-is-carried", "after-it-is-carried"])
def test_a_period_lodged_again_does_not_count_its_late_sale_twice(late, carried):
    """biz-e has no way to reopen an entry. If one is taken away and lodged again, each bottle is still declared once."""
    db, org = late["db"], late["org"]
    if carried:
        _lodge(late, OCTOBER)
    db.query(ExciseLodgement).filter_by(org_id=org.id, period_start=SEPTEMBER).delete()
    db.commit()
    september = _draft(late, SEPTEMBER)
    assert [r["reference"] for r in september["declared_elsewhere"]] == (["INV-LATE"] if carried else [])
    position = excise.position(db, org.id, None, today=TODAY)
    assert Decimal(position["year"]["duty"]) in (Decimal("473.83"), Decimal("473.82"))  # 24 bottles, by line
    _lodge(late, SEPTEMBER)
    if not carried:
        _lodge(late, OCTOBER)
    assert _draft(late, NOVEMBER)["adjustments"] == []
    assert _declared_lal(late) == Decimal("7.392")
    assert db.query(SalesFifoAllocation).filter_by(org_id=org.id).count() == 3


def test_two_people_cannot_change_an_organisations_entries_at_once(late):
    """Lodging and leaving out wait for each other, so a sale is never both carried and left out."""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    (adjustment,) = _draft(late, OCTOBER)["adjustments"]
    org_id = late["org"].id
    late_removals.lock(late["db"], org_id)  # somebody is part way through leaving it out
    with Session(late["db"].get_bind()) as other:
        other.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            excise.lodge(other, org_id, OCTOBER, "monthly", OCTOBER, None, None, today=TODAY)
    _leave_out(late, OCTOBER, adjustment)
    assert _lodge(late, OCTOBER).snapshot["adjustments"] == []
