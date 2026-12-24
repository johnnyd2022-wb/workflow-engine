"""A late removal that can't be worked out is a problem on the next draft, as it is in its own period (EXCISE-LATE-NOTICE)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date

import pytest

from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.modules.nz_alcohol import excise
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import GIN, world  # noqa: F401

RUM = "Rum - final product"
SEPTEMBER, OCTOBER, NOVEMBER = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)
SOLD = date(2026, 9, 28)
TODAY = date(2026, 12, 20)


def _draft(world, start):
    return excise.draft(world["db"], world["org"].id, start, "monthly", today=TODAY)


def _lodge(world, start):
    excise.lodge(world["db"], world["org"].id, start, "monthly", start, None, None, today=TODAY)
    world["db"].commit()


def _rum_profile(world, pack):
    db, org = world["db"], world["org"]
    profile = AlcoholProductProfile(
        org_id=org.id,
        inventory_name=RUM,
        output_id=output_for(db, org.id, RUM),
        product_type="spirits",
        pack_volume_ml=pack,
        customs_product_code="2208.50.00",
    )
    db.add(profile)
    db.commit()
    return profile


def _no_setup(world):
    return world["lot"]("R1", 10, name=RUM)


def _no_pack(world):
    _rum_profile(world, None)
    return world["lot"]("R1", 10, name=RUM)


def _no_abv(world):
    return world["lot"]("V9", 10, abv=None)


MISSING = pytest.mark.parametrize(
    ("missing", "product", "reason"),
    [
        (_no_setup, RUM, "Not set up as an excise product"),
        (_no_pack, RUM, "Pack volume missing"),
        (_no_abv, GIN, "No ABV recorded for this batch or product"),
    ],
    ids=["no-setup", "no-pack-volume", "no-abv"],
)


@MISSING
def test_a_late_removal_missing_setup_is_a_problem_like_in_its_own_period(world, missing, product, reason):
    lot = missing(world)
    world["sell"](lot, "2", SOLD, "INV-LATE")
    own_period = _draft(world, SEPTEMBER)["problems"]
    assert [(p["product"], p["reason"], p["removals"]) for p in own_period] == [(product, reason, 1)]

    db = world["db"]
    db.query(excise.ExciseLodgement).filter_by(org_id=world["org"].id).delete()
    # The same sale, recorded after September was lodged.
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

    db.query(SalesFifoAllocation).filter_by(org_id=world["org"].id).delete()
    db.commit()
    _lodge(world, SEPTEMBER)
    world["sell"](lot, "2", SOLD, "INV-LATE")

    october = _draft(world, OCTOBER)
    assert october["problems"] == own_period  # same words, and the same Settings link
    assert october["entry"]["complete"] is False
    with pytest.raises(ValueError, match="Resolve excise capture problems"):
        _lodge(world, OCTOBER)


def test_alike_problems_are_one_line_and_setup_clears_them(world):
    rum = _no_setup(world)
    _lodge(world, SEPTEMBER)
    world["sell"](rum, "2", SOLD, "INV-LATE")
    world["sell"](rum, "1", SOLD, "INV-LATE-2")
    world["sell"](rum, "1", date(2026, 10, 5), "INV-OCT")
    (problem,) = _draft(world, OCTOBER)["problems"]
    assert problem["removals"] == 3 and problem["output_id"] == str(rum.source_output_id)

    _rum_profile(world, 700)
    october = _draft(world, OCTOBER)
    assert october["problems"] == [] and october["entry"]["complete"] is True
    assert sorted(a["reference"] for a in october["adjustments"]) == ["INV-LATE", "INV-LATE-2"]


def test_a_removal_already_carried_is_not_a_problem_when_its_setup_goes(world):
    profile = _rum_profile(world, 700)
    rum = world["lot"]("R1", 10, name=RUM)
    _lodge(world, SEPTEMBER)
    world["sell"](rum, "2", SOLD, "INV-LATE")
    _lodge(world, OCTOBER)
    world["db"].delete(profile)
    world["db"].commit()
    november = _draft(world, NOVEMBER)
    assert november["problems"] == [] and november["adjustments"] == []


def test_a_late_sale_that_can_be_worked_out_is_in_the_totals(world):
    """Johnny, 25 December 2026: a late sale is taken from the current period's excise (EXCISE-LATE-NOT-IN-TOTAL)."""
    gin = world["lot"]("GIN", 50)
    _lodge(world, SEPTEMBER)
    world["sell"](gin, "2", SOLD, "INV-LATE")
    october = _draft(world, OCTOBER)
    assert (october["total_duty"], october["entry"]["total_duty"]) == ("39.49", "39.49")
    assert len(october["adjustments"]) == 1 and october["problems"] == []
