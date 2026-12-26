"""A drink at 1.15% ABV or less with no tariff item owes no excise and stops no entry, but each entry lists it with why.
A stronger one, one with no strength, or a batch that disagrees with its product still stops it
(WB EXCISE-LOW-ALCOHOL)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise, sales_excise
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import world  # noqa: F401

LIGHT = "Zero G&T - final product"
SEPTEMBER, OCTOBER, NOVEMBER = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)
SOLD, TODAY = date(2026, 9, 10), date(2026, 12, 20)


@pytest.fixture
def shop(world):
    """September: 2 bottles of gin sold. ``drink`` adds a second product, sets it up and sells 3 of a batch of it."""
    db, org = world["db"], world["org"]
    world["sell"](world["lot"]("G1", 10), 2, SOLD, "INV-GIN")

    def drink(product_abv="0.5", batch_abv="0.5", item=None, category="spirit_drink", profile=True):
        setup = None
        if profile:
            setup = AlcoholProductProfile(
                org_id=org.id,
                inventory_name=LIGHT,
                output_id=output_for(db, org.id, LIGHT),
                product_type="spirits",
                pack_volume_ml=Decimal("250"),
                abv_percent=Decimal(product_abv) if product_abv else None,
                customs_product_code=item,
                excise_category=category,
            )
            db.add(setup)
            db.commit()
        lot = world["lot"]("Z1", 10, abv=batch_abv, name=LIGHT)
        world["sell"](lot, 3, SOLD, "INV-LIGHT")
        return SimpleNamespace(lot=lot, setup=setup)

    return {**world, "drink": drink}


def _draft(shop, start=SEPTEMBER):
    return excise.draft(shop["db"], shop["org"].id, start, "monthly", today=TODAY)


def _lodge(shop, start=SEPTEMBER):
    excise.lodge(shop["db"], shop["org"].id, start, "monthly", start, None, None, today=TODAY)
    shop["db"].commit()


def _listed(draft):
    return [
        (p["reason"], p["abv_percent"], p["quantity"], sorted(r["reference"] for r in p["removals"]))
        for p in draft["not_alcohol"]
    ]


@pytest.mark.parametrize("strength", ["1.15", "0.5"])
def test_a_drink_too_weak_to_be_dutiable_is_left_out_and_listed_with_why(shop, strength):
    before = _draft(shop)
    shop["drink"](strength, strength)
    draft = _draft(shop)
    assert draft["problems"] == [] and draft["entry"] == before["entry"] and draft["entry"]["complete"]
    assert (draft["total_lal"], draft["total_duty"]) == (before["total_lal"], before["total_duty"])
    assert _listed(draft) == [("low_strength", strength, "3", ["INV-LIGHT"])]
    _lodge(shop)
    assert _listed(_draft(shop)) == [("low_strength", strength, "3", ["INV-LIGHT"])]


def test_a_batch_with_no_strength_of_its_own_takes_its_products(shop):
    shop["drink"]("0.5", None)
    assert _listed(_draft(shop)) == [("low_strength", "0.5", "3", ["INV-LIGHT"])]


@pytest.mark.parametrize(
    "setup, reason",
    [
        ({"product_abv": "1.16", "batch_abv": "1.16", "category": None}, "No duty rate for this tariff item"),
        ({"product_abv": "40", "batch_abv": "40", "category": None}, "No duty rate for this tariff item"),
        ({"product_abv": None, "batch_abv": None}, "No ABV recorded"),
        # 42% typed as 0.42: never dropped from the entry.
        ({"product_abv": "42", "batch_abv": "0.42", "category": "gin"}, "the product is set up at 42%"),
        ({"product_abv": None, "batch_abv": "0.42", "category": "gin"}, "the product has no strength"),
        ({"profile": False}, "Not set up as an excise product"),
    ],
)
def test_anything_less_certain_still_stops_the_entry(shop, setup, reason):
    shop["drink"](**setup)
    draft = _draft(shop)
    assert [reason in p["reason"] for p in draft["problems"]] == [True]
    assert not draft["entry"]["complete"] and draft["not_alcohol"] == []
    with pytest.raises(ValueError, match="Resolve excise capture problems"):
        _lodge(shop)


def test_a_weak_product_with_a_strong_batch_is_charged(shop):
    shop["drink"]("0.5", "5")
    draft = _draft(shop)
    assert draft["problems"] == [] and draft["not_alcohol"] == []
    assert "0.0375" in [line["lal"] for line in draft["lines"]]  # 3 x 250 mL at 5%


def test_a_weak_drink_with_a_tariff_item_typed_is_still_entered(shop):
    shop["drink"](item="2208.50.00")
    draft = _draft(shop)
    assert draft["not_alcohol"] == [] and len(draft["lines"]) == 2


def test_a_strength_corrected_after_lodging_puts_what_was_left_out_on_the_next_entry_once(shop):
    drink = shop["drink"]()
    _lodge(shop)
    (lodged,) = shop["db"].query(ExciseLodgement).filter_by(org_id=shop["org"].id)
    snapshot = dict(lodged.snapshot)
    assert _draft(shop, OCTOBER)["adjustments"] == [] and _draft(shop, OCTOBER)["not_alcohol"] == []

    drink.setup.abv_percent = Decimal("5")
    drink.lot.extra_data = {"abv_percent": "5"}
    shop["db"].commit()
    (owed,) = _draft(shop, OCTOBER)["adjustments"]
    assert (owed["reference"], owed["belongs_to"], owed["lal"]) == ("INV-LIGHT", "2026-09-01", "0.0375")
    assert owed["was_low_strength"] and "was_not_alcohol" not in owed
    _lodge(shop, OCTOBER)
    assert _draft(shop, NOVEMBER)["adjustments"] == []
    shop["db"].refresh(lodged)
    assert lodged.snapshot == snapshot


def test_a_late_sale_of_one_is_listed_on_one_later_entry(shop):
    drink = shop["drink"]()
    _lodge(shop)
    shop["sell"](drink.lot, 1, SOLD, "INV-LATE")
    shop["sell"](drink.lot, 2, OCTOBER, "INV-OCT")
    october = _draft(shop, OCTOBER)
    assert october["problems"] == [] and october["adjustments"] == []
    assert _listed(october) == [("low_strength", "0.5", "3", ["INV-LATE", "INV-OCT"])]
    _lodge(shop, OCTOBER)
    assert _draft(shop, NOVEMBER)["not_alcohol"] == []


@pytest.mark.parametrize(
    "tariff, abv, left_out", [(None, "0.5", True), ("99.45.72F", "0.5", False), (None, "5", False)]
)
def test_a_tasting_is_left_out_only_when_its_own_record_agrees(shop, tariff, abv, left_out):
    drink = shop["drink"]()
    fact = {"source_output_id": str(drink.lot.source_output_id), "abv_percent": abv, "tariff_item": tariff}
    removal = excise.Removal("tasting_dispatch", SOLD, None, drink.lot, Decimal("1"), "Tasting", frozen_basis=fact)
    why = excise._left_out(shop["db"], removal, excise.ProductProfiles(shop["db"], shop["org"].id))
    assert (why == {"reason": "low_strength", "abv_percent": "0.5"}) is left_out


def test_the_settings_reminder_does_not_ask_for_a_tariff_it_never_needs(shop):
    shop["drink"](category=None)
    position = excise.position(shop["db"], shop["org"].id, "monthly", today=TODAY)
    assert LIGHT not in position["setup"]["incomplete"]


@pytest.mark.parametrize(
    "product_abv, batch_abv, listed, problem",
    [("0.5", "0.5", 1, None), ("42", "0.42", 0, "set up at 42%")],
)
def test_the_sales_estimate_follows_the_same_rule(shop, product_abv, batch_abv, listed, problem):
    drink = shop["drink"](product_abv, batch_abv)
    ctx = sales_excise._Context(shop["db"], shop["org"].id)
    line = SimpleNamespace(
        batches=[(drink.lot, Decimal("3"))],
        units=Decimal("3"),
        source_output_id=drink.lot.source_output_id,
        product_name=LIGHT,
    )
    report = sales_excise._report(ctx, SEPTEMBER, [line], [], TODAY)
    assert [(p["reason"], p["units"]) for p in report["not_alcohol"]] == [("low_strength", "3")] * listed
    assert len(report["rows"]) == 1 - listed
    assert [problem in p["reason"] for p in report["problems"]] == ([True] if problem else [])
