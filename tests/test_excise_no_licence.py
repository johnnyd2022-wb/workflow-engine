"""With several sites on, stock that left when no CCA licence covered its place is on no entry. Each entry says so,
with the duty at stake, and never adds it by itself (WB EXCISE-SALE-BEFORE-LICENCE)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import threading
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.db import engine
from app.core.db.models.inventory_item import InventoryItem
from app.features.compliant.models import ComplianceProfile
from app.features.compliant.modules.nz_alcohol import excise, premises
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_customs_premises import coverage_data, licence_data
from tests.test_excise import GIN, world  # noqa: F401 -- shared fixture
from tests.test_excise_duty_paid import charged
from tests.test_excise_per_cca import _dispatch_for_home_consumption, two_ccas  # noqa: F401 -- shared fixture
from tests.test_excise_site_switch import AUG, JUL, SEP, TODAY, resize, retake, switch  # noqa: F401 -- shared fixture

JUN = date(2026, 6, 1)


def tracked(switch, since):
    """ "Remind me from" in Compliance settings."""
    profile = switch.db.query(ComplianceProfile).filter_by(org_id=switch.org_id).one()
    profile.settings = {**(profile.settings or {}), "excise_tracking_from": since}
    switch.db.commit()


def named(draft):
    return [(r["reference"], r["date"], r["quantity"], r["duty"]) for r in draft["on_no_entry"]]


def test_a_sale_before_the_licence_began_is_named_with_its_duty(switch):
    """The licence began on 15 July. 10 bottles sold on 10 July: 10 x 0.7 L x 44% = 3.08 LAL x $64.10 = $197.43."""
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-07-15")
    switch.sell(10, JUL, number="INV-EARLY")
    july = switch.draft(JUL, licence)
    assert july["on_no_entry"] == [
        {
            "record": july["on_no_entry"][0]["record"],
            "kind": "sale",
            "reference": "INV-EARLY",
            "date": "2026-07-10",
            "product": GIN,
            "quantity": "10",
            "unit": "bottles",
            "site": switch.main.name,
            "duty": "197.43",
            "reason": None,
        }
    ]
    # Only a warning: no figure changes, and the entry can still be lodged.
    assert (july["total_duty"], july["lines"], july["problems"]) == ("0", [], [])
    entry = switch.lodge(JUL, licence)
    assert entry.snapshot["on_no_entry"] == july["on_no_entry"]


def test_it_is_named_until_it_is_on_an_entry(switch):
    """June had no licence, so it has no entry of its own. Each entry still to lodge says it, and a lodged one keeps
    to its own days."""
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-07-01")
    switch.sell(10, JUN, number="INV-JUNE")
    tracked(switch, "2026-01-01")
    assert named(switch.draft(JUL, licence)) == named(switch.draft(AUG, licence)) != []
    switch.lodge(JUL, licence)
    assert named(switch.draft(JUL, licence)) == []
    assert [r[0] for r in named(switch.draft(AUG, licence))] == ["INV-JUNE"]


def test_adding_the_missing_licence_puts_it_on_an_entry(switch):
    """What the page says to do: the licence held before CCA-2 is registered, and July is no longer missing it."""
    switch.several()
    second = switch.licence("CCA-2", switch.main, since="2026-07-15")
    switch.sell(10, JUL)
    switch.lodge(JUL, second)
    first = switch.licence("CCA-1", switch.main, since="2026-01-01", until="2026-07-14")
    july = switch.draft(JUL, first)
    assert (named(july), charged(july), july["total_duty"]) == ([], 10, "197.43")


def test_adding_the_missing_area_dates_carries_it_late(switch):
    """The licence was in force all along, but the site was put under it too late, and July was lodged meanwhile."""
    switch.several()
    licence = switch.licence("CCA-1")
    premises.add_coverage(
        switch.db, switch.org_id, coverage_data(licence, switch.main, valid_from="2026-07-15", valid_until=None)
    )
    switch.sell(10, JUL)
    assert len(named(switch.draft(JUL, licence))) == 1
    switch.lodge(JUL, licence)
    premises.add_coverage(
        switch.db, switch.org_id, coverage_data(licence, switch.main, valid_from="2026-01-01", valid_until="2026-07-14")
    )
    switch.db.commit()
    assert named(switch.draft(JUL, licence)) == []
    assert charged(switch.draft(AUG, licence)) == 10


def test_a_sale_after_the_licence_ended_is_named(switch):
    switch.several()
    switch.licence("CCA-1", switch.main, until="2026-07-31")
    second = switch.licence("CCA-2", switch.second_site(), kind="oss")
    switch.sell(2, AUG, number="INV-AFTER")
    assert [r[0] for r in named(switch.draft(AUG, second))] == ["INV-AFTER"]


def test_stock_from_a_place_never_licensed_is_not_named(switch):
    """The shop never had a licence: its bottles had their duty paid when they were sent there."""
    switch.several()
    licence = switch.licence("CCA-1", switch.main)
    switch.sell(4, JUL, lot=switch.second_lot(switch.second_site("Shop")))
    assert named(switch.draft(JUL, licence)) == []


def test_days_lodged_as_one_site_are_not_named(switch):
    """July was lodged before the licence began. A sale found late for it goes on the next entry, as it did."""
    switch.lodge(JUL)
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-08-01")
    switch.sell(3, JUL)
    august = switch.draft(AUG, licence)
    assert (named(august), charged(august)) == ([], 3)


def test_a_sale_already_declared_at_another_date_is_not_named(switch):
    """5 bottles were on July's one-site entry. The sale is then dated 10 August, before the licence began."""
    from app.features.crm.models.xero_invoice import XeroInvoice

    switch.sell(5, JUL, number="INV-MOVED")
    switch.lodge(JUL)
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-08-15")
    invoice = switch.db.query(XeroInvoice).filter_by(org_id=switch.org_id, invoice_number="INV-MOVED").one()
    invoice.date = date(2026, 8, 10)
    switch.db.commit()
    assert named(switch.draft(AUG, licence)) == []
    invoice.date = date(2026, 7, 10)
    switch.sell(1, AUG, number="INV-NEW")
    assert [r[0] for r in named(switch.draft(AUG, licence))] == ["INV-NEW"]


def test_lodging_the_covered_part_of_an_invoice_keeps_the_warning_for_the_rest(switch):
    """Codex on !1064: 5 of a sale are from CCA-1's site and 3 from a site CCA-2 only covers from August. The 5 on
    July's entry are no answer to the $59.23 on the other 3."""
    switch.several()
    first, bond = switch.licence("CCA-1", switch.main), switch.second_site()
    switch.licence("CCA-2", bond, since="2026-08-01", kind="oss")
    tracked(switch, "2026-01-01")
    lot = switch.second_lot(bond)
    retake(switch, switch.sell(5, JUL, number="INV-SPLIT"), (switch.lot, 5), (lot, 3))
    warning = [("INV-SPLIT", "2026-07-10", "3", "59.23")]
    assert named(switch.draft(JUL, first)) == warning
    assert charged(switch.lodge(JUL, first).snapshot) == 5
    august = switch.draft(AUG, first)
    assert (named(august), charged(august), august["returns"]) == (warning, 0, [])


def test_what_owes_nothing_is_not_named(switch):
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.compliant.modules.nz_alcohol import not_alcohol

    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-07-15")
    switch.sell(4, JUL)
    assert len(named(switch.draft(JUL, licence))) == 1
    # As a drink with no alcohol is: no strength on its batch, no product set up, and marked by a person.
    switch.lot.extra_data = {}
    switch.db.query(AlcoholProductProfile).filter_by(org_id=switch.org_id).delete()
    switch.db.commit()
    not_alcohol.mark(switch.db, switch.org_id, switch.lot.source_output_id, None)
    switch.db.commit()
    assert named(switch.draft(JUL, licence)) == []


def test_a_product_not_set_up_says_why_no_duty_is_shown(switch):
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-07-15")
    switch.sell(4, JUL)
    switch.db.query(AlcoholProductProfile).filter_by(org_id=switch.org_id).delete()
    switch.db.commit()
    (row,) = switch.draft(JUL, licence)["on_no_entry"]
    assert row["duty"] is None and row["reason"]


def test_earlier_ones_stop_at_the_day_reminders_start(switch):
    """Sales from before the business kept its entries in biz-e aren't raised on every entry."""
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-07-15")
    switch.sell(1, JUN, number="INV-OLD")
    switch.sell(2, JUL, number="INV-NEW")
    tracked(switch, "2026-07-01")
    assert [r[0] for r in named(switch.draft(AUG, licence))] == ["INV-NEW"]


def test_a_sale_after_the_last_licence_ended_is_on_the_summary(switch):
    """No later entry is left to warn on. Once a licence covers the day it goes."""
    switch.several()
    licence = switch.licence("CCA-1", switch.main, until="2026-07-31")
    switch.sell(10, SEP, number="INV-AFTER")
    tracked(switch, "2026-07-01")
    profile = switch.db.query(ComplianceProfile).filter_by(org_id=switch.org_id).one()

    def left():
        rows = excise.position(switch.db, switch.org_id, profile, today=TODAY)["on_no_entry"]
        return [(r["reference"], r["still"]) for r in rows]

    assert left() == [("INV-AFTER", "no_licence")]
    switch.lodge(JUL, licence)
    assert left() == [("INV-AFTER", "no_licence")]
    alert = excise.reminder(switch.db, switch.org_id, profile, today=TODAY)
    assert "1 sale is on no excise entry" in alert["description"]
    switch.licence("CCA-2", switch.main, since="2026-08-01")
    assert left() == []


def test_one_site_names_nothing(switch):
    switch.sell(3, JUL)
    assert switch.draft(JUL)["on_no_entry"] == []


def test_one_site_again_names_what_left_on_a_day_only_licences_lodged(switch):
    """August was lodged by CCA-2 alone. The main site's sale that month is on no entry, then or since."""
    tracked(switch, "2026-07-01")
    switch.several()
    bond = switch.licence("CCA-2", switch.second_site(), kind="oss")
    switch.licence("CCA-1", switch.main, since="2026-09-10")
    switch.lodge(AUG, bond)
    switch.several(False)
    switch.sell(4, AUG)
    switch.sell(2, SEP)  # the one-site entry has this
    september = switch.draft(SEP)
    assert (charged(september), [(r[1], r[2]) for r in named(september)]) == (2, [("2026-08-10", "4")])


@pytest.mark.parametrize("units, undeclared", [(5, None), (3, None), (8, "3")])
def test_a_declared_sale_moved_to_a_day_before_the_licence_is_only_named_for_its_extra(switch, units, undeclared):
    """5 bottles declared on CCA-1's August entry, then dated 11 July, before the licence began on the 15th."""
    tracked(switch, "2026-07-01")
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-07-15")
    switch.lodge(JUL, licence)
    invoice = switch.sell(5, AUG)
    assert charged(switch.lodge(AUG, licence).snapshot) == 5
    invoice.date = date(2026, 7, 11)
    if units != 5:
        resize(switch, invoice, units)
    switch.db.commit()
    for month in (JUL, SEP):
        assert [r[2] for r in named(switch.draft(month, licence))] == ([undeclared] if undeclared else [])


def test_cover_registered_while_an_entry_is_lodged_never_loses_the_duty(switch):
    """Someone registers the area's missing days, and before that is saved someone else lodges July. Lodging waits, so
    July has the sale. Were it not to wait, July wouldn't, and no later entry would say so."""
    switch.several()
    licence = premises.add_licence(switch.db, switch.org_id, licence_data(number="CCA-1", valid_from="2026-01-01"))
    premises.add_coverage(
        switch.db, switch.org_id, coverage_data(licence, switch.main, valid_from="2026-07-15", valid_until=None)
    )
    switch.sell(3, JUL)
    switch.db.commit()
    licence_id, org_id, lodged = licence.id, switch.org_id, []
    premises.add_coverage(
        switch.db, org_id, coverage_data(licence, switch.main, valid_from="2026-01-01", valid_until="2026-07-14")
    )

    def lodge():
        with Session(engine) as other:
            entry = excise.lodge(other, org_id, JUL, "monthly", TODAY, None, None, today=TODAY, licence_id=licence_id)
            lodged.append(entry.snapshot)
            other.commit()

    meanwhile = threading.Thread(target=lodge)
    meanwhile.start()
    meanwhile.join(1.5)
    waited = not lodged
    switch.db.commit()
    meanwhile.join(60)
    assert waited, "July was lodged while its licence was being changed"
    switch.db.expire_all()
    assert (charged(lodged[0]), named(switch.draft(JUL, licence))) == (3, [])
    assert switch.draft(AUG, licence)["adjustments"] == []


def test_the_reminder_says_so(switch):
    switch.several()
    switch.licence("CCA-1", switch.main, since="2026-09-15")
    switch.sell(3, SEP)
    settings = {"excise_frequency": "monthly", "excise_tracking_from": "2026-07-01"}
    due = excise.reminder(
        switch.db, switch.org_id, SimpleNamespace(settings=settings, created_at=None), today=date(2026, 10, 5)
    )
    assert "1 removal is on no entry, because no CCA licence covered the stock that day" in due["description"]


def test_stock_sent_to_a_shop_as_a_removal_is_not_named(two_ccas):
    """Its duty went on the bond store's entry when it left, even though the shop is licensed later."""
    from app.core.db.models.user import User
    from app.features.compliant.platform.stock_movements import evaluate_stock_movement
    from app.features.site_transfers import service

    db, org = two_ccas["db"], two_ccas["org"]
    transfer = _dispatch_for_home_consumption(two_ccas)
    actor = db.query(User).filter(User.org_id == org.id).first()
    service.receive(
        db,
        org.id,
        actor.id,
        str(transfer.id),
        "receive-1",
        {"quantity": "6", "occurred_on": "2026-08-21"},
        evaluate_stock_movement,
    )
    db.commit()
    lot = db.query(InventoryItem).filter_by(org_id=org.id, site_id=transfer.destination_site_id).all()
    lot = next(i for i in lot if i.transfer_receipt_id)
    premises.add_coverage(
        db,
        org.id,
        {
            **coverage_data(two_ccas["oss"], SimpleNamespace(id=lot.site_id), valid_from="2026-09-01"),
            "location_id": str(lot.location_id),
        },
    )
    two_ccas["sell"](lot, "2", date(2026, 8, 25), "INV-SENT")
    db.commit()
    draft = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=two_ccas["oss"].id)
    # INV-SHOP is stock typed in at the shop: biz-e has no record of how its duty was paid, so it still asks.
    assert [r[0] for r in named(draft)] == ["INV-SHOP"]


def test_reading_many_days_asks_the_register_once(switch):
    switch.several()
    licence = switch.licence("CCA-1", switch.main, since="2026-09-01")
    tracked(switch, "2026-01-01")
    counts = []
    for days in ((date(2026, 7, 1),), [date(2026, 8, day) for day in range(1, 9)]):
        for day in days:
            switch.world["sell"](switch.lot, "1", day)
        seen = []

        def note(_conn, _cursor, statement, *_rest, seen=seen):
            seen.append(statement)

        event.listen(engine, "before_cursor_execute", note)
        try:
            switch.draft(SEP, licence)
        finally:
            event.remove(engine, "before_cursor_execute", note)
        counts.append(sum("customs_coverage" in s for s in seen))
    assert counts[0] == counts[1] > 0


def test_an_unflagged_area_with_no_licence_that_day_is_named_after_one_site(switch):
    """July was lodged as one site without 4 bottles from an area nobody had ticked as licensed. The register covers it
    from 15 July, so 10 July is on no licence's entry either: it is named, and what left on 20 July is owed."""
    tracked(switch, "2026-07-01")
    switch.lodge(JUL)
    switch.several()
    bond = switch.second_site()
    second = switch.licence("CCA-2", bond, kind="oss")
    lot = switch.second_lot(bond, place=switch.area(bond, second, since="2026-07-15"))
    switch.sell(4, JUL, lot=lot, number="INV-GAP")
    switch.world["sell"](lot, "3", date(2026, 7, 20), "INV-IN")
    draft = switch.draft(AUG, second)
    assert [(r[0], r[2]) for r in named(draft)] == [("INV-GAP", "4")]
    assert charged(draft) == 3
