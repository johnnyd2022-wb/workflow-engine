import logging
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.db import db_session
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process
from app.core.db.models.user import User
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.features.crm.services.crm_service import CRMService
from app.features.dashboard.routes.dashboard_routes import (
    _APP_TZ,
    _dashboard_build_action_board,
    _dashboard_build_compliance_summary,
    _dashboard_count_red_amber,
    _dashboard_module_workspace_summaries,
    _dashboard_open_action_item_dates,
    _dashboard_operations_summaries,
    _dashboard_parse_date_like,
    _dashboard_parse_due_date,
    _dashboard_priority_rank,
    _dashboard_series_from_date_counts,
    _dashboard_summarize_tasks,
    _dashboard_week_boundaries,
    _local_midnight,
)
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory


@pytest.fixture
def db():
    session = db_session()
    try:
        yield session
    finally:
        session.close()
        db_session.remove()


def test_dashboard_day_and_week_boundaries_are_tz_aware_local_midnight():
    """The 'today' / 'this week' widgets filter timestamptz columns. A naive local-midnight
    bound is read by Postgres as UTC midnight, which hid the current NZ day's rows until
    noon (test_ac12). Boundaries must be tz-aware and land on local midnight."""
    d = date(2026, 8, 29)
    start = _local_midnight(d)
    assert start.tzinfo is not None
    assert (start.year, start.month, start.day, start.hour, start.minute) == (2026, 8, 29, 0, 0)
    assert start.utcoffset() == _APP_TZ.utcoffset(start.replace(tzinfo=None))

    week_start, next_week_start, prev_week_start = _dashboard_week_boundaries(d)
    for b in (week_start, next_week_start, prev_week_start):
        assert b.tzinfo is not None and b.hour == 0 and b.minute == 0
    assert week_start.weekday() == 0  # Monday
    assert (next_week_start.date() - week_start.date()).days == 7
    assert (week_start.date() - prev_week_start.date()).days == 7


def test_dashboard_task_bucketing_due_today_and_overdue():
    today = date(2026, 5, 16)
    tasks = [
        {"id": "1", "title": "Overdue", "status": "pending", "due_date": "2026-05-14", "priority": "high"},
        {"id": "2", "title": "Today", "status": "in_progress", "due_date": "2026-05-16", "priority": "medium"},
        {"id": "3", "title": "Future", "status": "pending", "due_date": "2026-05-20", "priority": "low"},
        {"id": "4", "title": "Done", "status": "completed", "due_date": "2026-05-16", "priority": "high"},
    ]

    summary = _dashboard_summarize_tasks(
        tasks,
        today,
        week_start=date(2026, 5, 12),
        week_end_exclusive=date(2026, 5, 19),
    )

    assert summary["enabled"] is True
    assert summary["open_count"] == 3
    assert summary["due_today_count"] == 1
    assert summary["overdue_count"] == 1
    assert summary["due_this_week_count"] == 2
    assert [t["id"] for t in summary["top_tasks"]] == ["1", "2", "3"]


def test_dashboard_compliance_score_formula_v1():
    results = [
        SimpleNamespace(
            check_id="expired_materials",
            data={"expired_raw_materials": [{"id": "a"}], "impacted_items": [{"id": "i1"}, {"id": "i2"}, {"id": "i3"}]},
        ),
        SimpleNamespace(check_id="untracked_items", data={"untracked_items": [{"id": "u1"}, {"id": "u2"}]}),
        SimpleNamespace(
            check_id="output_expiry",
            data={"output_expiry_items": [{"severity": "red"}, {"severity": "red"}, {"severity": "amber"}]},
        ),
        SimpleNamespace(
            check_id="output_ready_date",
            data={"output_ready_date_items": [{"severity": "red"}, {"severity": "amber"}, {"severity": "amber"}]},
        ),
    ]
    system_status = {
        "mode": "health",
        "state": "critical",
        "signals": [
            {"has_issue": True, "in_active_use": True},
            {"has_issue": True, "in_active_use": False},
        ],
    }

    summary = _dashboard_build_compliance_summary(results, system_status)

    assert summary["score"] == 50
    assert summary["score_version"] == "v1"
    assert summary["state"] == "critical"
    assert summary["findings"]["expired_materials"]["count"] == 1
    assert summary["findings"]["expired_materials"]["impacted_count"] == 3
    assert summary["findings"]["active_use_risk_count"] == 1
    assert summary["top_drivers"][0]["key"] == "expired_materials"


def test_dashboard_action_board_excludes_stalled_batches():
    tasks_summary = {"overdue_count": 3}
    compliance = {
        "findings": {
            "expired_materials": {"count": 2},
            "untracked_items": {"count": 4},
            "output_expiry": {"red_count": 1, "amber_count": 2},
            "output_ready_date": {"red_count": 5, "amber_count": 0},
        }
    }

    board = _dashboard_build_action_board(tasks_summary, compliance)

    keys = [item["key"] for item in board["items"]]
    assert "stalled_executions" not in keys
    assert board["critical_actions_total"] == 10


@pytest.mark.parametrize(
    ("alert_area", "finding", "named"),
    [
        ("Sales", {"area": "Stock", "category": "Stock integrity"}, "Sales"),
        (None, {"area": "Customs", "category": "CCA licence dates"}, "Customs"),
        (None, {"category": "Food safety plan"}, "Food safety plan"),
        (None, None, "Compliance"),
    ],
)
def test_dashboard_names_a_dated_alert_as_notifications_does(alert_area, finding, named):
    alert = {"id": "any", "title": "Something due", "due_date": "2026-12-01", "area": alert_area}
    result = SimpleNamespace(check_id="any.future.module", data={"system_alerts": [alert], "system_finding": finding})
    (item,) = _dashboard_build_action_board({}, {}, check_results=[result], today=date(2026, 12, 2))["items"]
    assert item["workspace"] == named


def test_dashboard_action_board_routes_compliant_evidence_to_its_own_workspace():
    board = _dashboard_build_action_board(
        {},
        {"findings": {}},
        {"available": True, "state": "attention", "attention_count": 2},
    )

    item = next(item for item in board["items"] if item["key"] == "compliant_evidence")
    assert item["href"] == "/compliant"
    assert item["workspace"] == "Compliance"
    assert item["count"] == 2


def test_dashboard_projects_module_workspace_summaries_without_check_id_branches():
    summaries = _dashboard_module_workspace_summaries(
        [
            SimpleNamespace(
                check_id="any.future.module",
                data={
                    "workspace_summary": {
                        "workspace": "compliant",
                        "module_name": "NP3",
                        "href": "/compliant/nz-alcohol/food-safety",
                        "action_label": "Open NP3",
                        "score": 11,
                        "current_controls": 4,
                        "total_controls": 38,
                        "evidence_ready": 4,
                        "needs_attention": 34,
                        "overdue": 2,
                    }
                },
            )
        ],
        "compliant",
    )

    assert summaries == [
        {
            "module_name": "NP3",
            "href": "/compliant/nz-alcohol/food-safety",
            "action_label": "Open NP3",
            "score": 11,
            "current_controls": 4,
            "total_controls": 38,
            "evidence_ready": 4,
            "needs_attention": 34,
            "overdue": 2,
        }
    ]


def test_dashboard_operations_summary_org_isolated(db):
    from sqlalchemy import event

    org_repo = OrganisationRepository(db)
    process_repo = ProcessRepository(db)
    execution_repo = ExecutionRepository(db)

    org_a = org_repo.create_org("Dashboard Org A")
    org_b = org_repo.create_org("Dashboard Org B")
    process_a = process_repo.create_process(org_id=org_a.id, name="Proc A", description="", is_draft=False)
    process_b = process_repo.create_process(org_id=org_b.id, name="Proc B", description="", is_draft=False)
    today = date(2026, 1, 19)
    day_start = _local_midnight(today)
    org_a_id, org_b_id = org_a.id, org_b.id

    try:
        ex_active = execution_repo.create_execution(org_id=org_a.id, process_id=process_a.id)
        ex_active.status = ExecutionStatus.IN_PROGRESS
        ex_active.started_at = day_start - timedelta(days=3)

        ex_completed = execution_repo.create_execution(org_id=org_a.id, process_id=process_a.id)
        ex_completed.status = ExecutionStatus.COMPLETED
        ex_completed.completed_at = day_start + timedelta(hours=1)
        ex_completed.started_at = day_start

        ex_previous = execution_repo.create_execution(org_id=org_a.id, process_id=process_a.id)
        ex_previous.status = ExecutionStatus.COMPLETED
        ex_previous.completed_at = day_start - timedelta(days=2)
        ex_previous.started_at = day_start - timedelta(days=2)

        ex_failed = execution_repo.create_execution(org_id=org_a.id, process_id=process_a.id)
        ex_failed.status = ExecutionStatus.FAILED
        ex_failed.updated_at = day_start + timedelta(hours=2)

        ex_other_org = execution_repo.create_execution(org_id=org_b.id, process_id=process_b.id)
        ex_other_org.status = ExecutionStatus.COMPLETED
        ex_other_org.completed_at = day_start + timedelta(hours=1)

        db.commit()

        statements = []

        def record_statement(_conn, _cursor, statement, *_args):
            statements.append(statement)

        connection = db.connection()
        event.listen(connection, "before_cursor_execute", record_statement)
        try:
            day_a, week_a = _dashboard_operations_summaries(org_a_id, db, day_start, today)
            day_b, week_b = _dashboard_operations_summaries(org_b_id, db, day_start, today)
        finally:
            event.remove(connection, "before_cursor_execute", record_statement)

        assert len(statements) == 2
        assert day_a == {"active_executions": 1, "completed_today": 1, "failed_or_cancelled_today": 1}
        assert week_a == {
            "window": "week_to_date",
            "active_executions": 1,
            "started_this_week": 1,
            "completed_this_week": 1,
            "failed_or_cancelled_this_week": 1,
            "stalled_active_over_48h": 1,
            "completed_last_week": 1,
            "completed_vs_last_week_pct": 0.0,
        }
        assert day_b == {"active_executions": 0, "completed_today": 1, "failed_or_cancelled_today": 0}
        assert week_b["completed_last_week"] == 0
    finally:
        db.query(Execution).filter(Execution.org_id.in_([org_a.id, org_b.id])).delete(synchronize_session=False)
        db.query(Process).filter(Process.org_id.in_([org_a.id, org_b.id])).delete(synchronize_session=False)
        db.query(Organisation).filter(Organisation.id.in_([org_a.id, org_b.id])).delete(synchronize_session=False)
        db.commit()


@pytest.mark.parametrize("raw", ["not-a-date", "2026-13-45", 12345, ""])
def test_dashboard_parse_due_date_returns_none_for_unparseable_input(raw):
    assert _dashboard_parse_due_date(raw) is None


def test_dashboard_parse_due_date_returns_none_for_missing_input():
    assert _dashboard_parse_due_date(None) is None


def test_dashboard_parse_due_date_parses_iso_prefix():
    assert _dashboard_parse_due_date("2026-05-16T10:00:00Z") == date(2026, 5, 16)


def test_dashboard_parse_date_like_returns_none_for_none_input():
    assert _dashboard_parse_date_like(None) is None


@pytest.mark.parametrize("raw", ["not-a-date", "2026-13-45", [1, 2, 3]])
def test_dashboard_parse_date_like_returns_none_for_unparseable_input(raw):
    assert _dashboard_parse_date_like(raw) is None


def test_dashboard_parse_date_like_passes_through_date_instance():
    assert _dashboard_parse_date_like(date(2026, 5, 16)) == date(2026, 5, 16)


def test_dashboard_series_from_date_counts_defaults_to_today_for_empty_input():
    today_iso = date.today().isoformat()

    series = _dashboard_series_from_date_counts({})

    assert series["start"] == today_iso
    assert series["end"] == today_iso
    assert series["points"] == [{"date": today_iso, "value": 0}]


def test_dashboard_series_from_date_counts_infers_bounds_from_day_counts():
    day_counts = {date(2026, 6, 3): 2, date(2026, 6, 1): 1}

    series = _dashboard_series_from_date_counts(day_counts)

    assert series["start"] == "2026-06-01"
    assert series["end"] == "2026-06-03"
    assert [p["value"] for p in series["points"]] == [1, 1, 3]


def test_dashboard_series_from_date_counts_non_cumulative_reports_daily_values():
    day_counts = {date(2026, 6, 1): 3, date(2026, 6, 3): 2}

    series = _dashboard_series_from_date_counts(day_counts, cumulative=False)

    assert [p["value"] for p in series["points"]] == [3, 0, 2]


def test_dashboard_series_from_date_counts_clamps_end_before_start():
    series = _dashboard_series_from_date_counts({}, start_day=date(2026, 6, 5), end_day=date(2026, 6, 1))

    assert series["start"] == "2026-06-05"
    assert series["end"] == "2026-06-05"
    assert series["points"] == [{"date": "2026-06-05", "value": 0}]


@pytest.mark.parametrize(
    "priority,expected_rank",
    [("high", 0), ("Medium", 1), ("low", 2), ("urgent", 3), (None, 3), ("", 3)],
)
def test_dashboard_priority_rank(priority, expected_rank):
    assert _dashboard_priority_rank(priority) == expected_rank


def test_dashboard_count_red_amber_skips_non_dict_items():
    red, amber = _dashboard_count_red_amber(
        ["not-a-dict", {"severity": "red"}, None, {"severity": "amber"}, {"severity": "amber"}]
    )

    assert red == 1
    assert amber == 2


def test_dashboard_open_action_item_dates_skips_non_dict_items():
    today = date(2026, 5, 16)
    check_results = [
        SimpleNamespace(
            check_id="expired_materials",
            data={"expired_raw_materials": ["not-a-dict", {"expiry_date": "2026-05-01"}]},
        ),
        SimpleNamespace(
            check_id="untracked_items",
            data={"untracked_items": [123, {"created_at": "2026-05-02"}]},
        ),
        SimpleNamespace(
            check_id="output_expiry",
            data={
                "output_expiry_items": [
                    None,
                    {"severity": "red", "detected_at": "2026-05-03"},
                    {"severity": "amber", "detected_at": "2026-05-09"},
                ]
            },
        ),
    ]
    open_tasks = [
        "not-a-dict",
        {"status": "pending", "due_date": "2026-05-10"},
        {"status": "completed", "due_date": "2026-05-11"},
    ]

    dates = _dashboard_open_action_item_dates(check_results, open_tasks, today)

    assert sorted(dates) == [date(2026, 5, 1), date(2026, 5, 2), date(2026, 5, 3), date(2026, 5, 10)]


@pytest.fixture
def flask_app():
    """A real app instance, built during fixture setup (not inside a test body) so
    create_app()'s unconditional root-logger handler replacement runs before pytest's
    caplog handler attaches — see the identical fixture/comment in test_executions.py."""
    from app.api.app_factory import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    return app


def _authed_dashboard_client(flask_app, db, org_id):
    email = f"user_{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org_id,
        email=email,
        password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
        is_active=True,
    )
    db.commit()

    client = flask_app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    login_resp = client.post("/auth/login", json={"email": email, "password": DEFAULT_TEST_PASSWORD})
    assert login_resp.status_code == 200, login_resp.data
    return client


def test_dashboard_summary_crm_failure_is_caught_and_logged_not_propagated(db, flask_app, monkeypatch, caplog):
    """AC5: a raising CRMService must not take the whole dashboard summary down with it —
    the route's `except Exception: logger.exception(...)` block (app/core/backend/backend.py
    around line 4766) is only reachable through the route itself, not a standalone helper,
    so this has to be a route-level test rather than a direct call to a `_dashboard_*` fn."""
    org = OrganisationFactory()
    db.commit()
    client = _authed_dashboard_client(flask_app, db, org.id)

    def _raise(self, org_id):
        raise RuntimeError("simulated CRM outage")

    monkeypatch.setattr(CRMService, "get_dashboard_overview", _raise)

    try:
        with caplog.at_level(logging.ERROR):
            resp = client.get("/api/core/dashboard/summary")

        assert resp.status_code == 200, resp.data
        body = resp.get_json()

        assert body["sales"] == {
            "enabled": False,
            "current_month_revenue": 0.0,
            "outstanding_receivables": 0.0,
            "revenue_vs_last_month_pct": None,
            "baseline_target_mtd": None,
            "baseline_variance_mtd": None,
            "baseline_attainment_pct": None,
        }
        assert body["tasks"]["enabled"] is False
        assert body["tasks"]["open_count"] == 0

        failures = [r for r in caplog.records if "Failed to assemble CRM summary" in r.getMessage()]
        assert failures, f"CRM failure was not logged: {[r.getMessage() for r in caplog.records]}"
    finally:
        db.query(AuditLog).filter(AuditLog.org_id == org.id).delete(synchronize_session=False)
        db.query(User).filter(User.org_id == org.id).delete(synchronize_session=False)
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_dashboard_summary_baseline_target_value_error_falls_back_to_null(db, flask_app, monkeypatch):
    """AC13's baseline math wraps `float(baseline_target)` in a `except (TypeError,
    ValueError): baseline_target = None` (backend.py ~4755-4756) -- a non-numeric
    configured baseline must degrade to null fields, not 500 the whole route."""
    org = OrganisationFactory()
    db.commit()
    client = _authed_dashboard_client(flask_app, db, org.id)

    def _fake_overview(self, org_id):
        return {
            "open_tasks": [],
            "current_month_revenue": 500.0,
            "outstanding_receivables": 0.0,
            "revenue_vs_last_month_pct": None,
        }

    def _fake_traceability_config(self, org_id):
        return {"revenue_baseline_target_mtd": "not-a-number"}

    def _fake_daily_sales(self, org_id, start, end):
        return []

    monkeypatch.setattr(CRMService, "get_dashboard_overview", _fake_overview)
    monkeypatch.setattr(CRMService, "get_traceability_config", _fake_traceability_config)
    monkeypatch.setattr(CRMService, "daily_sales_for_period", _fake_daily_sales)

    try:
        resp = client.get("/api/core/dashboard/summary")

        assert resp.status_code == 200, resp.data
        sales = resp.get_json()["sales"]
        assert sales["enabled"] is True
        assert sales["current_month_revenue"] == 500.0
        assert sales["baseline_target_mtd"] is None
        assert sales["baseline_variance_mtd"] is None
        assert sales["baseline_attainment_pct"] is None
    finally:
        db.query(AuditLog).filter(AuditLog.org_id == org.id).delete(synchronize_session=False)
        db.query(User).filter(User.org_id == org.id).delete(synchronize_session=False)
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_dashboard_summary_baseline_target_variance_and_attainment_computed(db, flask_app, monkeypatch):
    """The success path of the same baseline block (backend.py ~4750-4754): a valid,
    positive numeric baseline must produce a computed variance and attainment percentage,
    not just survive the failure modes covered by the ValueError test above."""
    org = OrganisationFactory()
    db.commit()
    client = _authed_dashboard_client(flask_app, db, org.id)

    def _fake_overview(self, org_id):
        return {
            "open_tasks": [],
            "current_month_revenue": 750.0,
            "outstanding_receivables": 0.0,
            "revenue_vs_last_month_pct": None,
        }

    def _fake_traceability_config(self, org_id):
        return {"revenue_baseline_target_mtd": "500"}

    def _fake_daily_sales(self, org_id, start, end):
        return []

    monkeypatch.setattr(CRMService, "get_dashboard_overview", _fake_overview)
    monkeypatch.setattr(CRMService, "get_traceability_config", _fake_traceability_config)
    monkeypatch.setattr(CRMService, "daily_sales_for_period", _fake_daily_sales)

    try:
        resp = client.get("/api/core/dashboard/summary")

        assert resp.status_code == 200, resp.data
        sales = resp.get_json()["sales"]
        assert sales["baseline_target_mtd"] == 500.0
        assert sales["baseline_variance_mtd"] == 250.0
        assert sales["baseline_attainment_pct"] == 150.0
    finally:
        db.query(AuditLog).filter(AuditLog.org_id == org.id).delete(synchronize_session=False)
        db.query(User).filter(User.org_id == org.id).delete(synchronize_session=False)
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_dashboard_summary_route_skips_non_dict_task_and_revenue_rows(db, flask_app, monkeypatch):
    """The route's own tasks-due and revenue-day loops (backend.py ~4804, ~4823) guard
    against a non-dict row from CRMService the same way `_dashboard_open_action_item_dates`
    does -- only reachable with CRM enabled returning malformed rows, hence route-level."""
    org = OrganisationFactory()
    db.commit()
    client = _authed_dashboard_client(flask_app, db, org.id)
    today = date.today()

    def _fake_overview(self, org_id):
        return {
            "open_tasks": [
                "not-a-dict",
                {
                    "id": "t1",
                    "title": "Valid task",
                    "status": "pending",
                    "due_date": today.isoformat(),
                    "priority": "high",
                },
            ],
            "current_month_revenue": 100.0,
            "outstanding_receivables": 10.0,
            "revenue_vs_last_month_pct": None,
        }

    def _fake_traceability_config(self, org_id):
        return {}

    def _fake_daily_sales(self, org_id, start, end):
        return [
            "not-a-dict",
            {"day": "not-a-date", "total": 999},
            {"day": today.isoformat(), "total": 50},
        ]

    monkeypatch.setattr(CRMService, "get_dashboard_overview", _fake_overview)
    monkeypatch.setattr(CRMService, "get_traceability_config", _fake_traceability_config)
    monkeypatch.setattr(CRMService, "daily_sales_for_period", _fake_daily_sales)

    try:
        resp = client.get("/api/core/dashboard/summary")

        assert resp.status_code == 200, resp.data
        body = resp.get_json()
        assert body["tasks"]["enabled"] is True
        assert body["tasks"]["open_count"] == 1
        assert body["sales"]["current_month_revenue"] == 100.0
    finally:
        db.query(AuditLog).filter(AuditLog.org_id == org.id).delete(synchronize_session=False)
        db.query(User).filter(User.org_id == org.id).delete(synchronize_session=False)
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


@pytest.mark.parametrize("role_name", ["PRODUCTION", "COMPLIANCE"])
def test_dashboard_carve_does_not_read_sales_without_permission(db, flask_app, monkeypatch, role_name):
    from app.core.db.models.user import UserRole
    from app.features.dashboard.routes import dashboard_routes

    org = OrganisationFactory()
    db.commit()
    client = _authed_dashboard_client(flask_app, db, org.id)
    user = db.query(User).filter(User.org_id == org.id).one()
    user.role = getattr(UserRole, role_name)
    db.commit()
    calls = []

    def forbidden_overview(self, org_id):
        calls.append(org_id)
        return {"current_month_revenue": 999.0}

    monkeypatch.setattr(dashboard_routes, "config", SimpleNamespace(crm_enabled=True, compliant_enabled=True))
    monkeypatch.setattr(CRMService, "get_dashboard_overview", forbidden_overview)
    try:
        response = client.get("/api/core/dashboard/summary")
        assert response.status_code == 200
        assert calls == []
        assert response.get_json()["sales"]["enabled"] is False
    finally:
        db.query(AuditLog).filter(AuditLog.org_id == org.id).delete(synchronize_session=False)
        db.query(User).filter(User.org_id == org.id).delete(synchronize_session=False)
        db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        db.commit()


def test_dashboard_carve_does_not_query_compliance_without_permission(monkeypatch):
    from flask import Flask, g

    from app.core.db.models.user import UserRole
    from app.features.dashboard.routes import dashboard_routes

    class ForbiddenSession:
        def query(self, *args, **kwargs):
            pytest.fail("No compliance query is allowed for a sales-only user")

    monkeypatch.setattr(dashboard_routes, "config", SimpleNamespace(compliant_enabled=True))
    with Flask(__name__).test_request_context():
        g.current_user = SimpleNamespace(role=UserRole.SALES)
        result = dashboard_routes._dashboard_compliant_workspace_summary(uuid4(), ForbiddenSession())
    assert result["available"] is False
    assert result["modules"] == []


# ── Overall compliance: the mean of every score the summary carries, state of the worst ──


def _production(score, state, drivers=()):
    return {"score": score, "state": state, "top_drivers": [{"label": label, "penalty": p} for label, p in drivers]}


def _module(name, score, *, needs_attention=0, overdue=0, milestone=None):
    return {
        "module_name": name,
        "href": "/compliant/nz-alcohol/food-safety",
        "score": score,
        "current_controls": 36,
        "total_controls": 46,
        "needs_attention": needs_attention,
        "overdue": overdue,
        "milestone": milestone,
    }


def test_overall_compliance_with_no_modules_is_the_production_score():
    from app.features.dashboard.routes.dashboard_routes import _dashboard_overall_compliance

    overall = _dashboard_overall_compliance(_production(69, "critical", [("Expired materials", 31)]), {"modules": []})

    assert (overall["score"], overall["state"]) == (69, "critical")
    assert overall["components"] == [
        {
            "key": "production",
            "label": "Production checks",
            "score": 69,
            "state": "critical",
            "href": "/core",
            "detail": "Expired materials −31",
        }
    ]


def test_overall_compliance_is_the_equal_mean_of_production_and_each_module():
    from app.features.dashboard.routes.dashboard_routes import _dashboard_overall_compliance

    overall = _dashboard_overall_compliance(
        _production(90, "healthy"),
        {"modules": [_module("NP3", 60, needs_attention=10), _module("Customs", 45, needs_attention=3)]},
    )

    assert overall["score"] == 65  # (90 + 60 + 45) / 3
    assert [c["score"] for c in overall["components"]] == [90, 60, 45]
    assert [c["label"] for c in overall["components"]] == ["Production checks", "NP3", "Customs"]
    assert overall["components"][0]["detail"] == "No findings"


@pytest.mark.parametrize(
    "production_state,module,expected",
    [
        ("healthy", _module("NP3", 100), "healthy"),
        ("healthy", _module("NP3", 80, needs_attention=4), "degraded"),
        ("degraded", _module("NP3", 100), "degraded"),
        ("healthy", _module("NP3", 80, needs_attention=4, overdue=1), "critical"),
        ("critical", _module("NP3", 100), "critical"),
        # A production state nobody has computed yet does not drag down, or stand in for, a module's.
        ("unknown", _module("NP3", 100), "healthy"),
    ],
)
def test_overall_compliance_state_is_the_worst_of_its_parts(production_state, module, expected):
    from app.features.dashboard.routes.dashboard_routes import _dashboard_overall_compliance

    overall = _dashboard_overall_compliance(_production(100, production_state), {"modules": [module]})
    assert overall["state"] == expected


def test_overall_compliance_is_unknown_when_nothing_has_a_state():
    from app.features.dashboard.routes.dashboard_routes import _dashboard_overall_compliance

    assert _dashboard_overall_compliance(_production(100, "unknown"), {"modules": []})["state"] == "unknown"
    assert _dashboard_overall_compliance(_production(100, "unknown"), None)["state"] == "unknown"


def test_a_module_part_keeps_its_evidence_count_and_next_verification_on_screen():
    """Plan 2.2: the next verification is always on the dashboard."""
    from app.features.dashboard.routes.dashboard_routes import _dashboard_overall_compliance

    milestone = {"label": "Next verification", "date": "2026-11-18", "overdue": True}
    part = _dashboard_overall_compliance(
        _production(100, "healthy"),
        {"modules": [_module("NP3", 78, needs_attention=10, overdue=2, milestone=milestone)]},
    )["components"][1]

    assert part["detail"] == "36 of 46 evidence controls current, 2 overdue · Next verification: 18 Nov 2026 (overdue)"
    assert part["href"] == "/compliant/nz-alcohol/food-safety"
