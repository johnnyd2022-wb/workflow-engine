"""The plan follows production as it happens, not when someone next opens the board (S2S-PLAN-REPLAN-LIVE)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from flask import g, request

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.lot_hold import LotHold
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.features.planning import live, replan, routes
from app.features.planning.batch_models import PlanningBatch, PlanningReplanEvent
from tests.features.planning import test_batches as fixtures

base_board_clients = fixtures.board_clients
demand_clients = fixtures.demand_clients
flask_app = fixtures.flask_app
TODAY = fixtures.TODAY


@pytest.fixture
def board_clients(db, base_board_clients):
    yield base_board_clients
    ids = [row[1] for row in base_board_clients]
    db.rollback()
    for table in ("cost_flows", "inventory_movements"):
        db.execute(live.text(f"DELETE FROM {table} WHERE org_id = ANY(:ids)"), {"ids": ids})
    for model in (LotHold, PlanningReplanEvent, PlanningBatch, EntityEvent, InventoryItem):
        db.query(model).filter(model.org_id.in_(ids)).delete(synchronize_session=False)
    db.commit()


def _plan(db, client, output, quantity=500):
    demand = fixtures.configure_http(db, client, output)
    assert client.post(f"/api/core/planner/demands/{demand['id']}/cancel", json={}).status_code == 200
    demand = client.post(
        "/api/core/planner/demands",
        json=fixtures.payload(output, quantity=str(quantity), due_date=(TODAY + timedelta(days=9)).isoformat()),
    ).get_json()
    assert client.post(f"/api/core/planner/demands/{demand['id']}/plan", json={}).status_code == 201
    return demand


def _finish_a_batch(db, client, org_id, output, quantity):
    process_id = db.query(PlanningBatch.process_id).filter(PlanningBatch.org_id == org_id).first()[0]
    execution = ExecutionRepository(db).create_execution(org_id, process_id, commit=False)
    db.commit()
    step = db.query(ExecutionStep).filter(ExecutionStep.execution_id == execution.id).one()
    made = {"id": str(output), "name": "Gin", "quantity": str(quantity), "unit": "bottles", "type": "final_product"}
    return client.post(
        f"/api/core/executions/{execution.id}/steps/{step.id}/complete",
        json={"actual_inputs": [], "actual_outputs": [made], "execution_data": {}},
    )


def _live(db, org_id):
    db.expire_all()
    return (
        db.query(PlanningBatch)
        .filter(PlanningBatch.org_id == org_id, PlanningBatch.status.in_(replan.UNSTARTED))
        .count()
    )


def _events(db, org_id):
    rows = db.query(PlanningReplanEvent).filter_by(org_id=org_id).order_by(PlanningReplanEvent.created_at).all()
    return [(row.kind, row.trigger) for row in rows]


def test_finishing_a_batch_and_holding_its_lot_change_the_plan_at_once(db, board_clients):
    client, org_id, output = board_clients[0]
    _plan(db, client, output)
    assert _live(db, org_id) == 2
    assert _finish_a_batch(db, client, org_id, output, 300).status_code == 200
    assert _live(db, org_id) == 1
    ((kind, trigger),) = _events(db, org_id)
    assert kind == "cancelled" and trigger in ("batch_ended", "step_finished")
    audit = db.query(AuditLog).filter_by(org_id=org_id, action="planning_batch_auto_cancelled").one()
    assert audit.meta_data["trigger"] == trigger and audit.user_id is not None

    lot = db.query(InventoryItem).filter_by(org_id=org_id, source_output_id=output).one()
    assert lot.quantity == Decimal(300)
    placed = live.UUID(str(lot.id))
    response = client.post(f"/api/core/inventory/{placed}/holds", json={"reason": "Cloudy"})
    assert response.status_code in (200, 201), response.get_json()
    assert _live(db, org_id) == 2
    assert _events(db, org_id)[-1] == ("added", "quality_hold")


def test_a_ready_date_moved_past_the_order_changes_the_plan(db, board_clients, flask_app):
    client, org_id, output = board_clients[0]
    _plan(db, client, output)
    _finish_a_batch(db, client, org_id, output, 300)
    lot = db.query(InventoryItem).filter_by(org_id=org_id, source_output_id=output).one()
    seen = []
    with flask_app.test_request_context():
        lot.extra_data = {**(lot.extra_data or {}), "note": "tasted"}
        db.flush()
        assert live.MARKS not in request.environ
        lot.extra_data = {**lot.extra_data, "ready_date_actual": {"date": "2099-01-01T00:00:00+00:00"}}
        db.flush()
        seen += live._marks()["seen"].values()
        db.rollback()
        assert live._marks()["seen"] == {}, "work that was undone sets nothing off"
        lot.expiry_date = TODAY + timedelta(days=400)
        db.flush()
        seen += live._marks()["seen"].values()
        db.rollback()
    assert seen == [{org_id: "lot_date"}] * 2


def test_a_business_with_nothing_planned_is_never_re_planned(db, board_clients, monkeypatch):
    client, org_id, output = board_clients[0]
    demand = _plan(db, client, output)
    client.post(f"/api/core/planner/demands/{demand['id']}/cancel", json={})
    calls = []
    monkeypatch.setattr(routes, "_replan", lambda why, db: calls.append(why))
    assert _finish_a_batch(db, client, org_id, output, 300).status_code == 200
    assert calls == []


def test_only_the_business_that_changed_is_re_planned(db, board_clients):
    client, org_id, output = board_clients[0]
    other, other_id, other_output = board_clients[1]
    _plan(db, client, output)
    _plan(db, other, other_output)
    _finish_a_batch(db, client, org_id, output, 300)
    assert _live(db, org_id) == 1 and _live(db, other_id) == 2
    assert _events(db, other_id) == []


def test_a_planner_problem_never_undoes_or_fails_the_finished_batch(db, board_clients, monkeypatch):
    client, org_id, output = board_clients[0]
    _plan(db, client, output)

    def broken(why, db):
        raise RuntimeError("planner is down")

    monkeypatch.setattr(routes, "_replan", broken)
    assert _finish_a_batch(db, client, org_id, output, 300).status_code == 200
    db.expire_all()
    assert db.query(InventoryItem).filter_by(org_id=org_id, source_output_id=output).one().quantity == Decimal(300)
    assert _live(db, org_id) == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_open_boards_are_told_only_when_the_plan_changed(db, board_clients, monkeypatch, enabled):
    import app.core.realtime as realtime
    import app.core.realtime.settings as settings

    client, org_id, output = board_clients[0]
    _plan(db, client, output)
    sent = []
    monkeypatch.setattr(realtime, "publish", lambda topic, kind, session=None: sent.append((topic, kind)))
    monkeypatch.setattr(settings, "realtime_settings", lambda: settings.RealtimeSettings(enabled, "x", "y"))
    _finish_a_batch(db, client, org_id, output, 300)
    assert sent == ([(f"org:{org_id}:planner", "planner.changed")] if enabled else [])
    _finish_a_batch(db, client, org_id, output, 1)  # changes nothing in the plan
    assert len(sent) == (1 if enabled else 0)


def test_only_people_of_the_business_who_see_production_hear_about_it(db, board_clients, monkeypatch):
    from app.core.db.models.user import User
    from app.core.security import access_policy

    _, org_id, _ = board_clients[0]
    _, other_id, _ = board_clients[1]
    user = db.query(User).filter_by(org_id=org_id).one()
    assert live.planner_topics(user, org_id) == [f"org:{org_id}:planner"]
    assert live.planner_topics(user, other_id) == [] == live.planner_topics(None, org_id)
    monkeypatch.setattr(access_policy, "has_permission", lambda user, name: name != "production.view")
    assert live.planner_topics(user, org_id) == []


def test_an_import_outside_a_request_sets_nothing_off(db, board_clients, monkeypatch):
    client, org_id, output = board_clients[0]
    _plan(db, client, output)
    _finish_a_batch(db, client, org_id, output, 300)
    lot = db.query(InventoryItem).filter_by(org_id=org_id, source_output_id=output).one()
    lot.expiry_date = TODAY + timedelta(days=400)
    calls = []
    monkeypatch.setattr(live, "_marks", lambda: calls.append(1))
    db.commit()
    assert calls == []


@pytest.fixture
def watch_hook(flask_app):
    """Run ``around(run, response)`` in place of the hook, where the app runs it."""
    hooks = flask_app.after_request_funcs[None]
    place = hooks.index(live.after_request)

    def watch(around):
        hooks[place] = lambda response: around(live.after_request, response)

    yield watch
    hooks[place] = live.after_request


@pytest.mark.parametrize("planned", [False, True])
def test_the_requests_own_session_is_left_as_it_was(db, board_clients, watch_hook, planned):
    """CI on !977: a rollback here expired what the request had loaded, for whatever ran next."""
    from sqlalchemy import inspect, select

    from app.core.db import db_session

    client, org_id, output = board_clients[0]
    demand = _plan(db, client, output)
    if not planned:
        client.post(f"/api/core/planner/demands/{demand['id']}/cancel", json={})
    after = []

    def around(run, response):
        user = db_session.merge(g.current_user, load=False)
        db_session.execute(select(1))
        transaction = db_session().get_transaction()
        result = run(response)
        after.append((inspect(user).expired, db_session().get_transaction() is transaction))
        return result

    watch_hook(around)
    assert _finish_a_batch(db, client, org_id, output, 300).status_code == 200
    assert after == [(False, True)]
    assert _live(db, org_id) == (1 if planned else 0)


def test_it_costs_no_query_unless_production_changed_and_one_when_nothing_is_planned(db, board_clients, watch_hook):
    from sqlalchemy import event

    client, org_id, output = board_clients[0]
    demand = _plan(db, client, output)
    client.post(f"/api/core/planner/demands/{demand['id']}/cancel", json={})
    ran, inside = [], []

    def count(_conn, _cursor, statement, *_):
        if inside:
            ran.append(statement)

    def around(run, response):
        inside.append(1)
        try:
            return run(response)
        finally:
            inside.clear()

    watch_hook(around)
    event.listen(db.get_bind(), "after_cursor_execute", count)
    try:
        assert client.get("/api/core/inventory").status_code == 200
        assert ran == []
        assert _finish_a_batch(db, client, org_id, output, 300).status_code == 200
        assert len(ran) == 1, ran
    finally:
        event.remove(db.get_bind(), "after_cursor_execute", count)


def test_what_one_request_changed_is_not_pinned_on_the_next(db, board_clients, flask_app):
    """CI on !977: ``g`` and the session can outlive a request; the marks may not."""
    client, org_id, output = board_clients[0]
    _plan(db, client, output)
    _finish_a_batch(db, client, org_id, output, 300)
    lot = db.query(InventoryItem).filter_by(org_id=org_id, source_output_id=output).one()
    with flask_app.app_context():
        with flask_app.test_request_context():
            lot.expiry_date = TODAY + timedelta(days=400)
            db.commit()
            assert live._marks()["committed"] == {org_id: "lot_date"}
        with flask_app.test_request_context():
            assert live._marks() == {"seen": {}, "committed": {}}
