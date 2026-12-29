"""Changing how often excise is lodged never hides a month nobody filed, nor offers a lodged one again
(WB SCOUT-20261226-CHANGING-HOW-OFTEN-EXCISE-IS-LODGED-MARK)."""

import copy
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.db.models.inventory_item import InventoryItem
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


def _seen(start, end, on):
    """What the page sends: the dates of the entry on screen."""
    return {"period_start": start, "period_end": end, "lodged_on": on}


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
        # From July: the months before it were never lodged either, and count for as long as they are asked for.
        profile = _profile("monthly", "2026-07-01")
        where = excise.position(year["db"], year["org"].id, profile, today=today)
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
    assert len(rows) == 13  # twelve periods, one of them in two parts
    assert (rows["2026-07-01"]["label"], rows["2026-07-01"]["status"]) == ("July 2026", "lodged")
    assert (rows["2026-08-01"]["label"], rows["2026-08-01"]["status"]) == ("Aug 2026 to Dec 2026", "not lodged")
    assert rows["2026-01-01"]["label"] == "Jan 2026 to Jun 2026"


def test_the_list_shows_a_long_entry_once_and_keeps_overlapping_records():
    def entry(start, end):
        return SimpleNamespace(period_start=start, period_end=end)

    half, august = entry(JUL, date(2026, 12, 31)), entry(AUG, date(2026, 8, 31))
    rows = excise.recent_periods(date(2027, 2, 10), "monthly", [half], 9)
    assert rows == [
        (date(2027, 2, 1), date(2027, 3, 1), None),
        (date(2027, 1, 1), date(2027, 2, 1), None),
        (JUL, date(2027, 1, 1), half),
        (date(2026, 6, 1), JUL, None),
    ]
    # Lodged twice before this was fixed: both records stay in view, and each opens on its own date.
    both = excise.recent_periods(date(2027, 2, 10), "monthly", [half, august], 9)
    assert [r[2] for r in both] == [None, None, august, half, None]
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
    assert client.post(lodge, json=_seen("2025-07-01", "2025-07-31", "2025-08-10")).status_code == 201
    client.put(SETTINGS, json={"frequency": "six_monthly", "tracking_from": "2025-07-01"})
    db.expire_all()
    assert ComplianceService(db).get_profile(org.id).settings["excise_frequency"] == "six_monthly"

    refused = client.post(lodge, json=_seen("2025-07-01", "2025-07-31", "2026-01-10"))
    assert refused.status_code == 400 and "July 2025 is already recorded as lodged" in refused.get_json()["error"]
    rest = client.post(lodge, json=_seen("2025-08-01", "2025-12-31", "2026-01-10"))
    assert rest.status_code == 201, rest.get_json()
    assert rest.get_json()["draft"]["label"] == "Aug 2025 to Dec 2025"
    assert _sold(rest.get_json()["draft"]) == ["INV-25"]


@pytest.mark.parametrize(
    ("seen", "frequency"),
    [
        (_seen("2025-08-01", "2025-08-31", "2026-01-10"), "six_monthly"),
        # December ends on the same day as the six months, and so would take July to November with it.
        (_seen("2025-12-01", "2025-12-31", "2026-01-10"), "six_monthly"),
        # The other way: the page showed six months, and only one would be recorded.
        (_seen("2025-07-01", "2025-12-31", "2026-01-10"), "monthly"),
        # A page opened before it sent the last day can't say what it showed.
        ({"period_start": "2025-07-01", "lodged_on": "2026-01-10"}, "six_monthly"),
    ],
)
def test_lodging_from_a_page_opened_before_the_change_is_refused(year, seen, frequency):
    year["client"].put(SETTINGS, json={"frequency": frequency})
    refused = year["client"].post("/api/compliant/nz-alcohol/excise/lodge", json=seen)
    assert refused.status_code == 400 and "Reload and check the entry again" in refused.get_json()["error"]
    assert year["db"].query(ExciseLodgement).filter(ExciseLodgement.org_id == year["org"].id).count() == 0


def test_a_missed_month_is_in_the_list_however_many_were_lodged_since(year):
    """July 2025 was never filed, the next eleven months were: a yearly list still reaches July."""
    july = date(2025, 7, 1)
    lodged = [
        SimpleNamespace(period_start=start, period_end=excise.period_for(start, "monthly")[1] - timedelta(days=1))
        for start in [date(2025, m, 1) for m in range(8, 13)] + [date(2026, m, 1) for m in range(1, 7)]
    ]
    rows = excise.recent_periods(date(2026, 7, 20), "twelve_monthly", lodged, 12)
    assert (july, date(2025, 8, 1), None) in rows
    assert rows[0][0] == date(2026, 7, 1) and len(rows) == 1 + 12 + 10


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


def _end_licence(two_ccas, on):  # noqa: F811
    main = two_ccas["lma"].id
    two_ccas["db"].query(CustomsLicence).filter(CustomsLicence.id == main).update({"valid_until": on})
    two_ccas["db"].commit()
    return main


@pytest.mark.parametrize("frequency", ["monthly", "six_monthly"])
def test_a_late_sale_of_an_ended_licence_is_owed_once(two_ccas, frequency):  # noqa: F811
    """CCA-1 lodged July and August and ended. A sale it made in August is recorded afterwards."""
    db, org, main = two_ccas["db"], two_ccas["org"].id, two_ccas["lma"].id
    for day in (JUL, AUG):
        _lodge(two_ccas, day, "monthly", licence_id=main)
        _lodge(two_ccas, day, "monthly", licence_id=two_ccas["oss"].id)
    _end_licence(two_ccas, date(2026, 8, 31))
    profile = _profile(frequency, "2026-07-01")

    def owed(today=JAN_2027):
        found = [d for m in (7, 9, 10, 12) for d in excise.entries(db, org, date(2026, m, 1), frequency, today=today)]
        return {d["period_start"]: d for d in found if d["cca"]["number"] == "CCA-1" and d["status"] != "lodged"}

    before = excise.position(db, org, profile, today=JAN_2027)
    assert owed() == {}
    item = db.query(InventoryItem).filter_by(org_id=org, supplier_batch_number="MAIN").one()
    two_ccas["sell"](item, "4", date(2026, 8, 20), "INV-LATE")

    # One entry, straight after the last one it lodged, and nothing but the late sale in it.
    (entry,) = owed().values()
    assert entry["period_start"] == "2026-09-01" and _sold(entry) == []
    assert [(a["reference"], a["belongs_to"]) for a in entry["adjustments"]] == [("INV-LATE", "2026-08-01")]
    after = excise.position(db, org, profile, today=JAN_2027)
    added = Decimal(after["year"]["estimated_duty"]) - Decimal(before["year"]["estimated_duty"])
    assert added == Decimal(entry["entry"]["total_duty"]) > 0
    assert after["unlodged_periods"] == before["unlodged_periods"] + 1

    # Still raised over a year on, when that period is out of the reminder's and the year's reach.
    much_later = date(2028, 2, 5)
    alert = excise.reminder(db, org, profile, today=much_later)
    assert "(CCA-1)" in alert["title"] and "period=2026-09-01" in alert["href"]
    assert excise.position(db, org, profile, today=much_later)["year"]["estimated_duty"] == entry["entry"]["total_duty"]
    assert "2026-09-01" in {p[0].isoformat() for p in excise.listed_periods(db, org, frequency, main, much_later)}

    _lodge(two_ccas, SEP, frequency, licence_id=main)
    assert owed() == {}
    assert "(CCA-1)" not in ((excise.reminder(db, org, profile, today=JAN_2027) or {}).get("title") or "")


def test_every_period_listed_for_a_licence_opens(two_ccas):  # noqa: F811
    db, client = two_ccas["db"], two_ccas["client"]
    main, bond = two_ccas["lma"].id, two_ccas["oss"].id
    _lodge(two_ccas, AUG, "monthly", licence_id=main)
    _end_licence(two_ccas, date(2026, 8, 31))
    db.query(CustomsLicence).filter(CustomsLicence.id == bond).update({"valid_from": date(2026, 8, 5)})
    db.commit()
    client.put(SETTINGS, json={"frequency": "monthly"})
    listed = {}
    for licence in (main, bond):
        rows = client.get(f"{PERIODS}?cca={licence}").get_json()["periods"]
        listed[licence] = [r["period_start"] for r in rows]
        for row in rows:
            opened = client.get(f"/api/compliant/nz-alcohol/excise?cca={licence}&period={row['period_start']}")
            assert opened.status_code == 200, (row, opened.get_json())
            assert opened.get_json()["draft"]["period_start"] == row["period_start"]
            assert opened.get_json()["draft"]["cca"]["id"] == str(licence)
    assert "2026-08-01" in listed[main] and max(listed[main]) == "2026-08-01"
    assert min(listed[bond]) == "2026-08-01"


def test_the_position_names_the_dates_its_estimate_covers(two_ccas):  # noqa: F811
    """CCA-1 lodged August and CCA-2 didn't, so what is left starts on different days."""
    db, org = two_ccas["db"], two_ccas["org"].id
    for day in (JUL, AUG):
        _lodge(two_ccas, day, "monthly", licence_id=two_ccas["lma"].id)
    today = date(2026, 9, 5)
    this = excise.position(db, org, _profile("six_monthly", "2026-07-01"), today=today)["this_period"]
    drafts = [d for d in excise.entries(db, org, SEP, "six_monthly", today=today) if d["status"] == "draft"]
    assert {d["label"] for d in drafts} == {"Sep 2026 to Dec 2026", "Jul 2026 to Dec 2026"}
    assert Decimal(this["estimate"]) == sum(Decimal(d["entry"]["total"]) for d in drafts) > 0
    assert (this["label"], this["period_start"]) == ("Jul 2026 to Dec 2026", "2026-07-01")


def test_picker_keeps_tracked_gap_after_return_to_monthly(world):  # noqa: F811
    client = world["client"]
    start = excise.previous_period(excise.period_for(date.today(), "twelve_monthly")[0], "twelve_monthly")[0]
    month = excise.period_for(start, "monthly")[1]
    while month < date.today().replace(day=1):
        _lodge(world, month, "monthly", date.today())
        month = excise.period_for(month, "monthly")[1]
    for frequency in ("twelve_monthly", "monthly"):
        assert (
            client.put(SETTINGS, json={"frequency": frequency, "tracking_from": start.isoformat()}).status_code == 200
        )
        rows = client.get(PERIODS).get_json()["periods"]
        assert [r["status"] for r in rows if r["period_start"] == start.isoformat()] == ["not lodged"]


def test_ordinary_entry_keeps_late_duty_after_expiry(two_ccas):  # noqa: F811
    db, org, main = two_ccas["db"], two_ccas["org"].id, two_ccas["lma"].id
    august = _lodge(two_ccas, AUG, "monthly", licence_id=main)
    snapshot = copy.deepcopy(august.snapshot)
    _end_licence(two_ccas, date(2026, 9, 30))
    item = db.query(InventoryItem).filter_by(org_id=org, supplier_batch_number="MAIN").one()
    two_ccas["sell"](item, "4", date(2026, 8, 20), "INV-LATE")
    today = date(2027, 10, 20)
    for frequency in ("six_monthly", "monthly"):
        profile = _profile(frequency, "2026-08-01")
        entry = _draft(two_ccas, SEP, frequency, today, licence_id=main)
        assert [a["reference"] for a in entry["adjustments"]] == ["INV-LATE"]
        assert SEP in [p[0] for p in excise.listed_periods(db, org, frequency, main, today)]
        assert f"period=2026-09-01&cca={main}" in excise.reminder(db, org, profile, today)["href"]
        assert excise.position(db, org, profile, today)["year"]["estimated_duty"] == entry["entry"]["total_duty"]
    _lodge(two_ccas, SEP, "monthly", today, licence_id=main)
    assert excise.position(db, org, profile, today)["year"]["estimated_duty"] == "0.00"
    assert str(main) not in excise.reminder(db, org, profile, today)["href"]
    db.refresh(august)
    assert august.snapshot == snapshot


def test_split_year_counts_may_before_and_after_lodging(world):  # noqa: F811
    db, org = world["db"], world["org"].id
    today = date(2026, 9, 5)
    profile = _profile("twelve_monthly", "2025-07-01")
    db.add(
        ExciseRate(org_id=org, tariff_item="2208.50.00", rate_per_lal=Decimal("60"), effective_from=date(2025, 7, 1))
    )
    world["sell"](world["lot"]("EARLY", 100), "100", date(2025, 8, 5), "INV-AUG")
    world["sell"](world["lot"]("BIG", 6000), "6000", date(2026, 5, 2), "INV-MAY")
    _lodge(world, date(2025, 7, 1), "monthly", today)
    for lodged in (False, True):
        if lodged:
            _lodge(world, date(2025, 8, 1), "twelve_monthly", today)
        where = excise.position(db, org, profile, today)
        assert where["overdue_periods"] == int(not lodged)
        year = where["year"]
        assert year["duty"] == year["lodged_duty" if lodged else "estimated_duty"] == "110880.00"
        assert not year["six_monthly_allowed"] and not year["twelve_monthly_allowed"]
