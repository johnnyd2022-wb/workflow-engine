"""EDIT-FORMS-SAVE-WHOLE-FORM-REST, excise products: saving a product's Customs setup changes only what the person
changed. The page used to send all four values, so fixing the pack size from a page opened earlier put back the product
type, strength or excise item somebody had since corrected, and with it the duty.
"""

from datetime import date
from decimal import Decimal

import pytest

from app.core.db import SessionLocal
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.modules.nz_alcohol import excise
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_nameid_excise import PRODUCTS_API, SEPT, world  # noqa: F401 -- fixture
from tests.test_xero_void_return_concurrency import _in_thread, _until_blocked_or_done

FIELDS = ("excise_category", "pack_volume_ml", "abv_fallback", "tariff_item")


@pytest.fixture
def gin(world):  # noqa: F811
    """Harbour's Gin: 700 mL, 40%, excise item TEST-HARBOUR and no product type."""

    def row():
        rows = world["client"].get(PRODUCTS_API).get_json()["products"]
        return next(p for p in rows if p["output_id"] == str(world["harbour"]))

    def save(page, **changes):
        """What the page sends for ``changes``, having shown ``page`` when it opened."""
        body = {"profile_id": page["profile_id"], "output_id": page["output_id"], "process_id": page["process_id"]}
        seen = {field: page[field] for field in changes}
        return world["client"].put(PRODUCTS_API, json={**body, **changes, "seen": seen})

    return {**world, "row": row, "save": save}


def _setup(row):
    return [row[field] for field in FIELDS]


def test_one_change_leaves_a_colleagues_changes_alone_and_the_duty_right(gin):
    page = gin["row"]()
    assert gin["save"](gin["row"](), abv_fallback="42", tariff_item="TEST-ISLAND").status_code == 200
    assert gin["save"](page, pack_volume_ml="750").status_code == 200
    assert _setup(gin["row"]()) == [None, "750", "42", "TEST-ISLAND"]

    lot = gin["lot"](gin["harbour"])
    gin["sell"](lot, 10)
    draft = excise.draft(gin["db"], gin["org"].id, SEPT, "monthly", today=date(2026, 10, 5))
    line = next(line for line in draft["lines"] if line["tariff_item"] == "TEST-ISLAND")
    assert Decimal(line["lal"]) == Decimal("3.15")  # 10 x 750 mL at 42%


@pytest.mark.parametrize(
    ("field", "theirs", "mine", "says"),
    [
        ("pack_volume_ml", "750", "500", "Pack size is now 750 mL (it was 700 mL)."),
        ("abv_fallback", "42.5", "45", "ABV fallback is now 42.5% (it was 40%)."),
        ("tariff_item", "", "TEST-ISLAND", "Tariff item override is now empty (it was TEST-HARBOUR)."),
        ("excise_category", "gin", "beer", "Product type is now Gin (it was empty)."),
    ],
)
def test_two_people_changing_the_same_value_is_said_and_saving_again_is_a_choice(gin, field, theirs, mine, says):
    page = gin["row"]()
    assert gin["save"](gin["row"](), **{field: theirs}).status_code == 200
    left = _setup(gin["row"]())
    refused = gin["save"](page, **{field: mine})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "changed_elsewhere")
    assert refused.get_json()["error"] == (
        f"This product's setup was changed while you had it open. {says} Nothing was saved."
    )
    assert refused.get_json()["now"] == {field: theirs}
    assert _setup(gin["row"]()) == left
    assert gin["save"]({**page, field: theirs}, **{field: mine}).status_code == 200
    assert gin["row"]()[field] == mine


@pytest.mark.parametrize(
    "change", [{"pack_volume_ml": "750"}, {"pack_volume_ml": ""}, {"pack_volume_ml": "700", "tariff_item": None}]
)
def test_a_page_from_before_this_check_cannot_replace_a_saved_value(gin, change):
    page = gin["row"]()
    body = {"profile_id": page["profile_id"], "output_id": page["output_id"], **change}
    refused = gin["client"].put(PRODUCTS_API, json=body)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "reload_needed")
    assert _setup(gin["row"]()) == _setup(page)


def _whole_form(page, **changes):
    """What the page sent before this check: all four values as it showed them, and not that it saw them."""
    shown = {field: page[field] for field in FIELDS}
    return {"profile_id": page["profile_id"], "output_id": page["output_id"], **shown, **changes}


@pytest.mark.parametrize("changes", [{}, {"pack_volume_ml": "750"}], ids=["nothing", "the-pack-size"])
def test_a_page_from_before_this_check_cannot_put_back_a_value_somebody_cleared(gin, changes):
    """Codex on !1077: the excise item was cleared on purpose, and an old page's save filled it in again."""
    page = gin["row"]()
    assert gin["save"](page, tariff_item="").status_code == 200
    refused = gin["client"].put(PRODUCTS_API, json=_whole_form(page, **changes))
    assert (refused.status_code, refused.get_json()["code"]) == (409, "reload_needed")
    assert _setup(gin["row"]()) == [None, "700", "40", None]


def test_a_page_from_before_this_check_can_still_set_up_a_product_with_no_setup(gin):
    gin["db"].query(AlcoholProductProfile).filter_by(org_id=gin["org"].id, output_id=gin["harbour"]).delete()
    gin["db"].commit()
    body = _whole_form(gin["row"](), excise_category="gin", pack_volume_ml="700")
    assert gin["client"].put(PRODUCTS_API, json=body).status_code == 200
    assert _setup(gin["row"]()) == ["gin", "700", None, None]
    assert gin["client"].put(PRODUCTS_API, json={**body, "abv_fallback": "40"}).status_code == 409, "saved since"


def test_a_product_set_up_by_somebody_else_meanwhile_is_not_replaced(gin):
    """Both people opened the page while it had no setup, so neither has a profile id to send."""
    gin["db"].query(AlcoholProductProfile).filter_by(org_id=gin["org"].id, output_id=gin["harbour"]).delete()
    gin["db"].commit()
    page = gin["row"]()
    assert page["profile_id"] is None and not page["configured"]
    assert gin["save"](page, excise_category="gin", pack_volume_ml="700").status_code == 200
    refused = gin["save"](page, excise_category="beer", pack_volume_ml="700")
    assert refused.status_code == 409
    assert "Product type is now Gin (it was empty)." in refused.get_json()["error"]
    assert _setup(gin["row"]()) == ["gin", "700", None, None]


@pytest.mark.parametrize("by_output", [False, True], ids=["by-profile", "by-output"])
def test_two_saves_at_the_same_moment_are_compared_one_after_the_other(gin, by_output):
    page = gin["row"]()
    mine = {**page, "profile_id": None} if by_output else page
    with SessionLocal() as other:  # a colleague part way through saving the same setup
        theirs = other.query(AlcoholProductProfile).filter_by(id=page["profile_id"]).with_for_update().one()
        saver, outcome = _in_thread(lambda _session: gin["save"](mine, pack_volume_ml="500").status_code)
        _until_blocked_or_done(saver)
        assert saver.is_alive()
        theirs.pack_volume_ml = Decimal("750")
        other.commit()
    saver.join(15)
    gin["db"].rollback()  # read what is saved now, not what this session read before
    assert outcome.get("value", outcome) == 409, outcome
    assert gin["row"]()["pack_volume_ml"] == "750"
