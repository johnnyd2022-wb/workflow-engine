"""A credited sale whose goods left, or may have, isn't in the excise totals until it takes stock. The entry says so
(CRM-MATCH-CREDITED-SALE)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.db.models.site import Site
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.credited_sale_answer import CreditedSaleAnswer
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import GIN, world  # noqa: F401
from tests.test_excise_per_cca import two_ccas  # noqa: F401

SEPTEMBER, OCTOBER = date(2026, 9, 1), date(2026, 10, 1)
SOLD, TODAY = date(2026, 9, 10), date(2026, 11, 5)


@pytest.fixture
def credited(world):
    """``credited(units)``: a September sale of 12 gin credited for ``units`` before it took stock; 50 in stock."""
    db, org = world["db"], world["org"]
    mapping = ProductMapping(
        org_id=org.id,
        biz_e_product_name=GIN,
        biz_e_source_output_id=output_for(db, org.id, GIN),
        xero_description_pattern="House gin",
        match_type="exact",
    )
    db.add(mapping)
    db.flush()

    def make(units, number="INV-CREDITED", contact=None):
        invoice = XeroInvoice(
            org_id=org.id,
            xero_invoice_id=f"inv-{uuid4()}",
            xero_tenant_id="t",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number=number,
            date=SOLD,
            contact_id=contact.id if contact else None,
        )
        db.add(invoice)
        db.flush()
        db.add(
            XeroInvoiceLineItem(
                org_id=org.id,
                invoice_id=invoice.id,
                xero_line_item_id="l1",
                description="House gin",
                quantity=Decimal(12),
            )
        )
        if units:
            note = XeroCreditNote(
                org_id=org.id,
                xero_credit_note_id=f"cn-{uuid4()}",
                xero_tenant_id="t",
                status="AUTHORISED",
                date=SOLD,
                total=Decimal(1),
                allocated_invoice_ids=[invoice.xero_invoice_id],
            )
            db.add(note)
            db.flush()
            db.add(
                XeroCreditNoteLine(
                    org_id=org.id,
                    credit_note_id=note.id,
                    line_key="c1",
                    quantity=Decimal(units),
                    units_per_line=1,
                    product_mapping_id=mapping.id,
                )
            )
        db.commit()
        return invoice

    yield make
    db.rollback()
    for model in (CreditedSaleAnswer, XeroCreditNoteLine, XeroCreditNote, XeroInvoiceLineItem):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture(autouse=True)
def _mappings_go_last(world):
    yield
    world["db"].rollback()
    world["db"].query(ProductMapping).filter(ProductMapping.org_id == world["org"].id).delete()
    world["db"].commit()


def _draft(world, start, **licence):
    return excise.draft(world["db"], world["org"].id, start, "monthly", today=TODAY, **licence)


def _lodge(world, start, **licence):
    record = excise.lodge(world["db"], world["org"].id, start, "monthly", TODAY, None, None, today=TODAY, **licence)
    world["db"].commit()
    return record


def _match(world):
    SalesTraceabilityService(world["db"]).reconcile_org(world["org"].id)
    world["db"].commit()


def _answer(world, invoice, went_out):
    SalesTraceabilityService(world["db"]).answer_credited(
        world["org"].id, invoice.xero_invoice_id, "l1", went_out=went_out, user_id=None
    )
    world["db"].commit()


def _waiting(draft):
    return [(w["reference"], w["product"], w["units"], w["credited"]) for w in draft["credited_waiting"]]


@pytest.mark.parametrize("units", [12, 5])
def test_the_months_entry_names_the_sale_until_it_is_answered(world, credited, units):
    world["lot"]("VAT", 50)
    invoice = credited(units)
    _match(world)
    d = _draft(world, SEPTEMBER)
    assert d["lines"] == [] and d["total_duty"] == "0"
    (waiting,) = _waiting(d)
    assert (waiting[0], waiting[2:]) == ("INV-CREDITED", ("12", str(units))) and "gin" in waiting[1].lower()
    assert _draft(world, OCTOBER)["credited_waiting"] == []

    _answer(world, invoice, went_out=True)
    d = _draft(world, SEPTEMBER)
    assert (d["credited_waiting"], d["lines"][0]["units"]) == ([], "12")
    _answer(world, invoice, went_out=False)
    d = _draft(world, SEPTEMBER)
    assert (d["credited_waiting"], [line["units"] for line in d["lines"]]) == ([], ["7"] if units == 5 else [])


def test_lodging_is_allowed_and_an_answer_after_it_goes_on_the_next_entry_once(world, credited):
    lot = world["lot"]("VAT", 50)
    invoice = credited(12)
    _match(world)
    record = _lodge(world, SEPTEMBER)
    assert [w["reference"] for w in record.snapshot["credited_waiting"]] == ["INV-CREDITED"]
    assert [w[0] for w in _waiting(_draft(world, SEPTEMBER))] == ["INV-CREDITED"]
    assert _draft(world, OCTOBER)["adjustments"] == []

    _answer(world, invoice, went_out=True)
    lodged = _draft(world, SEPTEMBER)
    assert (lodged["status"], lodged["lines"], lodged["credited_waiting"]) == ("lodged", [], [])
    (late,) = _draft(world, OCTOBER)["adjustments"]
    assert (late["reference"], late["quantity"], late["item_id"]) == ("INV-CREDITED", "12", str(lot.id))
    assert late["belongs_to"] == "2026-09-01" and late["lal"] == "3.696"
    _lodge(world, OCTOBER)
    assert _draft(world, date(2026, 11, 1))["adjustments"] == []


def test_a_sale_with_no_credit_and_no_stock_is_not_named(world, credited):
    credited(0)
    _match(world)
    assert _draft(world, SEPTEMBER)["credited_waiting"] == []


def test_a_sale_to_another_cca_is_not_named_because_no_duty_is_owed_on_it(world, credited):
    from app.features.compliant.modules.nz_alcohol.cca_transfers import CcaDestination

    db, org = world["db"], world["org"]
    shop = XeroContact(org_id=org.id, xero_contact_id=f"c-{uuid4()}", xero_tenant_id="t", name="Duty free")
    db.add(shop)
    db.flush()
    db.add(
        CcaDestination(
            org_id=org.id, contact_id=shop.id, name="Duty free", cca_code="CCA-9", address="1 Quay St", kind="duty_free"
        )
    )
    db.commit()
    try:
        credited(12, "INV-BOND", contact=shop)
        credited(12, "INV-SHOP")
        assert [w[0] for w in _waiting(_draft(world, SEPTEMBER))] == ["INV-SHOP"]
    finally:
        db.query(CcaDestination).filter_by(org_id=org.id).delete()
        db.query(XeroInvoice).filter_by(org_id=org.id).update({"contact_id": None})
        db.query(XeroContact).filter_by(org_id=org.id).delete()
        db.commit()


def test_every_licence_shows_it_and_only_the_one_it_left_carries_it(two_ccas, credited):
    """Which licence it left isn't known until it takes stock."""
    world, licences = two_ccas, (two_ccas["lma"].id, two_ccas["oss"].id)
    invoice = credited(12)
    for licence in licences:
        assert [w[0] for w in _waiting(_draft(world, SEPTEMBER, licence_id=licence))] == ["INV-CREDITED"]
        _lodge(world, SEPTEMBER, licence_id=licence)
    _answer(world, invoice, went_out=True)
    # Both sites hold the gin, so it waits for its site, and neither entry stops naming it or carries it yet.
    for licence in licences:
        waiting = _draft(world, SEPTEMBER, licence_id=licence)["credited_waiting"]
        assert [(w["reference"], w["went_out"]) for w in waiting] == [("INV-CREDITED", "12")]
        assert _draft(world, OCTOBER, licence_id=licence)["adjustments"] == []
    main = world["db"].query(Site).filter_by(org_id=world["org"].id, is_default=True).one()
    lines = [{"line_key": "l1", "site_id": str(main.id)}]
    body = {"invoice_id": invoice.xero_invoice_id, "lines": lines}
    assert world["client"].post("/api/crm/matching/sites", json=body).status_code == 200
    carried = [[a["quantity"] for a in _draft(world, OCTOBER, licence_id=x)["adjustments"]] for x in licences]
    assert carried == [["12"], []]
    assert [_draft(world, SEPTEMBER, licence_id=x)["credited_waiting"] for x in licences] == [[], []]
    assert world["db"].query(ExciseLodgement).filter_by(org_id=world["org"].id).count() == 2


def _state(world, start=SEPTEMBER):
    return [(w["reference"], w["went_out"]) for w in _draft(world, start)["credited_waiting"]]


@pytest.mark.parametrize(("units", "went_out", "gone"), [(12, True, "12"), (5, True, "12"), (5, False, "7")])
def test_goods_that_went_out_with_nothing_in_stock_stay_named_until_a_batch_is_matched(
    world, credited, units, went_out, gone
):
    invoice = credited(units)
    _match(world)
    assert _state(world) == [("INV-CREDITED", None)]
    _answer(world, invoice, went_out)
    assert _state(world) == [("INV-CREDITED", gone)]
    _lodge(world, SEPTEMBER)
    assert _state(world) == [("INV-CREDITED", gone)]

    world["lot"]("VAT", 50)
    _match(world)
    assert _state(world) == []
    assert [a["quantity"] for a in _draft(world, OCTOBER)["adjustments"]] == [gone]


def test_goods_that_went_out_stay_named_until_somebody_picks_the_batch(world, credited):
    lot = world["lot"]("VAT", 50)
    config = {"matching_strategy": "manual", "manual_review_days": 7, "strict_mapping": True}
    assert world["client"].put("/api/crm/traceability-config", json=config).status_code == 200
    invoice = credited(12)
    _answer(world, invoice, went_out=True)
    assert _state(world) == [("INV-CREDITED", "12")]
    picks = [{"inventory_item_id": str(lot.id), "quantity": "12"}]
    body = {"invoice_id": invoice.xero_invoice_id, "line_key": "l1", "picks": picks}
    assert world["client"].post("/api/crm/matching/assign", json=body).status_code == 200
    assert _state(world) == []
    assert _draft(world, SEPTEMBER)["lines"][0]["units"] == "12"


def test_a_sale_none_of_which_went_out_is_not_named_even_with_nothing_in_stock(world, credited):
    _answer(world, credited(12), went_out=False)
    assert _state(world) == []


def test_a_product_excise_does_not_know_is_named_without_saying_duty_is_owed(world, credited):
    """Sold normally, a tonic or gift box is "Not set up as an excise product", with no duty worked out."""
    db, org = world["db"], world["org"]
    lot, invoice = world["lot"]("BOX", 50), credited(12)
    profile = db.query(AlcoholProductProfile).filter_by(org_id=org.id).one()
    assert _draft(world, SEPTEMBER)["credited_waiting"][0]["reason"] is None

    # Set up, but with a strength Customs charges no duty on, and no tariff item typed.
    profile.abv_percent, profile.customs_product_code = Decimal("0.5"), None
    db.commit()
    assert _draft(world, SEPTEMBER)["credited_waiting"][0]["reason"] == "Not dutiable at 0.5% ABV"

    db.delete(profile)
    db.commit()
    d = _draft(world, SEPTEMBER)
    assert d["credited_waiting"][0]["reason"] == "Not set up as an excise product"
    assert d["problems"] == [] and d["entry"]["complete"]  # a warning: it doesn't stop the entry

    # The same product once it takes stock: the entry's own words for it, and no duty.
    _answer(world, invoice, went_out=True)
    d = _draft(world, SEPTEMBER)
    assert lot.id and (d["credited_waiting"], d["lines"], d["total_duty"]) == ([], [], "0")
    assert [p["reason"] for p in d["problems"]] == ["Not set up as an excise product"]


def test_the_reminder_to_lodge_mentions_it(world, credited):
    from types import SimpleNamespace

    invoice = credited(12)
    profile = SimpleNamespace(settings={"excise_tracking_from": "2026-09-01"}, created_at=None)
    said = excise.reminder(world["db"], world["org"].id, profile, today=date(2026, 10, 5))
    assert "1 credited sale isn't in it: say whether the goods went out first." in said["description"]
    _answer(world, invoice, went_out=True)
    said = excise.reminder(world["db"], world["org"].id, profile, today=date(2026, 10, 5))
    assert "1 credited sale went out with no batch matched, so it isn't in it: match it first." in said["description"]
    assert "say whether" not in said["description"]


def test_a_waiting_sale_of_a_product_marked_not_alcohol_says_so(world, credited):
    from app.features.compliant.modules.nz_alcohol import not_alcohol

    db, org = world["db"], world["org"]
    db.query(AlcoholProductProfile).filter_by(org_id=org.id).delete()
    not_alcohol.mark(db, org.id, output_for(db, org.id, GIN), None)
    db.commit()
    credited(12)
    (waiting,) = _draft(world, SEPTEMBER)["credited_waiting"]
    assert waiting["reason"] == "Marked as not alcohol"
