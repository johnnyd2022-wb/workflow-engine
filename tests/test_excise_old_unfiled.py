"""An entry nobody lodged stays in "To lodge" on the Customs page however long ago it was due
(WB EXCISE-OLD-UNFILED-NOT-COUNTED)."""

import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.db.models.organisation import Organisation
from app.features.compliant.modules.nz_alcohol import excise
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_per_cca import two_ccas  # noqa: F401 -- shared fixture

OCT, SINCE = date(2026, 10, 10), "2026-07-01"


def _profile(frequency, since):
    settings = {"excise_frequency": frequency, "excise_tracking_from": since}
    return SimpleNamespace(settings=settings, created_at=None)


def _position(books, frequency, today, since="2025-07-01"):
    return excise.position(books["db"], books["org"].id, _profile(frequency, since), today=today)


def _counts(where):
    return where["unlodged_periods"], where["overdue_periods"]


def _lodge(books, day, frequency, today, **kw):
    excise.lodge(books["db"], books["org"].id, day, frequency, today, None, None, today=today, **kw)
    books["db"].commit()


@pytest.mark.parametrize(
    ("frequency", "still_counted", "a_period_later"),
    [
        # July 2026 to June 2027, due in July 2027: it began over a year before 1 August 2027.
        ("twelve_monthly", [date(2027, 7, 31), date(2027, 8, 1), date(2028, 6, 30)], date(2028, 7, 31)),
        # July to December 2026, due in January 2027. The next one ends in June 2027.
        ("six_monthly", [date(2027, 2, 28), date(2027, 6, 30)], date(2027, 8, 1)),
    ],
)
def test_an_entry_never_lodged_stays_to_lodge_and_overdue(world, frequency, still_counted, a_period_later):  # noqa: F811
    world["sell"](world["lot"]("VAT1", 100), "10", OCT, "INV-1")
    for today in still_counted:
        assert _counts(_position(world, frequency, today, SINCE)) == (1, 1), today
    assert _counts(_position(world, frequency, a_period_later, SINCE)) == (2, 2)

    _lodge(world, OCT, frequency, a_period_later)
    assert _counts(_position(world, frequency, a_period_later, SINCE)) == (1, 1)
    assert _counts(_position(world, frequency, still_counted[-1], SINCE)) == (0, 0)


def test_a_month_from_over_a_year_ago_is_still_to_lodge(world):  # noqa: F811
    """August 2025 to July 2026 are lodged. July 2025, before them, never was."""
    today, day = date(2026, 8, 25), date(2025, 8, 1)
    while day < date(2026, 8, 1):
        _lodge(world, day, "monthly", today)
        day = excise._months_after(day, 1)
    where = _position(world, "monthly", today)
    assert _counts(where) == (1, 1)
    # Nothing before "Remind me from" is asked for.
    assert _counts(_position(world, "monthly", today, since="2025-08-01")) == (0, 0)


def test_the_last_12_months_duty_is_not_changed_by_an_older_entry(world):  # noqa: F811
    lot, today = world["lot"]("VAT1", 100), date(2026, 8, 25)
    world["sell"](lot, "5", date(2026, 7, 10), "INV-2")
    before = _position(world, "monthly", today)["year"]
    world["sell"](lot, "10", date(2025, 7, 10), "INV-1")
    after = _position(world, "monthly", today)
    assert after["year"] == before and _counts(after) == (13, 13)


@pytest.mark.parametrize(
    ("joined", "remind_from", "to_lodge"),
    [
        (date(2026, 9, 4), None, 10),  # only the last year's, as before
        (date(2024, 1, 15), None, 32),  # in biz-e since then: January 2024 to August 2026
        (date(2026, 9, 4), "2024-01-01", 32),  # it asked to be reminded from then
    ],
)
def test_months_from_before_the_business_was_in_biz_e_are_not_to_lodge(world, joined, remind_from, to_lodge):  # noqa: F811
    """Whistlebird's history was brought in, so its profile is dated January 2023, but it joined biz-e in September 2026
    and lodged the months before that elsewhere. The page told it 35 more entries were overdue."""
    began = datetime(2023, 1, 17, tzinfo=UTC)
    world["db"].query(Organisation).filter_by(id=world["org"].id).update(
        {"created_at": datetime(joined.year, joined.month, joined.day, tzinfo=UTC)}
    )
    for month in (9, 10):
        _lodge(world, date(2026, month, 1), "monthly", date(2026, 11, 5))
    settings = {"excise_frequency": "monthly", "excise_tracking_from": remind_from}
    profile = SimpleNamespace(settings=settings, created_at=began)
    where = excise.position(world["db"], world["org"].id, profile, today=date(2026, 11, 5))
    assert _counts(where) == (to_lodge, to_lodge)


def test_a_month_in_the_last_year_counts_though_the_business_joined_after_it(world):  # noqa: F811
    """As on main: 10 bottles left in July, it joined biz-e in September, and nobody has lodged July."""
    began, today = datetime(2023, 1, 17, tzinfo=UTC), date(2026, 11, 5)
    world["sell"](world["lot"]("VAT1", 100), "10", date(2026, 7, 10), "INV-1")
    world["db"].query(Organisation).filter_by(id=world["org"].id).update(
        {"created_at": datetime(2026, 9, 4, tzinfo=UTC)}
    )
    day = date(2025, 10, 1)
    while day < date(2026, 11, 1):
        if day.month != 7:
            _lodge(world, day, "monthly", today)
        day = excise._months_after(day, 1)
    profile = SimpleNamespace(settings={"excise_frequency": "monthly"}, created_at=began)
    where = excise.position(world["db"], world["org"].id, profile, today=today)
    assert _counts(where) == (1, 1)
    assert Decimal(str(where["year"]["estimated_duty"])) > 0


def test_each_licence_counts_its_own_old_entry(two_ccas):  # noqa: F811
    today = date(2027, 8, 25)  # July 2026 to June 2027 began over a year ago
    assert _counts(_position(two_ccas, "twelve_monthly", today, "2026-07-01")) == (2, 2)
    _lodge(two_ccas, date(2026, 7, 1), "twelve_monthly", today, licence_id=two_ccas["lma"].id)
    assert _counts(_position(two_ccas, "twelve_monthly", today, "2026-07-01")) == (1, 1)


def _waiting(books, today, since):
    """What each licence's period list shows as finished and still to lodge, and how many of those are overdue."""
    cfg = excise.settings_for(_profile("monthly", since))
    found = []
    for licence in excise.cca_licences(books["db"], books["org"].id, date.min, date.max):
        rows, _choices, _licence = excise.period_picker(books["db"], books["org"].id, cfg, licence.id, today)
        found += [end for _start, end, entry in rows if entry is None and date.fromisoformat(since) < end <= today]
    return len(found), len([end for end in found if today > excise.entry_due(end)])


@pytest.mark.parametrize(("today", "to_lodge"), [(date(2027, 8, 25), 38), (date(2026, 2, 10), 2)])
def test_months_before_any_licence_are_not_to_lodge(two_ccas, today, to_lodge):  # noqa: F811
    """Both licences began on 1 January 2026. The six months before that from "Remind me from" can't be lodged."""
    where = _position(two_ccas, "monthly", today, "2025-07-01")
    assert where["unlodged_periods"] == to_lodge
    assert _counts(where) == _waiting(two_ccas, today, "2025-07-01")


def test_the_reminder_to_register_outlives_the_last_licence(two_ccas):  # noqa: F811
    """Codex on !1061: both licences ended on 31 July. August can't be lodged by either, so it isn't counted, but
    somebody still has to renew them."""
    for key in ("lma", "oss"):
        two_ccas[key].valid_until = date(2026, 7, 31)
    two_ccas["db"].commit()
    today, profile = date(2026, 9, 25), _profile("monthly", "2026-08-01")
    alert = excise.reminder(two_ccas["db"], two_ccas["org"].id, profile, today=today)
    assert (alert["href"], alert["due_date"], alert["overdue"]) == (
        "/compliant/nz-alcohol/premises",
        "2026-09-21",
        True,
    )
    assert "register your CCA licences" in alert["title"]
    assert _counts(_position(two_ccas, "monthly", today, "2026-08-01")) == (0, 0)


def test_a_business_that_joined_later_is_still_told_its_licences_have_expired(two_ccas):  # noqa: F811
    """No "Remind me from", a profile dated years back, and licences that ended before it joined biz-e."""
    for key in ("lma", "oss"):
        two_ccas[key].valid_until = date(2026, 7, 31)
    joined = {"created_at": datetime(2026, 8, 20, tzinfo=UTC)}
    two_ccas["db"].query(Organisation).filter_by(id=two_ccas["org"].id).update(joined)
    for key in ("lma", "oss"):
        for month in range(1, 8):
            _lodge(two_ccas, date(2026, month, 1), "monthly", date(2026, 9, 25), licence_id=two_ccas[key].id)
    began = datetime(2023, 1, 17, tzinfo=UTC)
    profile = SimpleNamespace(settings={"excise_frequency": "monthly"}, created_at=began)
    alert = excise.reminder(two_ccas["db"], two_ccas["org"].id, profile, today=date(2026, 9, 25))
    assert "register your CCA licences" in alert["title"] and alert["overdue"]


@pytest.mark.parametrize("seed", range(4))
def test_the_count_is_every_licences_list_whatever_was_lodged(two_ccas, seed):  # noqa: F811
    rng = random.Random(seed)
    db = two_ccas["db"]
    begins = [date(2026, rng.randint(1, 9), 1) for _ in range(2)]
    for key, begin in zip(("lma", "oss"), begins, strict=True):
        two_ccas[key].valid_from = begin
    db.commit()
    since, today = date(2025, rng.randint(6, 12), 1), date(2027, rng.randint(3, 12), rng.randint(1, 28))
    for step in range(12):
        day = date(2026, 1, 1) + timedelta(days=rng.randrange((today - date(2026, 1, 1)).days))
        try:
            _lodge(two_ccas, day, "monthly", today, licence_id=two_ccas[rng.choice(("lma", "oss"))].id)
        except ValueError:  # lodged already, not finished, or not in force
            db.rollback()
        if step % 6 == 5:
            where = _position(two_ccas, "monthly", today, since.isoformat())
            assert _counts(where) == _waiting(two_ccas, today, since.isoformat())


@pytest.mark.parametrize("seed", range(8))
def test_the_count_is_the_list_whatever_was_lodged(world, seed):  # noqa: F811
    """ "To lodge" is every finished entry the period list shows as waiting: any order, frequency or age."""
    rng = random.Random(seed)
    db, org_id = world["db"], world["org"].id
    since, today = date(2025, rng.randint(1, 12), 1), date(2027, rng.randint(1, 12), rng.randint(1, 28))
    for _ in range(12):
        day = since + timedelta(days=rng.randrange((today - since).days))
        frequency = rng.choice(["monthly", "six_monthly", "twelve_monthly"])
        try:
            _lodge(world, day, frequency, today)
        except ValueError:  # lodged already, or not finished
            db.rollback()
        for shown in ("monthly", "six_monthly", "twelve_monthly"):
            cfg = excise.settings_for(_profile(shown, since.isoformat()))
            rows, _choices, _licence = excise.period_picker(db, org_id, cfg, None, today)
            waiting = [end for _start, end, entry in rows if entry is None and since < end <= today]
            overdue = [end for end in waiting if today > excise.entry_due(end)]
            assert _counts(_position(world, shown, today, since.isoformat())) == (len(waiting), len(overdue))
