"""CCA authority decisions use trusted tenant records, not client premises flags."""

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.compliant.modules.nz_alcohol import premises
from app.features.compliant.platform.stock_movements import evaluate_stock_movement, movement_requirements
from tests.test_customs_premises import coverage_data, licence_data, world  # noqa: F401


@pytest.fixture
def movement(db, world):  # noqa: F811
    orgs, sites, extra, _ = world
    db.add(ComplianceProfile(org_id=orgs[0].id, enabled=True, industry_module="nz_alcohol"))
    # The lot's product, by identity (NAMEID-EXCISE): its snapshot carries the output id.
    gin = uuid4()
    db.add(AlcoholProductProfile(org_id=orgs[0].id, inventory_name="Gin", output_id=gin, product_type="spirits"))
    first = premises.add_licence(db, orgs[0].id, licence_data())
    second = premises.add_licence(db, orgs[0].id, licence_data(number="CCA-456"))
    premises.add_coverage(db, orgs[0].id, coverage_data(first, sites[0]))
    premises.add_coverage(db, orgs[0].id, coverage_data(second, extra))
    db.flush()
    context = SimpleNamespace(
        operation="dispatch",
        source_site_id=sites[0].id,
        destination_site_id=extra.id,
        source_location_id=None,
        destination_location_id=None,
        source_item_id=uuid4(),
        product_name="Gin",
        inventory_type="FINAL_PRODUCT",
        quantity=Decimal("12"),
        unit="bottles",
        occurred_on=date(2026, 9, 29),
        carrier="Carrier A",
        consignment_reference="CN-123",
        approval={"authority": "same_legal_entity", "evidence_reference": "Registered entity comparison"},
        transfer_id=uuid4(),
        receipt_id=None,
        actor_id=uuid4(),
        source_snapshot={"source_output_id": str(gin)},
        dispatch_evidence=None,
    )
    return orgs[0].id, context, first, second


def test_same_entity_transfer_records_immutable_evidence(db, movement):
    org, context, source, destination = movement
    decision = evaluate_stock_movement(db, org, context)
    assert decision.allowed
    snapshot = json.loads(decision.evidence)
    assert snapshot["source_licence"]["id"] == str(source.id)
    assert snapshot["destination_licence"]["id"] == str(destination.id)
    context.approval["evidence_reference"] = "Changed afterwards"
    assert json.loads(decision.evidence)["authority"]["evidence_reference"] != "Changed afterwards"
    assert snapshot["binding"]["transfer_id"] == str(context.transfer_id)


def test_destination_oss_requires_prior_approval_even_same_entity(db, movement):
    org, context, _, destination = movement
    destination.kind = "oss"
    db.flush()
    assert not evaluate_stock_movement(db, org, context).allowed
    context.approval = {
        "authority": "prior_customs_approval",
        "reference": "NZCS-249",
        "approved_on": "2026-09-28",
        "evidence_reference": "Approval PDF",
    }
    assert evaluate_stock_movement(db, org, context).allowed
    context.approval["approved_on"] = "2026-09-30"
    assert not evaluate_stock_movement(db, org, context).allowed


@pytest.mark.parametrize(
    "change",
    [
        {"quantity": Decimal("NaN")},
        {"quantity": 0},
        {"quantity": -1},
        {"carrier": ""},
        {"consignment_reference": None},
        {"source_snapshot": {}},  # unclassified stock: a lot with no product output (NAMEID-EXCISE)
        {"source_snapshot": {"source_output_id": str(uuid4())}},  # an output with no Customs profile
        {"occurred_on": "2026-09-29"},
        {"operation": "loss"},
        {"destination_location_id": uuid4()},
        {"approval": {"authority": "same_legal_entity", "evidence_reference": ""}},
        {"approval": {"authority": "same_legal_entity", "evidence_reference": "X", "org_id": "forged"}},
        {"approval": {"authority": "further_manufacture", "evidence_reference": "Unsupported claim"}},
    ],
)
def test_unknown_or_unaccounted_movements_are_blocked(db, movement, change):
    org, context, _, _ = movement
    for key, value in change.items():
        setattr(context, key, value)
    assert not evaluate_stock_movement(db, org, context).allowed


def test_registered_entity_and_licence_dates_are_checked(db, movement):
    org, context, _, destination = movement
    destination.legal_entity_reference = "Different entity"
    db.flush()
    assert not evaluate_stock_movement(db, org, context).allowed
    destination.legal_entity_reference = "NZBN-123"
    context.occurred_on = date(2025, 12, 31)
    assert not evaluate_stock_movement(db, org, context).allowed


def test_receipt_binds_original_dispatch_and_current_coverage(db, movement):
    org, context, _, _ = movement
    dispatch = evaluate_stock_movement(db, org, context)
    context.operation = "receipt"
    context.receipt_id = uuid4()
    context.dispatch_evidence = json.loads(dispatch.evidence)
    context.quantity = Decimal("6")
    assert evaluate_stock_movement(db, org, context).allowed
    context.quantity = Decimal("13")
    assert not evaluate_stock_movement(db, org, context).allowed
    context.quantity = Decimal("6")
    context.source_item_id = uuid4()
    assert not evaluate_stock_movement(db, org, context).allowed


def test_missing_dispatch_proof_cannot_authorise_receipt(db, movement):
    org, context, _, _ = movement
    context.operation = "receipt"
    for bad in (None, "not-json", [], {"policy": "fake"}):
        context.dispatch_evidence = bad
        assert not evaluate_stock_movement(db, org, context).allowed


def test_receipt_date_cannot_precede_dispatch(db, movement):
    org, context, _, _ = movement
    context.dispatch_evidence = evaluate_stock_movement(db, org, context).evidence
    context.operation = "receipt"
    context.occurred_on = date(2026, 9, 28)
    assert not evaluate_stock_movement(db, org, context).allowed


def test_no_module_is_unrestricted_but_unknown_configured_module_is_closed(db, world):  # noqa: F811
    orgs, _, _, _ = world
    assert evaluate_stock_movement(db, orgs[0].id, None).allowed
    db.add(ComplianceProfile(org_id=orgs[0].id, enabled=True, industry_module="unsupported"))
    db.flush()
    assert not evaluate_stock_movement(db, orgs[0].id, None).allowed


def test_product_matching_is_by_the_lots_output_never_its_name(db, movement):
    org, context, _, _ = movement
    context.product_name = "Renamed gin"  # a rename changes nothing: the lot's output is the same
    assert evaluate_stock_movement(db, org, context).allowed
    # Another product sharing the name is another output: it doesn't make this one ambiguous.
    db.add(AlcoholProductProfile(org_id=org, inventory_name="gin", output_id=uuid4(), product_type="spirits"))
    db.flush()
    context.product_name = "gin"
    assert evaluate_stock_movement(db, org, context).allowed
    # A lot whose output has no profile, or a lot with no output, is never matched by its name.
    context.source_snapshot = {"source_output_id": str(uuid4())}
    assert not evaluate_stock_movement(db, org, context).allowed
    context.source_snapshot = {}
    assert not evaluate_stock_movement(db, org, context).allowed


def test_requirements_are_module_owned_and_fresh_per_request(db, movement):
    org, _, _, _ = movement
    first = movement_requirements(db, org)
    assert first["authority_permission"] == "compliance.manage"
    assert {field["name"] for field in first["fields"]} == {
        "authority",
        "destination_activity",
        "reference",
        "approved_on",
        "evidence_reference",
        "measured_abv_percent",
        "measurement_method",
        "measured_on",
        "measurement_reference",
        "volume_reference",
    }
    next(field for field in first["fields"] if field["name"] == "authority")["options"].clear()
    fresh = movement_requirements(db, org)
    assert len(next(field for field in fresh["fields"] if field["name"] == "authority")["options"]) == 5


@pytest.mark.parametrize(
    ("authority", "activity", "source_kind", "destination_kind", "allowed"),
    [
        ("further_manufacture", "manufacturing", "lma", "lma", True),
        ("further_manufacture", "manufacturing", "oss", "lma", True),
        ("further_manufacture", "storage", "lma", "lma", False),
        ("further_manufacture", "manufacturing", "lma", "export", False),
        ("further_manufacture", "manufacturing", "lma", "oss", False),  # off-site storage always needs approval
        ("further_manufacture", "manufacturing", "export", "lma", False),
        ("duty_free_or_export", "selling", "lma", "duty_free", True),
        ("duty_free_or_export", "storage", "oss", "export", True),
        ("duty_free_or_export", "storage", "lma", "lma", False),
        ("duty_free_or_export", "storage", "lma", "oss", False),
        ("duty_free_or_export", "storage", "duty_free", "export", False),
    ],
)
def test_the_moves_customs_allows_without_approval(
    db, movement, authority, activity, source_kind, destination_kind, allowed
):
    """Between different legal entities, so the same-entity authority can't be what allows it."""
    org, context, source, destination = movement
    source.kind, destination.kind, destination.legal_entity_reference = source_kind, destination_kind, "Other entity"
    db.flush()
    context.approval = {"authority": authority, "destination_activity": activity, "evidence_reference": "Order 7"}
    decision = evaluate_stock_movement(db, org, context)
    assert decision.allowed is allowed, decision.reason
    if allowed:
        assert json.loads(decision.evidence)["authority"]["authority"] == authority
