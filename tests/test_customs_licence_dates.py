"""Correct a Customs licence's or area's dates: what it does to the excise entries is shown first, a lodged entry never
changes, and every correction is kept (WB CCA-LICENCE-FIX-DATES)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import random
import threading
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.core.db import engine
from app.features.compliant.models.customs_premises import CustomsCoverage
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise, licence_dates, premises
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from tests.costing_helpers import user_client
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_customs_premises import licence_data
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_duty_paid import charged
from tests.test_excise_no_licence import named, tracked
from tests.test_excise_per_cca import _dispatch_for_home_consumption, two_ccas  # noqa: F401 -- shared fixture
from tests.test_excise_site_switch import AUG, JUL, OCT, SEP, TODAY, resize, switch  # noqa: F401 -- shared fixture

WHY = "Typed the day we registered it"
API = "/api/compliant/nz-alcohol"


@pytest.fixture
def books(switch):
    """Several sites on, and entries kept in biz-e from July."""
    tracked(switch, "2026-07-01")
    switch.several()
    return switch


def area(books, licence):
    return books.db.query(CustomsCoverage).filter_by(org_id=books.org_id, licence_id=licence.id).one()


def ask(row, start, until=None, **more):
    seen = {"valid_from": row.valid_from.isoformat(), "valid_until": row.valid_until and row.valid_until.isoformat()}
    return {"valid_from": start, "valid_until": until, "reason": WHY, "seen": seen, **more}


def look(books, row, start, until=None):
    kind = "coverage" if isinstance(row, CustomsCoverage) else "licence"
    effect = licence_dates.preview(books.db, books.org_id, kind, row.id, ask(row, start, until), today=TODAY)
    books.db.rollback()
    return effect


def correct(books, row, start, until=None):
    effect = look(books, row, start, until)
    kind = "coverage" if isinstance(row, CustomsCoverage) else "licence"
    data = ask(row, start, until, effect=effect["effect_id"])
    licence_dates.save(books.db, books.org_id, kind, row.id, data, None, today=TODAY)
    books.db.commit()
    return effect


def test_an_earlier_start_puts_a_sale_on_the_entry_for_its_own_month(books):
    """The licence was typed as from 15 July. 10 bottles left on 10 July: $197.43 no entry had."""
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    books.sell(10, JUL, number="INV-1")
    assert [r[0] for r in named(books.draft(JUL, licence))] == ["INV-1"]
    effect = look(books, licence, "2026-01-01")
    assert [(c["kind"], c["old_from"], c["new_from"]) for c in effect["changes"]] == [
        ("licence", "2026-07-15", "2026-01-01"),
        ("area", "2026-07-15", "2026-01-01"),
    ]
    assert (effect["covered"]["count"], effect["covered"]["duty"], effect["uncovered"]["count"]) == (1, "197.43", 0)
    assert effect["covered"]["rows"][0] | {"site": None} == {
        "reference": "INV-1",
        "kind": "sale",
        "date": "2026-07-10",
        "product": effect["covered"]["rows"][0]["product"],
        "quantity": "10",
        "unit": books.lot.unit,
        "site": None,
        "duty": "197.43",
        "late": False,
    }
    (july,) = effect["entries"]
    assert (july["label"], july["before"], july["after"], july["added"]) == ("July 2026", "0.00", "199.19", False)
    # Looking saves nothing.
    assert licence.valid_from == date(2026, 7, 15) and licence_dates.history(books.db, books.org_id) == []
    assert correct(books, licence, "2026-01-01") == effect
    july = books.draft(JUL, licence)
    assert (charged(july), named(july)) == (10, [])


def test_a_sale_in_a_lodged_month_is_late_on_the_next_entry_once(books):
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    books.sell(3, JUL)
    before = books.lodge(JUL, licence).snapshot
    effect = correct(books, licence, "2026-01-01")
    assert effect["covered"]["rows"][0]["late"] is True
    # Every open entry shows it until one is lodged; the change counts it once.
    assert [(e["label"], e["before"], e["after"]) for e in effect["entries"]] == [("August 2026", "0.00", "59.76")]
    entry = books.db.query(ExciseLodgement).filter_by(org_id=books.org_id).one()
    assert entry.snapshot == before
    assert charged(books.draft(AUG, licence)) == 3
    books.lodge(AUG, licence)
    assert charged(books.draft(SEP, licence)) == 0


def test_a_month_the_licence_did_not_have_becomes_one_to_lodge(books):
    licence = books.licence("CCA-1", books.main, since="2026-08-01")
    books.sell(2, JUL)
    (july,) = correct(books, licence, "2026-07-01")["entries"]
    assert (july["label"], july["added"], july["before"], july["after"]) == ("July 2026", True, None, "39.85")
    assert charged(books.draft(JUL, licence)) == 2


def test_cover_taken_from_a_lodged_sale_is_refused(books):
    licence = books.licence("CCA-1", books.main)
    books.sell(3, JUL, number="INV-7")
    books.lodge(JUL, licence)
    for row in (licence, area(books, licence)):
        with pytest.raises(licence_dates.LodgedCoverError, match=r"INV-7 on 10 Jul 2026 is on a lodged entry \(July"):
            look(books, row, "2026-07-15")
        books.db.rollback()
    # Up to that day is fine.
    assert look(books, licence, "2026-07-10")["uncovered"]["count"] == 0


@pytest.mark.parametrize("units", [4, 2])
def test_an_edited_sale_keeps_the_cover_it_was_lodged_under(books, units):
    """Codex on !1082: the edit took the stock again in a new record, so the 3 bottles July declared lost their licence."""
    licence = books.licence("CCA-1", books.main)
    sale = books.sell(3, JUL, number="INV-7")
    books.lodge(JUL, licence)
    resize(books, sale, units)
    with pytest.raises(licence_dates.LodgedCoverError, match=r"INV-7 on 10 Jul 2026 is on a lodged entry \(July"):
        look(books, licence, "2026-07-15")
    books.db.rollback()


def test_an_edited_sale_no_entry_has_can_lose_its_cover(books):
    """July was lodged without it, and a mistaken correction then brought it under the licence."""
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    sale = books.sell(3, JUL)
    books.lodge(JUL, licence)
    correct(books, licence, "2026-01-01")
    resize(books, sale, 4)
    assert correct(books, licence, "2026-07-15")["uncovered"]["count"] == 1


def test_a_late_sale_carried_by_another_months_entry_cannot_lose_its_cover(books):
    licence = books.licence("CCA-1", books.main)
    books.lodge(JUL, licence)
    books.sell(3, JUL)
    books.lodge(AUG, licence)  # carries July's
    with pytest.raises(licence_dates.LodgedCoverError):
        look(books, licence, "2026-07-15")
    books.db.rollback()


def test_cover_taken_from_a_tasting_is_refused(books):
    """Its record names the licence for good, so it never showed as losing one. Lodged or not."""
    licence = books.licence("CCA-1", books.main)
    books.taste(2, date(2026, 7, 20))
    for lodged in (False, True):
        if lodged:
            books.lodge(JUL, licence)
        with pytest.raises(licence_dates.LodgedCoverError, match="The tasting of .* on 20 Jul 2026"):
            look(books, licence, "2026-01-01", "2026-07-19")
        books.db.rollback()
    assert look(books, licence, "2026-01-01", "2026-07-20")["uncovered"]["count"] == 0


def test_cover_taken_from_a_dispatch_on_a_lodged_entry_is_refused(two_ccas):
    """Codex on !1082: MV-HOME left the bond store on 20 August, on its licence's lodged August entry."""
    db, org, oss = two_ccas["db"], two_ccas["org"], two_ccas["oss"]
    _dispatch_for_home_consumption(two_ccas)
    excise.lodge(db, org.id, AUG, "monthly", TODAY, None, None, today=TODAY, licence_id=oss.id)
    db.commit()
    org_id = org.id
    start = oss.valid_from.isoformat()
    with pytest.raises(licence_dates.LodgedCoverError, match="Dispatch MV-HOME on 20 Aug 2026"):
        licence_dates.preview(db, org_id, "licence", oss.id, ask(oss, start, "2026-08-19"), today=TODAY)
    db.rollback()
    licence_dates.preview(db, org_id, "licence", oss.id, ask(oss, start, "2026-08-20"), today=TODAY)
    db.rollback()


def test_a_mistaken_correction_can_be_undone_until_the_sale_is_lodged(books):
    """Codex on !1082: July was lodged without the sale, so putting the licence back takes nothing off that entry."""
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    books.sell(3, JUL)
    books.lodge(JUL, licence)
    correct(books, licence, "2026-01-01")
    undone = correct(books, licence, "2026-07-15")
    assert undone["uncovered"]["count"] == 1 and charged(books.draft(AUG, licence)) == 0
    correct(books, licence, "2026-01-01")
    books.lodge(AUG, licence)  # carries it
    with pytest.raises(licence_dates.LodgedCoverError):
        look(books, licence, "2026-07-15")
    books.db.rollback()


def test_an_entry_a_licence_was_left_with_shows_back_at_one_site(books):
    """Codex on !1082: CCA-1 lodged July and CCA-2 still owes 5 bottles. Moving CCA-2's start to August drops them."""
    bond = books.second_site()
    first, second = books.licence("CCA-1", books.main), books.licence("CCA-2", bond, kind="oss")
    books.sell(5, JUL, lot=books.second_lot(bond), number="INV-5")
    another = books.second_lot(bond, "BOND-2")
    books.lodge(JUL, first)
    books.several(False)
    effect = look(books, second, "2026-08-01")
    (july,) = effect["entries"]
    assert (july["label"], july["removed"], july["after"]) == ("July 2026 for CCA-2", True, None)
    assert Decimal(july["before"]) > 0
    assert (effect["uncovered"]["count"], effect["uncovered"]["rows"][0]["reference"]) == (1, "INV-5")
    # What is on it can't change between looking and saving.
    books.sell(2, JUL, lot=another, number="INV-6")
    data = ask(second, "2026-08-01", effect=effect["effect_id"])
    with pytest.raises(licence_dates.DatesChangedError):
        licence_dates.save(books.db, books.org_id, "licence", second.id, data, None, today=TODAY)
    books.db.rollback()


def test_cover_taken_from_a_sale_not_lodged_is_shown_and_then_warned_about(books):
    licence = books.licence("CCA-1", books.main)
    books.sell(3, JUL, number="INV-8")
    effect = correct(books, licence, "2026-07-15")
    assert (effect["uncovered"]["count"], effect["uncovered"]["duty"], effect["covered"]["count"]) == (1, "59.23", 0)
    assert [(r[0], r[2]) for r in named(books.draft(JUL, licence))] == [("INV-8", "3")]


def test_an_area_moves_with_its_licence_only_where_they_met(books):
    """The bond store joined the licence later: that date is its own."""
    licence = premises.add_licence(books.db, books.org_id, licence_data(number="CCA-1", valid_from="2026-07-15"))
    for site, since in ((books.main, "2026-07-15"), (books.second_site(), "2026-08-01")):
        premises.add_coverage(
            books.db,
            books.org_id,
            {
                "licence_id": str(licence.id),
                "site_id": str(site.id),
                "location_id": None,
                "valid_from": since,
                "valid_until": None,
                "evidence_reference": "Plan",
            },
        )
    books.db.commit()
    correct(books, licence, "2026-03-01")
    starts = {c.valid_from for c in books.db.query(CustomsCoverage).filter_by(org_id=books.org_id)}
    assert starts == {date(2026, 3, 1), date(2026, 8, 1)}
    with pytest.raises(ValueError, match="Bond store · Main area is covered from 1 Aug 2026"):
        look(books, licence, "2026-09-01")
    books.db.rollback()


def test_an_area_stays_inside_its_licence_and_off_another(books):
    first = books.licence("CCA-1", books.main, since="2026-01-01", until="2026-08-31")
    second = books.licence("CCA-2", books.main, since="2026-09-01")
    with pytest.raises(ValueError, match="Correct the licence’s dates first"):
        look(books, area(books, first), "2025-12-01", "2026-08-31")
    books.db.rollback()
    with pytest.raises(ValueError, match="CCA-1 already covers that area from 1 Jan 2026 to 31 Aug 2026"):
        look(books, second, "2026-08-15")
    books.db.rollback()
    with pytest.raises(ValueError, match="the dates it has now"):
        look(books, second, "2026-09-01")


def test_the_correction_is_kept_with_who_when_why_and_both_dates(books):
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    correct(books, licence, "2026-01-01", "2027-12-31")
    rows = licence_dates.history(books.db, books.org_id)
    assert {(r["coverage_id"] is None, r["old_from"], r["new_from"], r["new_until"], r["reason"]) for r in rows} == {
        (True, "2026-07-15", "2026-01-01", "2027-12-31", WHY),
        (False, "2026-07-15", "2026-01-01", "2027-12-31", WHY),
    }
    assert all(r["changed_at"] for r in rows)


def test_two_people_at_once(books):
    """The second had the old dates open. Nor can a change be saved whose effect was never shown."""
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    stale = ask(licence, "2026-02-01")
    unseen = ask(licence, "2026-02-01", effect="0" * 32)
    with pytest.raises(licence_dates.DatesChangedError) as shown:
        licence_dates.save(books.db, books.org_id, "licence", licence.id, unseen, None, today=TODAY)
    assert shown.value.effect["changes"]
    books.db.rollback()
    correct(books, licence, "2026-01-01")
    with pytest.raises(licence_dates.DatesChangedError, match="now run from 1 Jan 2026 with no end date"):
        licence_dates.preview(books.db, books.org_id, "licence", licence.id, stale, today=TODAY)
    books.db.rollback()


def test_a_sale_added_after_looking_is_shown_before_saving(books):
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    effect = look(books, licence, "2026-01-01")
    books.sell(3, JUL)
    data = ask(licence, "2026-01-01", effect=effect["effect_id"])
    with pytest.raises(licence_dates.DatesChangedError) as shown:
        licence_dates.save(books.db, books.org_id, "licence", licence.id, data, None, today=TODAY)
    assert shown.value.effect["covered"]["count"] == 1
    books.db.rollback()


def test_an_entry_lodged_meanwhile_waits_and_has_the_new_dates(books):
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    books.sell(3, JUL)
    effect = look(books, licence, "2026-01-01")
    licence_id, org_id, lodged = licence.id, books.org_id, []
    data = ask(licence, "2026-01-01", effect=effect["effect_id"])
    licence_dates.save(books.db, org_id, "licence", licence_id, data, None, today=TODAY)

    def lodge():
        with Session(engine) as other:
            entry = excise.lodge(other, org_id, JUL, "monthly", TODAY, None, None, today=TODAY, licence_id=licence_id)
            lodged.append(entry.snapshot)
            other.commit()

    meanwhile = threading.Thread(target=lodge)
    meanwhile.start()
    meanwhile.join(1.5)
    waited = not lodged
    books.db.commit()
    meanwhile.join(60)
    assert waited, "July was lodged while its licence's dates were being changed"
    books.db.expire_all()
    assert charged(lodged[0]) == 3 and books.draft(AUG, licence)["adjustments"] == []


def test_dates_changed_while_an_entry_is_lodged_wait_for_it(books):
    """The entry goes first, without the sale: then the change sees July lodged and the sale is late in August."""
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    books.sell(3, JUL)
    licence_id, org_id, shown = licence.id, books.org_id, []
    data = ask(licence, "2026-01-01")
    excise.lodge(books.db, org_id, JUL, "monthly", TODAY, None, None, today=TODAY, licence_id=licence_id)

    def change():
        with Session(engine) as other:
            effect = licence_dates.preview(other, org_id, "licence", licence_id, data, today=TODAY)
            other.rollback()
            licence_dates.save(
                other, org_id, "licence", licence_id, {**data, "effect": effect["effect_id"]}, None, today=TODAY
            )
            other.commit()
            shown.append(effect)

    meanwhile = threading.Thread(target=change)
    meanwhile.start()
    meanwhile.join(1.5)
    waited = not shown
    books.db.commit()
    meanwhile.join(60)
    assert waited and shown[0]["covered"]["rows"][0]["late"] is True
    books.db.expire_all()
    assert charged(books.draft(AUG, licence)) == 3


@pytest.mark.parametrize("seed", range(12))
def test_every_sale_is_declared_once_or_warned_about_whatever_dates_are_corrected(books, seed):
    """Sales, lodgings and corrections in a random order. What a preview says is what the entries then come to."""
    rng = random.Random(seed)
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    sold, lodged, tried = {}, [], 0
    for step in range(14):
        kind = rng.choice(["sell", "sell", "correct", "correct", "lodge"])
        if kind == "sell":
            day, units = JUL + timedelta(days=rng.randrange(100)), rng.randint(1, 6)
            books.world["sell"](books.lot, str(units), day, f"INV-{step}")
            sold[f"INV-{step}"] = units
        elif kind == "lodge" and len(lodged) < 3:
            month = (JUL, AUG, SEP)[len(lodged)]
            lodged.append(month)
            if (month, "CCA-1") in [(a, number) for a, _b, number in books.waiting()]:
                books.lodge(month, licence)
        elif kind == "correct":
            row = rng.choice([licence, licence, area(books, licence)])
            start = rng.choice([JUL, AUG, SEP]) + timedelta(days=rng.randrange(28))
            until = rng.choice([None, None, date(2026, 10, 20)])
            tried += 1
            try:
                effect = correct(books, row, start.isoformat(), until and until.isoformat())
            except ValueError:  # refused: lodged, outside the licence, or no change
                books.db.rollback()
                continue
            still = [a for a, _b, number in books.waiting() if number == "CCA-1"]
            for entry in effect["entries"]:
                if still and entry["period_start"] == min(still).isoformat():
                    assert Decimal(books.draft(min(still), licence)["entry"]["total"]) == Decimal(entry["after"])
    # Every entry left, then what is on them all.
    for _ in range(12):
        waiting = [a for a, _b, number in books.waiting() if number == "CCA-1"]
        if not waiting:
            break
        books.lodge(min(waiting), licence)
    declared = sum(Decimal(charged(e.snapshot)) for e in books.db.query(ExciseLodgement).filter_by(org_id=books.org_id))
    paid = DutyPaid(books.db, books.org_id)
    warned = sum(Decimal(r["quantity"]) for r in paid.on_no_entry(date.min, date.max))
    late = sum(Decimal(row["quantity"]) for row, _removal in paid.late(licence.id).owed)
    assert declared + warned + late == sum(sold.values())


# --- over HTTP -------------------------------------------------------------------------------------


def test_the_page_looks_then_saves(books, flask_app):
    from app.core.db.models.organisation import Organisation

    org = books.db.get(Organisation, books.org_id)
    client = user_client(books.db, flask_app, org)
    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    url = f"{API}/cca-licences/{licence.id}/dates"
    looked = client.post(url, json=ask(licence, "2026-01-01"))
    assert looked.status_code == 200 and looked.get_json()["saved"] is False
    assert client.get(f"{API}/premises").get_json()["date_changes"] == []
    data = ask(licence, "2026-01-01", effect=looked.get_json()["effect"]["effect_id"])
    assert client.post(url, json=data).get_json()["saved"] is True
    overview = client.get(f"{API}/premises").get_json()
    assert overview["licences"][0]["valid_from"] == overview["coverage"][0]["valid_from"] == "2026-01-01"
    assert len(overview["date_changes"]) == 2 and overview["date_changes"][0]["changed_by"]
    assert client.post(url, json=data).status_code == 409
    assert client.post(url, json={**ask(licence, "2026-01-01"), "number": "CCA-9"}).status_code == 400
    assert client.post(url, json={**data, "reason": " "}).status_code == 400
    assert client.post(f"{API}/cca-licences/{uuid4()}/dates", json=data).status_code == 404


def test_another_business_and_someone_who_only_looks_cannot(books, flask_app):
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import UserRole
    from tests.factories import OrganisationFactory

    licence = books.licence("CCA-1", books.main, since="2026-07-15")
    cover = area(books, licence)
    data = ask(licence, "2026-01-01")
    other = user_client(books.db, flask_app, OrganisationFactory())
    viewer = user_client(books.db, flask_app, books.db.get(Organisation, books.org_id), UserRole.PRODUCTION)
    for client, status in ((other, 404), (viewer, 403)):
        assert client.post(f"{API}/cca-licences/{licence.id}/dates", json=data).status_code == status
        assert client.post(f"{API}/cca-coverage/{cover.id}/dates", json=data).status_code == status
