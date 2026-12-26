"""Changing how often excise is lodged never hides a month nobody filed, nor offers a lodged one again
(WB SCOUT-20261226-CHANGING-HOW-OFTEN-EXCISE-IS-LODGED-MARK)."""

import copy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.features.compliant.models.customs_premises import CustomsLicence
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.modules.nz_alcohol import excise
from app.features.compliant.service import ComplianceService
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_per_cca import two_ccas  # noqa: F401 -- shared fixture

SETTINGS = "/api/compliant/nz-alcohol/excise/settings"
PERIODS = "/api/compliant/nz-alcohol/excise/periods"
JUL, AUG, SEP, DEC = (date(2026, month, 1) for month in (7, 8, 9, 12))
JAN_2027 = date(2027, 1, 5)


def _profile(frequency, since="2026-01-01"):
    return SimpleNamespace(settings={"excise_frequency": frequency, "excise_tracking_from": since}, created_at=None)


def _draft(world, day, frequency, today=JAN_2027, **kw):  # noqa: F811
    return excise.draft(world["db"], world["org"].id, day, frequency, today=today, **kw)


def _lodge(world, day, frequency, today=JAN_2027, **kw):  # noqa: F811
    record = excise.lodge(world["db"], world["org"].id, day, frequency, today, None, None, today=today, **kw)
    world["db"].commit()
    return record


def _sold(draft):
    return sorted(r["reference"] for line in draft["lines"] for r in line["removals"])


@pytest.fixture
def year(world):  # noqa: F811
    """One sale in each month from July to December 2026: INV-7 to INV-12."""
    lot = world["lot"]("VAT1", 200)
    for month in range(7, 13):
        world["sell"](lot, str(month), date(2026, month, 10), f"INV-{month}")
    return world


@pytest.mark.parametrize(
    ("frequency", "today", "label"),
    [
        ("six_monthly", JAN_2027, "Aug 2026 to Dec 2026"),
        ("twelve_monthly", date(2027, 7, 5), "Aug 2026 to Jun 2027"),
    ],
)
def test_months_not_filed_stay_owed_when_lodging_less_often(year, frequency, today, label):
    july = _lodge(year, JUL, "monthly")
    before = copy.deepcopy(july.snapshot)

    owed = _draft(year, DEC, frequency, today)
    assert (owed["status"], owed["label"], owed["period_start"]) == ("draft", label, "2026-08-01")
    # August to December, and not July again.
    assert _sold(owed) == ["INV-10", "INV-11", "INV-12", "INV-8", "INV-9"]
    alert = excise.reminder(year["db"], year["org"].id, _profile(frequency), today=today)
    assert label in alert["title"] and "period=2026-08-01" in alert["href"]

    lodged = _lodge(year, AUG, frequency, today)
    assert (lodged.period_start, lodged.period_end) == (AUG, date.fromisoformat(owed["period_end"]))
    assert excise.reminder(year["db"], year["org"].id, _profile(frequency), today=today) is None
    # The month really lodged is what it was, still found by its own date.
    year["db"].refresh(july)
    assert (july.snapshot, july.period_start, july.period_end) == (before, JUL, date(2026, 7, 31))
    kept = _draft(year, JUL, frequency, today)
    assert (kept["status"], kept["label"], _sold(kept)) == ("lodged", "July 2026", ["INV-7"])


def test_every_day_is_in_one_entry_whatever_was_filed_before_the_change(year):
    """July and October were never filed, August, September and November were: each gap is its own entry."""
    for month in (8, 9, 11):
        _lodge(year, date(2026, month, 1), "monthly")
    found = excise.entries(year["db"], year["org"].id, JUL, "six_monthly", today=JAN_2027)
    assert [(d["label"], d["status"], _sold(d)) for d in found] == [
        ("July 2026", "draft", ["INV-7"]),
        ("August 2026", "lodged", ["INV-8"]),
        ("September 2026", "lodged", ["INV-9"]),
        ("October 2026", "draft", ["INV-10"]),
        ("November 2026", "lodged", ["INV-11"]),
        ("December 2026", "draft", ["INV-12"]),
    ]
    # The oldest first, naming how many more wait. Each is due the month after it ends, so never later than before.
    alert = excise.reminder(year["db"], year["org"].id, _profile("six_monthly"), today=JAN_2027)
    assert "July 2026" in alert["title"] and "2 other entries are also due." in alert["description"]
    assert alert["due_date"] == excise.entry_due(AUG).isoformat()


def test_a_missed_month_shows_before_the_longer_period_ends(year):
    """In October 2026 the six months are still running, but July was finished, and never filed, before August was."""
    october = date(2026, 10, 20)
    _lodge(year, AUG, "monthly", october)
    alert = excise.reminder(year["db"], year["org"].id, _profile("six_monthly", "2026-07-01"), today=october)
    assert "July 2026" in alert["title"]
    # A gap that ended before reminders began isn't raised.
    late_start = _profile("six_monthly", "2026-08-05")
    assert excise.reminder(year["db"], year["org"].id, late_start, today=october) is None

    where = excise.position(year["db"], year["org"].id, _profile("six_monthly", "2026-07-01"), today=october)
    assert (where["unlodged_periods"], where["overdue_periods"]) == (1, 1)
    assert where["this_period"]["label"] == "Sep 2026 to Dec 2026"
    assert where["year"]["estimated_duty"] == _draft(year, JUL, "monthly", october)["entry"]["total_duty"]


def test_a_month_inside_a_longer_lodged_entry_is_not_offered_again(year):
    half = _lodge(year, JUL, "six_monthly")
    for month in range(7, 13):
        shown = _draft(year, date(2026, month, 1), "monthly")
        assert (shown["status"], shown["label"]) == ("lodged", "Jul 2026 to Dec 2026")
        with pytest.raises(ValueError, match="already recorded as lodged"):
            _lodge(year, date(2026, month, 1), "monthly")
    assert shown["total_duty"] == half.snapshot["total_duty"]
    assert excise.reminder(year["db"], year["org"].id, _profile("monthly"), today=JAN_2027) is None

    # Position reads the year in one pass (above) or month by month: neither estimates a lodged month again,
    # even once the entry began over a year ago.
    for today in (JAN_2027, date(2027, 9, 5)):
        where = excise.position(year["db"], year["org"].id, _profile("monthly"), today=today)
        assert where["year"]["estimated_duty"] == "0.00"
    # January to August 2027 are unlodged; the last four months of 2026 aren't.
    assert where["unlodged_periods"] == 8


def test_a_late_sale_of_a_lodged_month_goes_on_the_shorter_first_entry(year):
    _lodge(year, JUL, "monthly")
    year["sell"](year["lot"]("VAT2", 10), "3", date(2026, 7, 20), "INV-LATE")
    owed = _draft(year, DEC, "six_monthly")
    assert [(a["reference"], a["belongs_to"]) for a in owed["adjustments"]] == [("INV-LATE", "2026-07-01")]
    assert "INV-LATE" not in _sold(owed)
    _lodge(year, DEC, "six_monthly")
    after = _draft(year, date(2027, 1, 1), "six_monthly", date(2027, 7, 5))
    assert after["adjustments"] == []


def test_the_list_shows_lodged_entries_and_what_is_left(year):
    _lodge(year, JUL, "monthly")
    assert year["client"].put(SETTINGS, json={"frequency": "six_monthly"}).status_code == 200
    rows = {r["period_start"]: r for r in year["client"].get(PERIODS).get_json()["periods"]}
    assert len(rows) == 12
    assert (rows["2026-07-01"]["label"], rows["2026-07-01"]["status"]) == ("July 2026", "lodged")
    assert (rows["2026-08-01"]["label"], rows["2026-08-01"]["status"]) == ("Aug 2026 to Dec 2026", "not lodged")
    assert rows["2026-01-01"]["label"] == "Jan 2026 to Jun 2026"


def test_the_list_shows_a_long_entry_once_and_keeps_overlapping_records():
    def entry(start, end):
        return SimpleNamespace(period_start=start, period_end=end)

    half, august = entry(JUL, date(2026, 12, 31)), entry(AUG, date(2026, 8, 31))
    rows = excise.recent_periods(date(2027, 2, 10), "monthly", [half], 4)
    assert rows == [
        (date(2027, 2, 1), date(2027, 3, 1), None),
        (date(2027, 1, 1), date(2027, 2, 1), None),
        (JUL, date(2027, 1, 1), half),
        (date(2026, 6, 1), JUL, None),
    ]
    # Lodged twice before this was fixed: both records stay in view, and each opens on its own date.
    both = excise.recent_periods(date(2027, 2, 10), "monthly", [half, august], 4)
    assert [r[2] for r in both] == [None, None, august, half]
    assert excise.entry_period(AUG, "monthly", [half, august])[2] is august
    assert excise.entry_period(SEP, "monthly", [half, august])[2] is half


def test_an_organisation_that_never_changed_sees_the_same_periods():
    months = [date(2026, month, 1) for month in range(1, 13)]
    lodged = [
        SimpleNamespace(period_start=m, period_end=excise.period_for(m, "monthly")[1] - (AUG - date(2026, 7, 31)))
        for m in months[:9]
    ]
    for m in months:
        start, end, entry = excise.entry_period(m.replace(day=17), "monthly", lodged)
        assert (start, end) == excise.period_for(m, "monthly")
        assert (entry is not None) == (m.month <= 9)


def test_each_licence_keeps_its_own_periods(two_ccas):  # noqa: F811
    """CCA-1 lodged August monthly, CCA-2 lodged nothing, then both go six-monthly."""
    main, bond = two_ccas["lma"].id, two_ccas["oss"].id
    _lodge(two_ccas, AUG, "monthly", licence_id=main)
    shown = _draft(two_ccas, SEP, "six_monthly", licence_id=main)
    assert (shown["label"], shown["status"], _sold(shown)) == ("Sep 2026 to Dec 2026", "draft", [])
    other = _draft(two_ccas, SEP, "six_monthly", licence_id=bond)
    assert (other["label"], other["status"], _sold(other)) == ("Jul 2026 to Dec 2026", "draft", ["INV-BOND"])
    assert [(c["number"], c["lodged"]) for c in _draft(two_ccas, AUG, "six_monthly")["ccas"]] == [
        ("CCA-1", True),
        ("CCA-2", False),
    ]
    found = excise.entries(two_ccas["db"], two_ccas["org"].id, JUL, "six_monthly", today=JAN_2027)
    assert [(d["cca"]["number"], d["label"], d["status"]) for d in found] == [
        ("CCA-1", "July 2026", "draft"),
        ("CCA-2", "Jul 2026 to Dec 2026", "draft"),
        ("CCA-1", "August 2026", "lodged"),
        ("CCA-1", "Sep 2026 to Dec 2026", "draft"),
    ]


def test_a_licence_that_ended_in_a_lodged_month_owes_no_more_entries(two_ccas):  # noqa: F811
    db, main = two_ccas["db"], two_ccas["lma"].id
    _lodge(two_ccas, AUG, "monthly", licence_id=main)
    db.query(CustomsLicence).filter(CustomsLicence.id == main).update({"valid_until": date(2026, 8, 31)})
    db.commit()
    found = excise.entries(db, two_ccas["org"].id, JUL, "six_monthly", today=JAN_2027)
    assert [(d["cca"]["number"], d["label"]) for d in found if d["status"] != "lodged"] == [
        ("CCA-1", "July 2026"),
        ("CCA-2", "Jul 2026 to Dec 2026"),
    ]


def test_the_api_lodges_only_what_was_not_filed(year):
    """Through the routes, as a person does it: July monthly, the setting, then the rest of a finished half-year."""
    client, db, org = year["client"], year["db"], year["org"]
    lot = year["lot"]("VAT3", 20)
    db.add(
        ExciseRate(org_id=org.id, tariff_item="2208.50.00", rate_per_lal=Decimal("60"), effective_from=date(2025, 7, 1))
    )
    year["sell"](lot, "2", date(2025, 8, 4), "INV-25")
    client.put(SETTINGS, json={"frequency": "monthly", "tracking_from": "2025-07-01"})
    lodge = "/api/compliant/nz-alcohol/excise/lodge"
    assert client.post(lodge, json={"period_start": "2025-07-01", "lodged_on": "2025-08-10"}).status_code == 201
    client.put(SETTINGS, json={"frequency": "six_monthly", "tracking_from": "2025-07-01"})
    db.expire_all()
    assert ComplianceService(db).get_profile(org.id).settings["excise_frequency"] == "six_monthly"

    refused = client.post(lodge, json={"period_start": "2025-07-01", "lodged_on": "2026-01-10"})
    assert refused.status_code == 400 and "July 2025 is already recorded as lodged" in refused.get_json()["error"]
    rest = client.post(lodge, json={"period_start": "2025-08-01", "lodged_on": "2026-01-10"})
    assert rest.status_code == 201, rest.get_json()
    assert rest.get_json()["draft"]["label"] == "Aug 2025 to Dec 2025"
    assert _sold(rest.get_json()["draft"]) == ["INV-25"]


def test_lodging_from_a_page_opened_before_the_change_is_refused(year):
    """The page showed August alone: recording it must not take September to December, never filed, with it."""
    with pytest.raises(ValueError, match="changed since you opened this page"):
        _lodge(year, AUG, "six_monthly", period_end=date(2026, 8, 31))
    year["client"].put(SETTINGS, json={"frequency": "six_monthly"})
    stale = {"period_start": "2025-08-01", "period_end": "2025-08-31", "lodged_on": "2026-01-10"}
    refused = year["client"].post("/api/compliant/nz-alcohol/excise/lodge", json=stale)
    assert refused.status_code == 400 and "Reload and check the entry again" in refused.get_json()["error"]
    assert year["db"].query(ExciseLodgement).filter(ExciseLodgement.org_id == year["org"].id).count() == 0


def test_the_position_still_reads_when_no_licence_is_left(two_ccas):  # noqa: F811
    """Every licence ended after a lodged entry, inside a longer period."""
    db, org = two_ccas["db"], two_ccas["org"]
    for licence in ("lma", "oss"):
        for day in (JUL, AUG):
            _lodge(two_ccas, day, "monthly", licence_id=two_ccas[licence].id)
    db.query(CustomsLicence).filter(CustomsLicence.org_id == org.id).update({"valid_until": date(2026, 8, 31)})
    db.commit()
    where = excise.position(db, org.id, _profile("six_monthly", "2026-07-01"), today=date(2026, 10, 20))
    assert where["this_period"]["estimate"] is None and where["unlodged_periods"] == 0
