"""S2S 7.3h: a site closed for a day, for a verification visit or a stocktake."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.db import SessionLocal
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.site import Site
from app.core.db.models.step import Step
from app.core.security.access_policy import requirement_for
from app.features.planning import batch_service, capacity_service, placement, start_service
from app.features.planning.batch_models import PlanningBatch, PlanningReplanEvent
from app.features.planning.capacity_models import PlanningCapacitySetting
from app.features.planning.replan import replan
from tests.features.planning import test_batches as fixtures
from tests.features.planning import test_capacity_start_replan as still

demand_world = fixtures.demand_world
base_demand_world = fixtures.base_demand_world
demand_clients = fixtures.demand_clients
board_clients = fixtures.board_clients
flask_app = fixtures.flask_app
TODAY = fixtures.TODAY


def visit():
    """Read when used, not at load: ``TODAY`` moves on if the run crosses midnight."""
    return TODAY + timedelta(days=4)


def close(db, org_id, site, day=None, reason="Verification visit"):
    return capacity_service.save_closed_day(
        db, org_id, site.id, {"day": (day or visit()).isoformat(), "reason": reason}, today=TODAY
    )


def _batch(db, world, due=6, *, resources=False, quantity=250, reference="ORDER"):
    """One hour of work, then a two-day wait: due in six days, it would start in four."""
    org_id, output_id, site = still._setup(db, world)
    if not resources:
        db.query(PlanningCapacitySetting).filter_by(org_id=org_id).delete()
    demand = still._demand(db, org_id, output_id, quantity, due, reference)
    return org_id, site, demand


@pytest.mark.parametrize("resources", [False, True])
def test_a_new_batch_is_planned_around_a_closed_day(db, demand_world, resources):
    org_id, site, demand = _batch(db, demand_world, resources=resources)
    close(db, org_id, site)
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    assert row.proposed_start_date == visit() - timedelta(days=1)


def test_closing_a_day_moves_the_batch_and_says_why(db, demand_world):
    org_id, site, demand = _batch(db, demand_world)
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    assert row.proposed_start_date == visit()
    close(db, org_id, site)
    (event,) = replan(db, org_id, today=TODAY, trigger="site_day_changed")
    assert row.proposed_start_date == event.to_date == visit() - timedelta(days=1)
    assert event.reason == f"The site is closed on {visit().day} {visit():%b} (Verification visit)"
    assert replan(db, org_id, today=TODAY, trigger="again") == []

    close(db, org_id, site, reason=None)
    assert replan(db, org_id, today=TODAY, trigger="site_day_changed") == [], "opening it moves nothing back"
    assert placement.site_capacity(db, org_id, site.id) is None


def test_waiting_time_runs_through_a_closed_day(db, demand_world):
    org_id, site, demand = _batch(db, demand_world)
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    close(db, org_id, site, visit() + timedelta(days=1))
    assert replan(db, org_id, today=TODAY, trigger="t") == [] and row.proposed_start_date == visit()


def test_when_every_day_before_is_closed_it_goes_after_and_says_so(db, demand_world):
    org_id, site, demand = _batch(db, demand_world, due=2)
    close(db, org_id, site, TODAY, "Stocktake")
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    assert row.proposed_start_date == TODAY + timedelta(days=1)
    assert row.snapshot["timing_reason"].startswith("The site is closed before then (Stocktake); ready ")
    assert row.snapshot["timing_reason"].endswith("(late)")


def test_a_pinned_batch_stays_and_cannot_start_on_the_closed_day(db, demand_world):
    org_id, site, demand = _batch(db, demand_world, due=2)
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    row.pinned = True
    close(db, org_id, site, TODAY, "Stocktake")
    assert replan(db, org_id, today=TODAY, trigger="t") == [] and row.proposed_start_date == TODAY
    said = f"The site is closed on {TODAY.day} {TODAY:%b} (Stocktake)"
    assert said in start_service.evaluate_start(db, org_id, row).blockers
    close(db, org_id, site, TODAY, None)
    assert said not in start_service.evaluate_start(db, org_id, row).blockers


def test_only_the_closed_site_is_affected(db, demand_world):
    org_id, _site, demand = _batch(db, demand_world)
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    org = db.get(capacity_service.Organisation, org_id)
    org.multiple_sites_enabled = True
    other = Site(org_id=org_id, name="Bond store")
    db.add(other)
    db.flush()
    close(db, org_id, other)
    assert replan(db, org_id, today=TODAY, trigger="t") == [] and row.proposed_start_date == visit()


def test_the_capacity_review_shows_the_closed_day_with_its_reason(db, demand_world):
    org_id, site, demand = _batch(db, demand_world, resources=True)
    ((row,), _) = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    close(db, org_id, site)
    (day,) = capacity_service.review(db, org_id, visit(), visit())["days"]
    assert (day["overloaded"], day["capacity_minutes"], day["calendar_closed"]) == (True, 0, True)
    assert day["site_closed_reason"] == "Verification visit" and row.proposed_start_date == visit()


@pytest.mark.parametrize(
    "data",
    [
        {"day": "2020-01-01", "reason": "Past"},
        {"day": "9999-12-31", "reason": "Far"},
        {"day": "14 January", "reason": "Words"},
        {"day": None, "reason": "None"},
        {"day": visit().isoformat(), "reason": "  "},
        {"day": visit().isoformat(), "reason": "x" * 101},
        {"day": visit().isoformat(), "reason": "a\x00b"},
        {"day": visit().isoformat(), "reason": 5},
        {"day": visit().isoformat()},
        {"day": visit().isoformat(), "reason": "x", "site": "y"},
        [],
    ],
)
def test_a_day_that_cannot_be_closed_is_refused_and_saves_nothing(db, demand_world, data):
    org_id, site, _demand = _batch(db, demand_world)
    with pytest.raises(ValueError):
        capacity_service.save_closed_day(db, org_id, site.id, data, today=TODAY)
    assert db.query(PlanningCapacitySetting).filter_by(org_id=org_id).count() == 0


# --- saving, over HTTP and at the same time ---------------------------------------------------


@pytest.fixture
def shop(db, board_clients):
    client, org_id, output = board_clients[0]
    site = Site(org_id=org_id, name="Main", is_default=True)
    db.add(site)
    db.commit()
    yield client, org_id, site.id, output
    db.rollback()
    for model in (PlanningReplanEvent, PlanningBatch, PlanningCapacitySetting, Site):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()


def _resources(db, org_id, name="Still", revision=0):
    step = db.query(Step).filter(Step.org_id == org_id).first()
    group = str(uuid4())
    return {
        "groups": [{"id": group, "name": name, "minutes_per_day": 60}],
        "assignments": [{"step_id": str(step.id), "group_id": group}],
        "expected_revision": revision,
    }


def test_the_route_saves_audits_and_is_only_for_people_who_record_production(db, demand_clients, shop):
    client, org_id, site_id, _output = shop
    path = f"/api/core/planner/capacity/sites/{site_id}/closed-days"
    body = {"day": visit().isoformat(), "reason": " Stocktake "}
    assert requirement_for("planning.save_closed_day", "POST") == "production.record"
    assert demand_clients[2][0].post(path, json=body).status_code == 403
    assert demand_clients[1][0].post(path, json=body).status_code == 400
    assert db.query(PlanningCapacitySetting).filter_by(site_id=site_id).count() == 0

    saved = client.post(path, json=body)
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["setting"]["closed_days"] == [{"day": visit().isoformat(), "reason": "Stocktake"}]
    opened = client.post(path, json={**body, "reason": None})
    assert opened.get_json()["setting"]["closed_days"] == []
    logged = db.query(AuditLog).filter(AuditLog.org_id == org_id, AuditLog.action.like("planning_site_day_%"))
    assert sorted(row.action for row in logged) == ["planning_site_day_closed", "planning_site_day_opened"]


def test_nothing_is_closed_until_somebody_says_so(db, shop):
    client, org_id, site_id, _output = shop
    client.post(f"/api/core/planner/capacity/sites/{site_id}", json=_resources(db, org_id))
    row = db.query(PlanningCapacitySetting).filter_by(org_id=org_id).one()
    assert capacity_service.closed_days(row) == {}


def test_saving_resources_and_closing_days_never_undo_each_other(db, shop):
    """Two people with the same page open, each on what they loaded before the other saved."""
    _client, org_id, site_id, _output = shop
    site = db.get(Site, site_id)
    first = capacity_service.save_setting(db, org_id, site_id, _resources(db, org_id))
    revision = first.revision
    db.commit()
    other = SessionLocal()
    try:
        mine = db.query(PlanningCapacitySetting).filter_by(org_id=org_id).one()
        theirs = other.query(PlanningCapacitySetting).filter_by(org_id=org_id).one()
        assert mine.config == theirs.config and "closed_days" not in mine.config
        other.commit()

        close(db, org_id, site, visit(), "Verification visit")
        db.commit()
        close(other, org_id, site, visit() + timedelta(days=7), "Stocktake")  # their copy is out of date
        other.commit()
        # Resources saved from a form opened before either: accepted, and both days are still closed.
        capacity_service.save_setting(db, org_id, site_id, _resources(db, org_id, "Big still", revision))
        db.commit()
        close(other, org_id, site, visit() + timedelta(days=9), "Repairs")  # and the new resources stay
        other.commit()
    finally:
        other.rollback()
        other.close()
    db.expire_all()
    config = db.query(PlanningCapacitySetting).filter_by(org_id=org_id).one().config
    assert [row["reason"] for row in config["closed_days"]] == ["Verification visit", "Stocktake", "Repairs"]
    assert [row["name"] for row in config["groups"]] == ["Big still"] and len(config["assignments"]) == 1


def test_closing_a_day_over_http_moves_batches_at_once(db, shop):
    client, org_id, site_id, output = shop
    fixtures.configure_http(db, client, output)
    demand = client.post(
        "/api/core/planner/demands",
        json=fixtures.payload(output, quantity="250", due_date=(TODAY + timedelta(days=6)).isoformat()),
    ).get_json()
    (batch,) = client.post(f"/api/core/planner/demands/{demand['id']}/plan", json={}).get_json()["batches"]
    day = batch["proposed_start_date"]
    response = client.post(
        f"/api/core/planner/capacity/sites/{site_id}/closed-days", json={"day": day, "reason": "Stocktake"}
    )
    assert response.status_code == 200 and response.get_json()["moved"] == 1
    db.expire_all()
    assert db.query(PlanningBatch).filter_by(org_id=org_id).one().proposed_start_date.isoformat() != day


@pytest.mark.parametrize("past, future", [(366, 0), (12, 365), (0, 366)])
def test_closure_limit_counts_today_and_future_only(db, demand_world, past, future):
    org_id, site, _ = _batch(db, demand_world, resources=True)
    row = db.query(PlanningCapacitySetting).filter_by(org_id=org_id, site_id=site.id).one()
    history = {TODAY - timedelta(days=i + 1): "Past" for i in range(past)}
    upcoming = {TODAY + timedelta(days=i + 1): "Future" for i in range(future)}
    row.config = {
        **row.config,
        "closed_days": [{"day": day.isoformat(), "reason": reason} for day, reason in (history | upcoming).items()],
    }
    db.flush()
    if future == 366:
        with pytest.raises(ValueError, match="Close at most 366 days"):
            close(db, org_id, site, TODAY)
        tomorrow = TODAY + timedelta(days=1)
        close(db, org_id, site, tomorrow, None)
        del upcoming[tomorrow]
    close(db, org_id, site, TODAY, "Closed")
    assert capacity_service.closed_days(row) == history | upcoming | {TODAY: "Closed"}
    if len(upcoming) == 365:
        with pytest.raises(ValueError, match="Close at most 366 days"):
            close(db, org_id, site, TODAY + timedelta(days=400))
    close(db, org_id, site, TODAY, None)
    assert capacity_service.closed_days(row) == history | upcoming
