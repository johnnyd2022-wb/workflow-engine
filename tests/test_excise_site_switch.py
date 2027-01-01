"""Turning several sites on or off never offers a lodged entry again, and never hides a sale recorded late for it
(WB EXCISE-SITE-SWITCH-LODGED-AGAIN)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.db.models.stock_location import StockLocation
from app.core.db.models.user import User
from app.features.compliant.models.customs_date_change import CustomsDateChange
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.modules.nz_alcohol import excise, late_removals, premises
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from app.features.compliant.platform.stock_movements import evaluate_stock_movement, prepare_stock_movement
from app.features.crm.models.crm_task import CRMTask
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.site_transfers import service as site_transfers
from app.features.sites.service import ensure_default
from app.features.tastings.models import Tasting, TastingAllocation, TastingStockLot
from app.features.tastings.services import tasting_service
from tests.factories import grant_multi_site
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_customs_premises import coverage_data, licence_data
from tests.test_excise import GIN, world  # noqa: F401 -- shared fixture
from tests.test_excise_duty_paid import charged
from tests.test_excise_old_rows import BATCH, LOT, make_old
from tests.test_excise_per_cca import HOME_CONSUMPTION
from tests.test_tastings import payload

JUL, AUG, SEP, OCT, NOV = (date(2026, month, 1) for month in (7, 8, 9, 10, 11))
TODAY = date(2026, 11, 5)
MONTHS = (JUL, AUG, SEP, OCT)


class Switch:
    def __init__(self, world):
        self.world, self.db, self.org_id = world, world["db"], world["org"].id
        self.lot = world["lot"]("MAIN", 500)
        self.main = ensure_default(self.db, self.org_id)
        grant_multi_site(self.db, self.org_id)
        self.db.commit()

    def several(self, on=True):
        self.db.query(Organisation).filter_by(id=self.org_id).update({"multiple_sites_enabled": on})
        if on:
            self.lot.site_id = self.main.id
        self.db.commit()

    def licence(self, number, site=None, since="2026-01-01", until=None, kind="lma"):
        row = premises.add_licence(
            self.db, self.org_id, licence_data(number=number, kind=kind, valid_from=since, valid_until=until)
        )
        if site is not None:
            premises.add_coverage(self.db, self.org_id, coverage_data(row, site, valid_from=since, valid_until=until))
        self.db.commit()
        return row

    def second_site(self, name="Bond store"):
        site = Site(org_id=self.org_id, name=name, kind="storage", is_active=True)
        self.db.add(site)
        self.db.commit()
        return site

    def area(self, site, licence, name="Back room", since="2026-01-01", until=None):
        """A named place the licence covers. Nobody has ticked that it is inside a licensed area, as is usual."""
        place = StockLocation(id=uuid4(), org_id=self.org_id, site_id=site.id, name=name)
        self.db.add(place)
        self.db.flush()
        assert not place.inside_licensed_area
        self.cover(site, place, licence, since, until)
        return place

    def cover(self, site, place, licence, since="2026-01-01", until=None):
        dates = {"valid_from": since, "valid_until": until}
        premises.add_coverage(self.db, self.org_id, coverage_data(licence, site, location_id=str(place.id), **dates))
        self.db.commit()

    def second_lot(self, site, batch="BOND", place=None):
        lot = self.world["repo"].create_inventory_item(
            org_id=self.org_id,
            name=GIN,
            quantity="100",
            unit="bottles",
            inventory_type="final_product",
            supplier_batch_number=batch,
            extra_data={"abv_percent": "44"},
            site_id=site.id,
            location_id=place.id if place else None,
            source_output_id=output_for(self.db, self.org_id, GIN),
        )
        self.db.commit()
        return lot

    def sell(self, units, month, lot=None, number=None):
        return self.world["sell"](lot or self.lot, str(units), month.replace(day=10), number)

    def taste(self, units, day, lot=None):
        """Bottles taken out to a tasting on ``day``, recorded now. Returns the record its removal has."""
        lot, rep = lot or self.lot, self.db.query(User).filter_by(org_id=self.org_id).first()
        lot.extra_data = {**lot.extra_data, "opening_stock": True}
        event = tasting_service.save_event(self.db, self.org_id, rep.id, payload(rep, lot, str(units)))
        tasting_service.dispatch(self.db, self.org_id, rep.id, event.id, {"actual_date": day.isoformat()}, str(uuid4()))
        self.db.commit()
        (taken,) = self.db.query(TastingStockLot).filter_by(org_id=self.org_id, tasting_id=event.id)
        return f"tasting:{taken.id}"

    def draft(self, month, licence=None, frequency="monthly"):
        return excise.draft(
            self.db, self.org_id, month, frequency, today=TODAY, licence_id=licence.id if licence else None
        )

    def lodge(self, month, licence=None, frequency="monthly"):
        row = excise.lodge(
            self.db,
            self.org_id,
            month,
            frequency,
            TODAY,
            None,
            None,
            today=TODAY,
            licence_id=licence.id if licence else None,
        )
        self.db.commit()
        return row

    def waiting(self, frequency="monthly"):
        """``(first day, last day, licence)`` of every finished entry still to lodge from July."""
        paid, found = DutyPaid(self.db, self.org_id), set()
        numbers = {lic.id: lic.number for lic in self.db.query(CustomsLicence).filter_by(org_id=self.org_id)}
        for month in MONTHS:
            for start, end, licence, entry in excise.entry_periods(self.db, self.org_id, month, frequency, paid):
                if entry is None and end <= TODAY:
                    found.add((start, end, numbers.get(licence)))
        return sorted(found, key=lambda p: (p[0], p[1], p[2] or ""))

    def position(self, frequency="monthly"):
        settings = {"excise_frequency": frequency, "excise_tracking_from": "2026-07-01"}
        return excise.position(self.db, self.org_id, SimpleNamespace(settings=settings, created_at=None), today=TODAY)


@pytest.fixture
def switch(world):
    made = Switch(world)
    yield made
    db, org_id = made.db, made.org_id
    db.rollback()
    # Test-only evidence purge, as tests/test_site_transfers.py does: receipt proof is immutable.
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    arrived = db.query(InventoryItem).filter(
        InventoryItem.org_id == org_id, InventoryItem.transfer_receipt_id.isnot(None)
    )
    arrived.update({"transfer_receipt_id": None, "supplier_batch_number": None}, synchronize_session=False)
    for model in (SiteStockReceipt, SiteStockTransfer):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    for model in (TastingAllocation, TastingStockLot, Tasting, CRMTask, InventoryMovement):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    for model in (ExciseLeftOutRemoval, ExciseLodgement, CustomsDateChange, CustomsCoverage, CustomsLicence):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()


def test_a_late_sale_from_a_registered_area_nobody_flagged_is_owed(switch):
    """Codex on !1058: July was lodged as one site. Four bottles sold in July from an area CCA-2 covers were on no
    entry, because the area's own flag was never set."""
    switch.lodge(JUL)
    switch.several()
    bond = switch.second_site()
    first, second = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", bond, kind="oss")
    switch.sell(4, JUL, lot=switch.second_lot(bond, place=switch.area(bond, second)))
    assert (charged(switch.draft(AUG, first)), charged(switch.draft(AUG, second))) == (0, 4)
    switch.lodge(AUG, second)
    switch.lodge(AUG, first)
    assert (charged(switch.draft(SEP, first)), charged(switch.draft(SEP, second))) == (0, 0)


def test_a_sale_an_entry_left_out_for_its_area_is_owed_once_that_is_registered(switch):
    """Sold before July was lodged. As one site the area was outside; the register now says it was inside."""
    switch.several()
    bond = switch.second_site()
    room = StockLocation(id=uuid4(), org_id=switch.org_id, site_id=bond.id, name="Back room")
    switch.db.add(room)
    switch.db.commit()
    lot = switch.second_lot(bond, place=room)
    switch.several(False)
    switch.sell(4, JUL, lot=lot)
    assert charged(switch.lodge(JUL).snapshot) == 0
    switch.several()
    licence = switch.licence("CCA-2", bond, kind="oss")
    assert charged(switch.draft(AUG, licence)) == 0
    switch.cover(bond, room, licence)
    assert charged(switch.draft(AUG, licence)) == 4


def test_a_registered_area_still_counts_back_at_one_site(switch):
    switch.several()
    bond = switch.second_site()
    second = switch.licence("CCA-2", bond, kind="oss")
    lot = switch.second_lot(bond, place=switch.area(bond, second))
    switch.lodge(JUL, second)
    switch.several(False)
    switch.sell(4, AUG, lot=lot)
    assert charged(switch.draft(AUG)) == 4
    switch.sell(3, JUL, lot=lot)  # late, in the month its licence lodged
    assert charged(switch.lodge(AUG).snapshot) == 7
    assert charged(switch.draft(SEP)) == 0


@pytest.fixture
def sent_home(switch):
    """July lodged with nothing as one site, then a bond store under CCA-2; the main site is under no licence. Six
    bottles go from the bond to the main site as a removal on 20 July, and four of them are sold there on the 22nd."""
    switch.lodge(JUL)
    switch.several()
    bond = switch.second_site()
    switch.bond_licence = switch.licence("CCA-2", bond, kind="oss")
    transfer = dispatch(switch, switch.second_lot(bond), switch.main, HOME_CONSUMPTION)
    arrived = receive(switch, transfer)
    switch.world["sell"](arrived, "4", date(2026, 7, 22), "INV-HOME")
    return switch


def dispatch(switch, lot, to, approval, units="6", on="2026-07-20"):
    actor = switch.db.query(User).filter_by(org_id=switch.org_id).first()
    data = {
        "source_item_id": str(lot.id),
        "destination_site_id": str(to.id),
        "destination_location_id": None,
        "quantity": units,
        "carrier": "Own van",
        "consignment_reference": "MV-1",
        "occurred_on": on,
        "approval": {**approval, "measured_on": on},
    }
    sent, _ = site_transfers.dispatch(
        switch.db, switch.org_id, actor.id, str(uuid4()), data, evaluate_stock_movement, prepare_stock_movement
    )
    switch.db.commit()
    return sent


def receive(switch, sent, on="2026-07-21"):
    data = {"quantity": str(sent.quantity), "occurred_on": on}
    receipt, _ = site_transfers.receive(
        switch.db, switch.org_id, sent.created_by_user_id, sent.id, str(uuid4()), data, evaluate_stock_movement
    )
    switch.db.commit()
    lots = switch.db.query(InventoryItem).filter_by(org_id=switch.org_id, transfer_receipt_id=receipt.id)
    return lots.one()


def test_bottles_sent_out_as_a_removal_owe_nothing_when_sold(sent_home):
    """Codex on !1058: August charged for the dispatch and for selling the same bottles."""
    licence = sent_home.bond_licence
    assert charged(sent_home.draft(AUG, licence)) == 6
    sent_home.lodge(AUG, licence)
    assert charged(sent_home.draft(SEP, licence)) == 0


def test_bottles_sent_out_as_a_removal_pay_once_back_at_one_site(sent_home):
    """In a month still to lodge, and late in one lodged before."""
    sent_home.lodge(AUG, sent_home.bond_licence)
    bond = sent_home.db.query(Site).filter_by(org_id=sent_home.org_id, name="Bond store").one()
    sent = dispatch(
        sent_home, sent_home.second_lot(bond, "BOND-9"), sent_home.main, HOME_CONSUMPTION, "5", "2026-09-04"
    )
    sent_home.world["sell"](receive(sent_home, sent, "2026-09-05"), "3", date(2026, 9, 6), "INV-SEP")
    sent_home.several(False)
    assert charged(sent_home.draft(SEP)) == 5
    sent_home.lodge(SEP)
    assert charged(sent_home.draft(OCT)) == 0


def test_every_licence_with_an_entry_to_lodge_has_its_link(switch):
    """CCA-1 lodged July; CCA-2 and CCA-3 hadn't when the business went back to one site."""
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    others = [
        switch.licence(number, switch.second_site(name), kind="oss")
        for number, name in (("CCA-2", "Bond store"), ("CCA-3", "Far store"))
    ]
    switch.lodge(JUL, first)
    switch.several(False)
    cfg = {"frequency": "monthly", "tracking_from": "2026-07-01", "reminders_from": "2026-07-01"}
    _rows, links, _licence = excise.period_picker(switch.db, switch.org_id, cfg, None, TODAY)
    assert [(link["number"], link["period_start"]) for link in links] == [
        ("CCA-2", "2026-07-01"),
        ("CCA-3", "2026-07-01"),
    ]
    # Each link opens its own entry, there and back from the whole business's August.
    for licence in (*others, *others):
        july = switch.draft(JUL, licence)
        assert (july["cca"]["number"], july["status"]) == (licence.number, "draft")
        assert switch.draft(AUG, licence)["cca"] is None


def tastings(draft):
    """The record of each tasting an entry charges for."""
    rows = [row for line in draft["lines"] for row in line["removals"] if row["kind"] == "tasting"]
    return [row["record"] for row in rows + [a for a in draft["adjustments"] if a["kind"] == "tasting"]]


def test_a_tasting_in_a_month_lodged_as_one_site(switch):
    """The page failed for a business that lodged as one site, had a tasting, then added licences. One tasting is on
    the July entry; another in July, recorded since, goes on the next entry of one licence."""
    on_july = switch.taste(2, JUL.replace(day=3))
    assert tastings(switch.lodge(JUL).snapshot) == [on_july]
    late = switch.taste(3, JUL.replace(day=5))
    switch.several()
    first, second = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", switch.second_site(), kind="oss")
    assert (tastings(switch.draft(AUG, first)), tastings(switch.draft(AUG, second))) == ([late], [])
    assert switch.position()["unlodged_periods"] == 6  # August to October, for each licence
    assert tastings(switch.lodge(AUG, first).snapshot) == [late]
    assert tastings(switch.draft(SEP, first)) == []


def test_stock_measured_for_one_site_counts_its_tastings(switch):
    """The tasting's bottles are on its own record, which says the site they left."""
    from app.features.compliant.modules.nz_alcohol.stock_measures import NZAlcoholStockMeasures

    switch.several()
    bond = switch.second_site()
    switch.licence("CCA-1", switch.main)
    record = switch.taste(2, JUL.replace(day=3))

    def left(site):
        flows = NZAlcoholStockMeasures().flows(switch.db, switch.org_id, JUL, AUG, site.id)
        return [(flow.record, flow.quantity) for flow in flows]

    assert (left(switch.main), left(bond)) == ([(record, 2)], [])


def test_an_entry_two_licences_show_is_counted_once(switch):
    """July, lodged as one site, is on each licence's page. No total or count may add it up per licence."""
    from app.features.compliant.modules.nz_alcohol.stock_measures import NZAlcoholStockMeasures

    switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    licences = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", switch.second_site(), kind="oss")
    shown = excise.entries(switch.db, switch.org_id, JUL, "monthly", today=TODAY)
    assert [(e["status"], e["whole_business"], e["total_duty"]) for e in shown] == [("lodged", True, "197.43")] * 2
    totals = switch.position()
    assert (totals["year"]["duty"], totals["year"]["lodged_periods"]) == ("197.43", 1)
    assert totals["unlodged_periods"] == 6  # August to October, for each licence
    # Were it the period now running, it is that period's figure once.
    settings = {"excise_frequency": "monthly", "excise_tracking_from": "2026-07-01"}
    profile = SimpleNamespace(settings=settings, created_at=None)
    july = excise.position(switch.db, switch.org_id, profile, today=JUL.replace(day=20))["this_period"]
    entry = shown[0]
    assert (july["total_lal"], july["estimate"]) == (entry["total_lal"], entry["entry"]["total"])
    for licence in licences:
        rows, waiting, _ = excise.period_picker(
            switch.db, switch.org_id, excise.settings_for(profile), licence.id, TODAY
        )
        assert [bool(lodged) for start, _end, lodged in rows if start == JUL] == [True]
        assert [choice["period_start"] for choice in waiting] == ["2026-08-01"] * 2
    # What stock reports, and the records kept as evidence, say was declared.
    measures = NZAlcoholStockMeasures()
    assert [r["measure"] for r in measures.declared(switch.db, switch.org_id, JUL, AUG)] == [entry["total_lal"]]
    assert len(measures.declared_periods(switch.db, switch.org_id, 12)) == 1


def test_an_entry_lodged_as_one_site_is_not_offered_again(switch):
    """INV-J and its duty are on the entry for July. With two licences since, neither is asked for July again."""
    switch.sell(10, JUL, number="INV-J")
    before = switch.lodge(JUL)
    figures = dict(before.snapshot)
    switch.several()
    first, second = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", switch.second_site(), kind="oss")
    for licence in (first, second):
        july = switch.draft(JUL, licence)
        assert (july["status"], july["total_duty"], july["whole_business"]) == ("lodged", "197.43", True)
        with pytest.raises(ValueError, match="already recorded as lodged"):
            switch.lodge(JUL, licence)
    assert [w for w in switch.waiting() if w[0] == JUL] == []
    assert switch.position()["year"]["duty"] == "197.43"
    switch.db.refresh(before)
    assert before.snapshot == figures


@pytest.mark.parametrize("since", ["2026-01-01", "2026-09-01"])
def test_a_late_sale_of_the_one_site_entry_is_owed_once(switch, since):
    """July was lodged with 10 bottles. 3 more turn up later: one licence's next entry carries them, no other does,
    whether or not a licence was registered back in July."""
    switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.lodge(AUG)
    switch.several()
    first = switch.licence("CCA-1", switch.main, since=since)
    second = switch.licence("CCA-2", switch.second_site(), since=since, kind="oss")
    switch.sell(3, JUL, number="INV-LATE")
    assert [charged(switch.draft(SEP, licence)) for licence in (first, second)] == [3, 0]
    assert switch.position()["year"]["duty"] == "256.66"  # 13 bottles: $197.43 + $59.23
    entry = switch.lodge(SEP, first)
    assert [a["reference"] for a in entry.snapshot["adjustments"]] == ["INV-LATE"]
    switch.lodge(SEP, second)
    assert [charged(switch.draft(OCT, licence)) for licence in (first, second)] == [0, 0]
    assert switch.position()["year"]["duty"] == "256.66"


def test_a_late_sale_goes_to_the_licence_that_covered_its_stock(switch):
    """A sale matched to the bond store's own stock belongs to the licence there."""
    switch.lodge(JUL)
    switch.several()
    bond = switch.second_site()
    first, second = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", bond, kind="oss")
    switch.sell(4, JUL, lot=switch.second_lot(bond))
    assert [charged(switch.draft(AUG, licence)) for licence in (first, second)] == [0, 4]


def test_duty_paid_stock_at_an_unlicensed_site_stays_out(switch):
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    switch.sell(4, JUL, lot=switch.second_lot(switch.second_site("Shop")))
    assert charged(switch.draft(AUG, first)) == 0


def test_a_licence_that_began_later_shows_no_earlier_entry_to_lodge(switch):
    """Only CCA-1 existed when July was lodged. CCA-2 began in September: it has nothing before then."""
    switch.lodge(JUL)
    switch.lodge(AUG)
    switch.several()
    switch.licence("CCA-1", switch.main)
    second = switch.licence("CCA-2", switch.second_site(), since="2026-09-01", kind="oss")
    assert switch.waiting() == [
        (SEP, OCT, "CCA-1"),
        (SEP, OCT, "CCA-2"),
        (OCT, NOV, "CCA-1"),
        (OCT, NOV, "CCA-2"),
    ]
    listed = excise.listed_periods(switch.db, switch.org_id, "monthly", second.id, TODAY)
    assert min(start for start, _end, _entry in listed) == SEP


def test_months_not_lodged_before_the_switch_are_still_owed(switch):
    switch.sell(5, AUG)
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    assert switch.waiting()[0] == (AUG, SEP, "CCA-1") and charged(switch.draft(AUG, first)) == 5


def test_a_longer_one_site_entry_covers_only_its_own_days(switch):
    """July lodged on its own, then yearly with a licence: what is left starts in August."""
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    draft = switch.draft(AUG, first, "twelve_monthly")
    assert (draft["period_start"], draft["period_end"]) == ("2026-08-01", "2027-06-30")


@pytest.mark.parametrize("units, owed, credit", [(14, 4, 0), (6, 0, 4)])
def test_a_declared_sale_changed_after_the_switch(switch, units, owed, credit):
    """10 bottles were declared as one site. Now 14: 4 more are owed. Now 6: 4 are a possible credit. Once each."""
    invoice = switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    licences = [switch.licence("CCA-1", switch.main), switch.licence("CCA-2", switch.second_site(), kind="oss")]
    resize(switch, invoice, units)
    for month in (AUG, SEP):
        drafts = [switch.draft(month, licence) for licence in licences]
        assert sum(map(charged, drafts)) == (owed if month == AUG else 0)
        listed = [Decimal(r["quantity"]) for d in drafts for r in d["returns"]]
        assert sum(listed) == (credit if month == AUG else 0)
        for licence in licences:
            switch.lodge(month, licence)


@pytest.mark.parametrize("lodged", [False, True])
def test_a_declared_sale_moved_to_a_later_month_is_not_charged_again(switch, lodged):
    invoice = switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    if lodged:
        switch.lodge(AUG, first)
    invoice.date = AUG.replace(day=12)
    switch.db.commit()
    assert charged(switch.draft(SEP if lodged else AUG, first)) == 0


def test_a_month_lodged_as_one_site_is_not_estimated_again_before_a_licence_is_registered(switch):
    """10 bottles in July, lodged. Several sites are on and no licence is registered yet: July is $197.43, once."""
    switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    assert switch.waiting() == [(AUG, SEP, None), (SEP, OCT, None), (OCT, NOV, None)]
    year = switch.position()["year"]
    assert (year["duty"], year["lodged_duty"], year["estimated_duty"]) == ("197.43", "197.43", "0.00")
    # A month nobody lodged still asks for the licences.
    assert "Register the CCA licences" in switch.draft(AUG)["problems"][0]["reason"]


def test_a_part_lodged_period_asks_only_for_the_rest_before_a_licence_is_registered(switch):
    switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    assert (AUG, date(2027, 7, 1), None, None) in excise.entry_periods(
        switch.db, switch.org_id, AUG, "twelve_monthly", DutyPaid(switch.db, switch.org_id)
    )
    assert switch.position("twelve_monthly")["year"]["duty"] == "197.43"


def resize(switch, invoice, units):
    """As an edited invoice does: the stock goes back and is taken again in a new record."""
    retake(switch, invoice, (switch.lot, units))


def retake(switch, invoice, *lines):
    """The same, with ``(lot, units)`` for each line."""
    switch.db.query(SalesFifoAllocation).filter_by(xero_invoice_id=invoice.xero_invoice_id).delete()
    for line, (lot, units) in enumerate(lines):
        switch.db.add(
            SalesFifoAllocation(
                org_id=switch.org_id,
                xero_invoice_id=invoice.xero_invoice_id,
                xero_line_key=f"l{line + 1}",
                inventory_item_id=lot.id,
                product_name=lot.name,
                quantity=units,
                unit=lot.unit,
            )
        )
    switch.db.commit()


def test_a_second_batch_on_a_declared_sale_is_not_a_credit_afterwards(switch):
    """Codex on !1058: 10 on July's one-site entry, then 4 more from another batch on CCA-1's August entry."""
    invoice, other = switch.sell(10, JUL), switch.second_lot(switch.main)
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    invoice.date = AUG.replace(day=10)
    switch.db.add(
        SalesFifoAllocation(
            org_id=switch.org_id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="l2",
            inventory_item_id=other.id,
            product_name=other.name,
            quantity=4,
            unit=other.unit,
        )
    )
    switch.db.commit()
    assert charged(switch.draft(AUG, first)) == 4
    switch.lodge(AUG, first)
    september = switch.draft(SEP, first)
    assert (charged(september), september["returns"]) == (0, [])


def test_splitting_a_sale_two_kinds_of_entry_declared_charges_nothing(switch):
    """Codex on !1058: 10 as one site and 4 by licence. The same 14 on two lines owe nothing more."""
    invoice = switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    invoice.date = AUG.replace(day=10)
    resize(switch, invoice, 14)
    assert charged(switch.lodge(AUG, first).snapshot) == 4
    invoice.date = SEP.replace(day=10)
    retake(switch, invoice, (switch.lot, 7), (switch.lot, 7))
    september = switch.draft(SEP, first)
    assert (charged(september), september["returns"]) == (0, [])


@pytest.mark.parametrize("units, credit", [(10, 4), (6, 8), (14, 0)])
def test_a_sale_declared_on_both_kinds_of_entry_is_a_credit_once_when_cut(switch, units, credit):
    """10 bottles on July's one-site entry and 4 more on CCA-1's August entry."""
    invoice = switch.sell(10, JUL)
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    invoice.date = AUG.replace(day=12)
    resize(switch, invoice, 14)
    assert charged(switch.draft(AUG, first)) == 4
    switch.lodge(AUG, first)
    resize(switch, invoice, units)
    september = switch.draft(SEP, first)
    assert (charged(september), sum(Decimal(r["quantity"]) for r in september["returns"])) == (0, credit)
    switch.lodge(SEP, first)
    assert switch.draft(OCT, first)["returns"] == []


@pytest.mark.parametrize("later", [False, True])
def test_a_sale_given_a_date_in_a_month_already_lodged_is_owed(switch, later):
    """It was recorded before July was lodged, but dated in August. Then its invoice is corrected to July."""
    invoice = switch.sell(5, AUG)
    switch.lodge(JUL)
    if later:
        switch.several()
    first = switch.licence("CCA-1", switch.main) if later else None
    invoice.date = JUL.replace(day=20)
    switch.db.commit()
    assert charged(switch.draft(AUG, first)) == 5
    switch.lodge(AUG, first)
    assert charged(switch.draft(SEP, first)) == 0


def test_a_form_opened_for_a_licence_is_refused_once_the_business_is_one_site(switch):
    """Its days are now the whole business's, which isn't what the person checked (EXCISE-STALE-CCA-LODGE)."""
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    switch.sell(5, OCT)
    switch.several(False)
    with pytest.raises(ValueError, match="changed since you opened the page"):
        switch.lodge(OCT, first)
    assert switch.lodge(OCT).licence_id is None


# --- several sites back to one ------------------------------------------------------------------


def test_entries_lodged_by_licence_are_not_offered_again_as_one_site(switch):
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    switch.sell(10, JUL)
    switch.lodge(JUL, first)
    switch.several(False)
    assert switch.draft(JUL)["status"] == "lodged"
    assert switch.waiting() == [(AUG, SEP, None), (SEP, OCT, None), (OCT, NOV, None)]
    assert switch.position()["year"]["duty"] == "197.43"
    switch.sell(3, JUL)
    assert charged(switch.draft(AUG)) == 3
    switch.lodge(AUG)
    assert charged(switch.draft(SEP)) == 0 and switch.position()["year"]["duty"] == "256.66"


def test_the_licence_that_had_not_lodged_still_owes_its_entry(switch):
    """CCA-1 lodged July and CCA-2 didn't. As one site again, CCA-2's 5 bottles are still to lodge."""
    switch.several()
    bond = switch.second_site()
    first, second = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", bond, kind="oss")
    switch.sell(10, JUL)
    switch.sell(5, JUL, lot=switch.second_lot(bond))
    switch.lodge(JUL, first)
    switch.several(False)
    assert switch.waiting() == [(JUL, AUG, "CCA-2"), (AUG, SEP, None), (SEP, OCT, None), (OCT, NOV, None)]
    assert switch.position()["year"]["duty"] == "296.14"  # $197.43 + $98.71: 15 bottles, once each
    assert charged(switch.draft(JUL, second)) == 5
    with pytest.raises(ValueError, match="choose the licence"):
        switch.lodge(JUL)
    switch.lodge(JUL, second)
    assert switch.waiting()[0] == (AUG, SEP, None) and charged(switch.draft(AUG)) == 0


def test_on_and_off_again_leaves_every_entry_where_it_was(switch):
    switch.sell(1, JUL)
    switch.lodge(JUL)
    switch.several()
    first = switch.licence("CCA-1", switch.main)
    switch.sell(2, AUG)
    switch.lodge(AUG, first)
    switch.several(False)
    switch.sell(4, SEP)
    switch.lodge(SEP)
    assert switch.waiting() == [(OCT, NOV, None)]
    switch.sell(8, JUL)
    switch.sell(16, AUG)
    assert charged(switch.draft(OCT)) == 24
    switch.several()
    assert switch.waiting() == [(OCT, NOV, "CCA-1")] and charged(switch.draft(OCT, first)) == 24


def test_a_late_sale_left_out_after_the_switch_stays_out_until_it_is_put_back(switch):
    switch.sell(10, JUL)
    switch.lodge(JUL)
    first = switch.licence("CCA-1", switch.main)
    switch.several()
    switch.sell(3, JUL)
    (late,) = switch.draft(AUG, first)["adjustments"]
    row = late_removals.leave_out(
        switch.db,
        switch.org_id,
        AUG,
        "monthly",
        record=late["record"],
        belongs_to=JUL,
        quantity=Decimal(late["quantity"]),
        reason="Duty paid by hand",
        user_id=None,
        licence_id=first.id,
        today=TODAY,
    )
    switch.db.commit()
    august = switch.draft(AUG, first)
    assert (august["adjustments"], [r["id"] for r in august["left_out"]]) == ([], [str(row.id)])

    # Back at one site it is still out, and named once.
    switch.several(False)
    assert [r["id"] for r in switch.draft(AUG)["left_out"]] == [str(row.id)]
    switch.lodge(AUG)
    assert (switch.draft(SEP)["left_out"], switch.draft(SEP)["adjustments"]) == ([], [])

    late_removals.put_back(switch.db, switch.org_id, row.id, None)
    switch.db.commit()
    (owed,) = switch.draft(SEP)["adjustments"]
    assert Decimal(owed["quantity"]) == 3


@pytest.mark.parametrize("shape", [LOT, BATCH])
def test_a_sale_an_old_one_site_entry_may_have_is_listed_once_and_charged_by_no_licence(switch, shape):
    """Lodged as one site before entries kept a sale's id. Its number and date changed, then several sites came on."""
    sale = switch.sell(6, JUL, number="INV-900")
    make_old(switch.lodge(JUL), shape)
    sale.invoice_number, sale.date = "INV-901", AUG.replace(day=20)
    switch.db.commit()
    switch.several()
    one, two = switch.licence("CCA-1", switch.main), switch.licence("CCA-2", switch.second_site(), kind="oss")
    drafts = {(month, lic.number): switch.draft(month, lic) for month in (AUG, SEP) for lic in (one, two)}
    assert {key: charged(draft) for key, draft in drafts.items()} == dict.fromkeys(drafts, 0)
    listed = {key: [(r["reference"], r["quantity"]) for r in draft["to_check"]] for key, draft in drafts.items()}
    sale_to_check = [("INV-901", "6")]
    assert listed == {
        (AUG, "CCA-1"): sale_to_check,
        (AUG, "CCA-2"): [],
        (SEP, "CCA-1"): sale_to_check,
        (SEP, "CCA-2"): [],
    }
