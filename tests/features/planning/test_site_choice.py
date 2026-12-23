"""S2S 7.3h: a batch is planned at a site that has the paperwork to make it."""

from datetime import timedelta

import pytest

from app.core.db import site_entitlement
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.food_registration import FoodRegistration, FoodRegistrationSite
from app.features.planning import batch_service, start_service
from tests.features.planning import test_batches as fixtures

demand_world = fixtures.demand_world
base_demand_world = fixtures.base_demand_world
TODAY = fixtures.TODAY


@pytest.fixture
def world(db, demand_world, monkeypatch):
    """A business on the NZ alcohol module with a main site and two more, none with any paperwork."""
    monkeypatch.setattr(type(site_entitlement.config), "multi_site_enabled", True)
    org_id, _, demand = fixtures.configured(db, demand_world)
    db.query(Organisation).filter(Organisation.id == org_id).one().multiple_sites_enabled = True
    FeatureSubscriptionRepository(db).grant(org_id, "multi_site")
    sites = {}
    for name, default in (("Main", True), ("Cromwell", False), ("Alexandra", False)):
        sites[name] = Site(org_id=org_id, name=name, is_default=default)
        db.add(sites[name])
    db.add(ComplianceProfile(org_id=org_id, enabled=True, industry_module="nz_alcohol", settings={}))
    db.flush()
    return org_id, demand, sites


def register(db, org_id, site, *, until=None, activity="manufacturing"):
    row = FoodRegistration(
        org_id=org_id,
        reference=f"NP3-{site.name}",
        name=site.name,
        programme="np3",
        registered_on=TODAY - timedelta(days=30),
        registered_as="existing",
        valid_until=until,
        evidence_reference="MPI letter",
    )
    db.add(row)
    db.flush()
    db.add(
        FoodRegistrationSite(
            org_id=org_id, registration_id=row.id, site_id=site.id, activity=activity, evidence_reference="MPI letter"
        )
    )
    db.flush()


def licence(db, org_id, site, *, kind="lma", until=None):
    row = CustomsLicence(
        org_id=org_id,
        number=f"CCA-{site.name}-{kind}",
        name=site.name,
        kind=kind,
        legal_entity_reference="NZBN 1",
        valid_from=TODAY - timedelta(days=30),
        evidence_reference="Customs letter",
    )
    db.add(row)
    db.flush()
    db.add(
        CustomsCoverage(
            org_id=org_id,
            licence_id=row.id,
            site_id=site.id,
            valid_from=TODAY - timedelta(days=30),
            valid_until=until,
            evidence_reference="Site plan",
        )
    )
    db.flush()


def plan(db, org_id, demand, **body):
    rows, created = batch_service.plan_demand(db, org_id, demand.id, body or {"choose_site": True}, today=TODAY)
    assert created
    return rows


def test_the_main_site_is_used_when_it_can_make_it(db, world):
    org_id, demand, sites = world
    for site in sites.values():
        register(db, org_id, site)
    rows = plan(db, org_id, demand)
    assert {row.site_id for row in rows} == {sites["Main"].id}
    assert rows[0].snapshot["site_reason"] is None


def test_the_first_other_site_with_a_registration_is_chosen_and_says_why(db, world):
    org_id, demand, sites = world
    register(db, org_id, sites["Main"], activity="storage")
    register(db, org_id, sites["Alexandra"], until=TODAY - timedelta(days=1))
    register(db, org_id, sites["Cromwell"])
    rows = plan(db, org_id, demand)
    assert {row.site_id for row in rows} == {sites["Cromwell"].id}
    assert rows[0].snapshot["site_name"] == "Cromwell"
    assert (
        rows[0]
        .snapshot["site_reason"]
        .startswith("Planned at Cromwell. No food registration covers manufacturing at Main on ")
    )
    again, created = batch_service.plan_demand(db, org_id, demand.id, {"choose_site": True}, today=TODAY)
    assert not created and [row.id for row in again] == [row.id for row in rows]


def test_a_picked_site_that_cannot_make_it_is_refused_only_while_another_can(db, world):
    org_id, demand, sites = world
    register(db, org_id, sites["Cromwell"])
    for body in ({"site_id": str(sites["Alexandra"].id)}, {}):  # nothing sent means the main site
        with pytest.raises(batch_service.PlanningConflictError, match="Or plan it at Cromwell, which can make it"):
            batch_service.plan_demand(db, org_id, demand.id, body, today=TODAY)
    rows = plan(db, org_id, demand, site_id=str(sites["Cromwell"].id))
    assert rows[0].site_id == sites["Cromwell"].id


@pytest.mark.parametrize("picked", [True, False])
def test_with_no_site_able_it_is_still_planned_and_says_what_is_missing(db, world, picked):
    org_id, demand, sites = world
    where = sites["Alexandra"] if picked else sites["Main"]
    rows = plan(db, org_id, demand, **({"site_id": str(where.id)} if picked else {"choose_site": True}))
    assert rows[0].site_id == where.id
    assert (
        rows[0]
        .snapshot["site_reason"]
        .startswith(
            f"When this was planned, no site had everything it needs. No food registration covers manufacturing at "
            f"{where.name} on "
        )
    )


def test_an_alcohol_product_goes_where_the_customs_manufacturing_licence_is(db, world, demand_world):
    org_id, demand, sites = world
    for site in sites.values():
        register(db, org_id, site)
    licence(db, org_id, sites["Main"], kind="oss")  # storage isn't manufacturing
    licence(db, org_id, sites["Alexandra"], until=TODAY - timedelta(days=1))
    licence(db, org_id, sites["Cromwell"])
    db.add(
        AlcoholProductProfile(
            org_id=org_id,
            output_id=demand.source_output_id,
            inventory_name="Gin",
            product_type="spirits",
            abv_percent=40,
        )
    )
    db.flush()
    rows = plan(db, org_id, demand)
    assert rows[0].site_id == sites["Cromwell"].id
    assert "No Customs manufacturing licence covers Main on " in rows[0].snapshot["site_reason"]
    # It guides the plan; it doesn't add a rule to starting.
    rows[0].site_id = sites["Main"].id
    assert not [r for r in start_service.evaluate_start(db, org_id, rows[0]).blockers if "Customs" in r]


@pytest.mark.parametrize("profile, licensed", [(False, True), (True, False)])
def test_customs_is_not_asked_about_other_products_or_an_unused_register(db, world, profile, licensed):
    org_id, demand, sites = world
    for site in sites.values():
        register(db, org_id, site)
    if licensed:
        licence(db, org_id, sites["Cromwell"])
    if profile:
        db.add(
            AlcoholProductProfile(
                org_id=org_id,
                output_id=demand.source_output_id,
                inventory_name="Gin",
                product_type="spirits",
                abv_percent=40,
            )
        )
        db.flush()
    (row, *_) = plan(db, org_id, demand)
    assert row.site_id == sites["Main"].id and row.snapshot["site_reason"] is None


def test_a_site_the_business_cannot_work_at_is_never_chosen(db, world, demand_world):
    org_id, demand, sites = world
    register(db, org_id, sites["Cromwell"])
    sites["Cromwell"].is_active = False
    stranger = Site(org_id=demand_world[1], name="Aardvark", is_default=True)
    db.add(stranger)
    db.flush()
    register(db, demand_world[1], stranger)
    assert plan(db, org_id, demand)[0].site_id == sites["Main"].id


def test_without_the_sites_plan_nothing_changes(db, world, monkeypatch):
    org_id, demand, sites = world
    register(db, org_id, sites["Cromwell"])
    monkeypatch.setattr(type(site_entitlement.config), "multi_site_enabled", False)
    rows = plan(db, org_id, demand, site_id=None)
    assert rows[0].site_id == sites["Main"].id and rows[0].snapshot["site_reason"] is None


def test_choosing_and_picking_together_is_refused(db, world):
    org_id, demand, sites = world
    for body in ({"choose_site": True, "site_id": str(sites["Main"].id)}, {"choose_site": "yes"}):
        with pytest.raises(ValueError, match="Pick a site, or let the planner choose one"):
            batch_service.plan_demand(db, org_id, demand.id, body, today=TODAY)
