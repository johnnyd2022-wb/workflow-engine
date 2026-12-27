"""Fast unit-test coverage for process-design (`.agents/specs/process-design.md`).

Before this file, process/step CRUD (backend.py:1201-1694), the wizard helpers
(backend.py:139-424), and the create-wizard pages (backend.py:855-1022) had ZERO
fast unit-test coverage — only the e2e Playwright suites
(`tests/e2e/test_process_steps_flow.py`, `test_process_wizard_flow.py`,
`test_process_docs_flow.py`, all written earlier in this same review) touched this
code, and pytest-cov can't see a separately-started dev server process. This file is
the fast-feedback-layer gap fill: validation/error branches on process/step CRUD,
reorder, and process-docs MIME detection, exercised through Flask's test client
in-process rather than a browser against a live server.

Happy-path CRUD and org-isolation of process CRUD are already covered by
test_executions.py / test_corechecks.py / test_multi_tenant_isolation.py (see
.agents/test-map.md row 9) and by the e2e suites above — this file does not
re-duplicate those; it targets the specific 400/404/409 branches pytest-cov flagged
as unreached.
"""

from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process
from app.core.db.models.process_version import ProcessVersion
from app.core.db.models.step import Step
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory

PASSWORD = DEFAULT_TEST_PASSWORD


def _make_logged_in_client(db, role):
    org = OrganisationFactory()
    db.commit()
    org_id = org.id

    email = f"user_{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org_id,
        email=email,
        password_hash=AuthService.hash_password(PASSWORD),
        role=role,
        is_active=True,
    )
    db.commit()

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    with flask_app.app_context():
        client = flask_app.test_client()
        client.environ_base["wsgi.url_scheme"] = "https"
        client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        login_resp = client.post("/auth/login", json={"email": email, "password": PASSWORD})
        assert login_resp.status_code == 200, login_resp.data
        yield client

    db.rollback()
    # Tests in this file create processes/steps/versions under this org (process CRUD
    # is exactly what's under test) — process_versions.org_id has no ON DELETE CASCADE
    # from organisations, so those rows must go before the org, or the FK blocks it.
    process_ids = [p.id for p in db.query(Process.id).filter(Process.org_id == org_id).all()]
    if process_ids:
        db.query(Step).filter(Step.process_id.in_(process_ids)).delete(synchronize_session=False)
        db.query(ProcessVersion).filter(ProcessVersion.process_id.in_(process_ids)).delete(synchronize_session=False)
        db.query(Process).filter(Process.id.in_(process_ids)).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def authed_client(db):
    """A single org + MEMBER user, logged into a real Flask test client.

    Mirrors tests/test_reconciliation_routes.py / tests/test_org_routes.py: process
    and step CRUD/reorder require only @requires_auth (no role gate — see spec's
    "Users & permissions" section), so a MEMBER is sufficient here. delete_process is
    the one exception (ADMIN-gated, review/process-design 2026-08-03) — use
    `admin_client` for that.
    """
    from app.core.db.models.user import UserRole

    yield from _make_logged_in_client(db, UserRole.MEMBER)


@pytest.fixture
def admin_client(db):
    """Same as `authed_client` but ADMIN role — required for delete_process only."""
    from app.core.db.models.user import UserRole

    yield from _make_logged_in_client(db, UserRole.ADMIN)


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


def _create_process(client, name=None, **extra) -> dict:
    payload = {"name": name or f"Test Process {uuid4().hex[:8]}", **extra}
    resp = client.post("/api/core/processes", json=payload)
    assert resp.status_code == 201, resp.data
    return resp.get_json()


def _add_step(client, process_id, step_number, name, **extra):
    payload = {"step_number": step_number, "name": name, **extra}
    return client.post(f"/api/core/processes/{process_id}/steps", json=payload)


def _get_process(client, process_id) -> dict:
    resp = client.get(f"/api/core/processes/{process_id}")
    assert resp.status_code == 200, resp.data
    return resp.get_json()


def _reorder(client, process_id, orders):
    return client.post(f"/api/core/processes/{process_id}/steps/reorder", json={"orders": orders})


# --------------------------------------------------------------------------------------
# AC2: create_process
# --------------------------------------------------------------------------------------


def test_ac2_create_process_requires_name(authed_client):
    resp = authed_client.post("/api/core/processes", json={"description": "no name given"})
    assert resp.status_code == 400
    assert "name" in resp.get_json()["error"].lower()


def test_ac2_create_process_rejects_invalid_category(authed_client):
    resp = authed_client.post("/api/core/processes", json={"name": "Bad Category", "category": "not-a-category"})
    assert resp.status_code == 400
    assert "category" in resp.get_json()["error"].lower()


def test_ac2_create_process_success_returns_expected_fields(authed_client):
    resp = authed_client.post(
        "/api/core/processes",
        json={"name": "Mix Batch", "description": "mixing SOP", "category": "manufacturing", "is_draft": True},
    )
    assert resp.status_code == 201, resp.data
    body = resp.get_json()
    assert body["name"] == "Mix Batch"
    assert body["description"] == "mixing SOP"
    assert body["category"] == "manufacturing"
    assert body["is_draft"] is True
    assert body["id"]
    assert body["created_at"]


# --------------------------------------------------------------------------------------
# AC3: update_process
# --------------------------------------------------------------------------------------


def test_ac3_update_process_not_found_is_404(authed_client):
    resp = authed_client.put(f"/api/core/processes/{uuid4()}", json={"name": "New Name"})
    assert resp.status_code == 404


def test_ac3_update_process_rejects_invalid_uuid(authed_client):
    resp = authed_client.put("/api/core/processes/not-a-uuid", json={"name": "New Name"})
    assert resp.status_code == 400


def test_ac3_update_process_rejects_invalid_category(authed_client):
    pid = _create_process(authed_client)["id"]
    resp = authed_client.put(f"/api/core/processes/{pid}", json={"category": "not-a-category"})
    assert resp.status_code == 400
    assert "category" in resp.get_json()["error"].lower()


def test_ac3_update_process_noop_returns_200_without_new_version(authed_client, db):
    pid = _create_process(authed_client, name="Untouched Process")["id"]
    version_count_before = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    assert version_count_before == 1  # written by create_process

    resp = authed_client.put(f"/api/core/processes/{pid}", json={})
    assert resp.status_code == 200, resp.data
    assert resp.get_json()["name"] == "Untouched Process"

    version_count_after = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    assert version_count_after == version_count_before, "no-op update must not write a new ProcessVersion"


# --------------------------------------------------------------------------------------
# Process.settings (fifo_auto_select) -- the workflow-level FIFO auto-suggest toggle
# --------------------------------------------------------------------------------------


def test_settings_defaults_to_empty_and_round_trips_through_create(authed_client):
    bare = _create_process(authed_client)
    assert bare["settings"] == {}

    with_setting = _create_process(authed_client, settings={"fifo_auto_select": True})
    assert with_setting["settings"] == {"fifo_auto_select": True}


def test_create_process_rejects_invalid_settings(authed_client):
    resp = authed_client.post("/api/core/processes", json={"name": "x", "settings": {"fifo_auto_select": "yes"}})
    assert resp.status_code == 400
    assert "fifo_auto_select" in resp.get_json()["error"]

    resp = authed_client.post("/api/core/processes", json={"name": "x", "settings": {"unknown_key": 1}})
    assert resp.status_code == 400
    assert "unknown" in resp.get_json()["error"].lower()

    resp = authed_client.post("/api/core/processes", json={"name": "x", "settings": "not-an-object"})
    assert resp.status_code == 400


def test_update_process_settings_merges_rather_than_replaces(authed_client, db):
    pid = _create_process(authed_client, settings={"fifo_auto_select": True})["id"]
    version_count_before = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()

    # An update that doesn't mention settings at all must leave the existing value alone.
    resp = authed_client.put(f"/api/core/processes/{pid}", json={"description": "unrelated change"})
    assert resp.status_code == 200, resp.data
    assert resp.get_json()["settings"] == {"fifo_auto_select": True}

    resp = authed_client.put(f"/api/core/processes/{pid}", json={"settings": {"fifo_auto_select": False}})
    assert resp.status_code == 200, resp.data
    assert resp.get_json()["settings"] == {"fifo_auto_select": False}

    # Setting the same value again is a genuine no-op: no new ProcessVersion.
    version_count_after_real_change = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    resp = authed_client.put(f"/api/core/processes/{pid}", json={"settings": {"fifo_auto_select": False}})
    assert resp.status_code == 200
    assert (
        db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
        == version_count_after_real_change
        > version_count_before
    )


def test_update_process_rejects_invalid_settings(authed_client):
    pid = _create_process(authed_client)["id"]
    resp = authed_client.put(f"/api/core/processes/{pid}", json={"settings": {"fifo_auto_select": 1}})
    assert resp.status_code == 400
    assert "fifo_auto_select" in resp.get_json()["error"]


# --------------------------------------------------------------------------------------
# AC4: delete_process
# --------------------------------------------------------------------------------------


def test_ac4_delete_process_not_found_is_404(admin_client):
    resp = admin_client.delete(f"/api/core/processes/{uuid4()}")
    assert resp.status_code == 404


def test_ac4_delete_process_cascades_to_steps(admin_client, db):
    pid = _create_process(admin_client)["id"]
    step = _add_step(admin_client, pid, 1, "Only step").get_json()

    resp = admin_client.delete(f"/api/core/processes/{pid}")
    assert resp.status_code == 200, resp.data

    assert admin_client.get(f"/api/core/processes/{pid}").status_code == 404
    remaining = db.query(Step).filter(Step.id == step["id"]).first()
    assert remaining is None, "deleting a process must cascade-delete its steps"


def test_ac4_delete_process_rejected_for_non_admin_member(authed_client):
    """FIXED (was security-audit F3, escalated and resolved by founder decision
    2026-08-03): delete_process now requires ADMIN, matching process-docs delete's
    existing ADMIN gate — closing the asymmetry where the more destructive action
    (cascades to all steps + all ProcessVersion history) had the weaker gate."""
    pid = _create_process(authed_client)["id"]

    resp = authed_client.delete(f"/api/core/processes/{pid}")
    assert resp.status_code == 403

    assert authed_client.get(f"/api/core/processes/{pid}").status_code == 200, (
        "process should still exist after a rejected non-admin delete"
    )


# --------------------------------------------------------------------------------------
# AC5: get_process
# --------------------------------------------------------------------------------------


def test_ac5_get_process_rejects_invalid_uuid(authed_client):
    resp = authed_client.get("/api/core/processes/not-a-uuid")
    assert resp.status_code == 400


def test_ac5_get_process_not_found_is_404(authed_client):
    resp = authed_client.get(f"/api/core/processes/{uuid4()}")
    assert resp.status_code == 404


# --------------------------------------------------------------------------------------
# AC6: add_step
# --------------------------------------------------------------------------------------


def test_ac6_add_step_requires_step_number_and_name(authed_client):
    pid = _create_process(authed_client)["id"]
    assert _add_step(authed_client, pid, 1, None).status_code == 400
    resp = authed_client.post(f"/api/core/processes/{pid}/steps", json={"name": "Mix"})
    assert resp.status_code == 400


def test_ac6_add_step_rejects_non_int_step_number(authed_client):
    pid = _create_process(authed_client)["id"]
    resp = _add_step(authed_client, pid, "not-an-int", "Mix")
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "bad_position",
    [1500, -1000, 0, "NaN", "Infinity", "1e31"],
    ids=["off-grid", "negative", "zero", "nan", "infinity", "over-magnitude"],
)
def test_ac6_add_step_rejects_invalid_positions(authed_client, bad_position):
    pid = _create_process(authed_client)["id"]
    resp = _add_step(authed_client, pid, 1, "Mix", position=bad_position)
    assert resp.status_code == 400, f"position={bad_position!r} should 400, got {resp.status_code}: {resp.data}"


def test_ac6_add_step_rejects_expiry_shorter_than_ready_date(authed_client):
    """_validate_step_outputs_expiry_after_ready: when both ready_date and custom_expiry
    use fixed_duration mode, expiry duration must be >= ready duration."""
    pid = _create_process(authed_client)["id"]
    outputs = [
        {
            "name": "Batch",
            "extra_data": {
                "ready_date": {
                    "enabled": True,
                    "mode": "fixed_duration",
                    "duration_value": 10,
                    "duration_unit": "days",
                },
                "custom_expiry": {
                    "enabled": True,
                    "mode": "fixed_duration",
                    "duration_value": 2,
                    "duration_unit": "days",
                },
            },
        }
    ]
    resp = _add_step(authed_client, pid, 1, "Mix", outputs=outputs)
    assert resp.status_code == 400
    assert "expiry" in resp.get_json()["error"].lower()


def test_ac6_add_step_process_not_found_is_404(authed_client):
    resp = _add_step(authed_client, str(uuid4()), 1, "Mix")
    assert resp.status_code == 404


def test_ac6_add_step_integrity_error_returns_409(authed_client):
    pid = _create_process(authed_client)["id"]
    fake_err = IntegrityError("INSERT INTO steps ...", {}, Exception("duplicate key value"))
    with patch.object(ProcessRepository, "add_step", side_effect=fake_err):
        resp = _add_step(authed_client, pid, 1, "Mix")
    assert resp.status_code == 409


# --------------------------------------------------------------------------------------
# AC7: update_step
# --------------------------------------------------------------------------------------


def test_ac7_update_step_partial_update_only_touches_provided_fields(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Original Name", description="original description").get_json()

    resp = authed_client.put(
        f"/api/core/processes/{pid}/steps/{step['id']}", json={"description": "updated description"}
    )
    assert resp.status_code == 200, resp.data
    body = resp.get_json()
    assert body["description"] == "updated description"
    assert body["name"] == "Original Name"


def test_ac7_update_step_rejects_invalid_uuids(authed_client):
    resp = authed_client.put("/api/core/processes/not-a-uuid/steps/also-not-a-uuid", json={"name": "x"})
    assert resp.status_code == 400


def test_ac7_update_step_not_found_is_404(authed_client):
    pid = _create_process(authed_client)["id"]
    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{uuid4()}", json={"name": "x"})
    assert resp.status_code == 404


def test_ac7_update_step_process_not_found_is_404(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    resp = authed_client.put(f"/api/core/processes/{uuid4()}/steps/{step['id']}", json={"name": "x"})
    assert resp.status_code == 404


def test_ac7_update_step_rejects_invalid_position(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={"position": 1234})
    assert resp.status_code == 400


def test_ac7_update_step_rejects_expiry_shorter_than_ready_date(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    outputs = [
        {
            "name": "Batch",
            "extra_data": {
                "ready_date": {
                    "enabled": True,
                    "mode": "fixed_duration",
                    "duration_value": 10,
                    "duration_unit": "days",
                },
                "custom_expiry": {
                    "enabled": True,
                    "mode": "fixed_duration",
                    "duration_value": 2,
                    "duration_unit": "days",
                },
            },
        }
    ]
    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={"outputs": outputs})
    assert resp.status_code == 400


def test_ac7_update_step_noop_returns_200_without_new_version(authed_client, db):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    version_count_before = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    assert version_count_before == 2  # create_process + add_step

    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={})
    assert resp.status_code == 200, resp.data
    assert resp.get_json()["name"] == "Mix"

    version_count_after = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    assert version_count_after == version_count_before, "no-op step update must not write a new ProcessVersion"


def test_ac7_update_step_integrity_error_returns_409(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    fake_err = IntegrityError("UPDATE steps ...", {}, Exception("duplicate key value"))
    with patch.object(ProcessRepository, "update_step", side_effect=fake_err):
        resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={"name": "Renamed"})
    assert resp.status_code == 409


# --------------------------------------------------------------------------------------
# AC8: delete_step
# --------------------------------------------------------------------------------------


def test_ac8_delete_step_rejects_invalid_uuids(authed_client):
    resp = authed_client.delete("/api/core/processes/not-a-uuid/steps/also-not-a-uuid")
    assert resp.status_code == 400


def test_ac8_delete_step_not_found_is_404(authed_client):
    pid = _create_process(authed_client)["id"]
    resp = authed_client.delete(f"/api/core/processes/{pid}/steps/{uuid4()}")
    assert resp.status_code == 404


def test_ac8_delete_step_process_not_found_is_404(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    resp = authed_client.delete(f"/api/core/processes/{uuid4()}/steps/{step['id']}")
    assert resp.status_code == 404


# --------------------------------------------------------------------------------------
# AC9: reorder_steps
# --------------------------------------------------------------------------------------


def test_ac9_reorder_rejects_invalid_process_uuid(authed_client):
    resp = authed_client.post("/api/core/processes/not-a-uuid/steps/reorder", json={"orders": []})
    assert resp.status_code == 400


def test_ac9_reorder_rejects_missing_orders(authed_client):
    pid = _create_process(authed_client)["id"]
    _add_step(authed_client, pid, 1, "Only step")
    resp = authed_client.post(f"/api/core/processes/{pid}/steps/reorder", json={})
    assert resp.status_code == 400
    assert "orders" in resp.get_json()["error"].lower()


def test_ac9_reorder_rejects_empty_orders_list(authed_client):
    pid = _create_process(authed_client)["id"]
    _add_step(authed_client, pid, 1, "Only step")
    resp = _reorder(authed_client, pid, [])
    assert resp.status_code == 400


def test_ac9_reorder_rejects_non_dict_row(authed_client):
    pid = _create_process(authed_client)["id"]
    _add_step(authed_client, pid, 1, "Only step")
    resp = authed_client.post(f"/api/core/processes/{pid}/steps/reorder", json={"orders": ["not-a-dict"]})
    assert resp.status_code == 400


def test_ac9_reorder_rejects_row_missing_id(authed_client):
    pid = _create_process(authed_client)["id"]
    _add_step(authed_client, pid, 1, "Only step")
    resp = _reorder(authed_client, pid, [{"position": 1000}])
    assert resp.status_code == 400


def test_ac9_reorder_rejects_row_missing_position(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Only step").get_json()
    resp = _reorder(authed_client, pid, [{"id": step["id"]}])
    assert resp.status_code == 400


def test_ac9_reorder_rejects_invalid_id_type(authed_client):
    pid = _create_process(authed_client)["id"]
    _add_step(authed_client, pid, 1, "Only step")
    resp = _reorder(authed_client, pid, [{"id": "not-a-uuid", "position": 1000}])
    assert resp.status_code == 400


def test_ac9_reorder_rejects_invalid_position_type(authed_client):
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Only step").get_json()
    resp = _reorder(authed_client, pid, [{"id": step["id"], "position": "not-a-number"}])
    assert resp.status_code == 400


def test_a_step_cannot_be_moved_before_the_one_it_uses(authed_client):
    pid = _create_process(authed_client)["id"]
    base, blended = str(uuid4()), str(uuid4())
    steps = {}
    for number, name, made, used in ((1, "Mix", base, []), (2, "Blend", blended, [base]), (3, "Clean", None, [])):
        body = {
            "step_number": number,
            "name": name,
            "outputs": [{"id": made, "name": f"{name} output"}] if made else [],
            "inputs": [{"name": "Used", "source_output_id": link} for link in used],
        }
        steps[name] = authed_client.post(f"/api/core/processes/{pid}/steps", json=body).get_json()["id"]

    def move(**places):
        return _reorder(authed_client, pid, [{"id": steps[name], "position": at} for name, at in places.items()])

    def order():
        found = authed_client.get(f"/api/core/processes/{pid}").get_json()["steps"]
        return [step["name"] for step in sorted(found, key=lambda step: float(step["position"]))]

    refused = move(Blend=1000, Mix=2000, Clean=3000)
    assert refused.status_code == 400
    assert refused.get_json()["errors"]["orders"] == (
        "Blend uses Mix output, which Mix makes. Keep Blend after Mix, or change what Blend uses first."
    )
    assert order() == ["Mix", "Blend", "Clean"]
    assert move(Clean=1000, Mix=2000, Blend=3000).status_code == 200

    # An order that is already wrong can still be changed, and put right.
    url = f"/api/core/processes/{pid}/steps/{steps['Mix']}"
    assert authed_client.put(url, json={"position": 4000}).status_code == 200
    assert move(Blend=1000, Clean=2000, Mix=3000).status_code == 200
    assert move(Mix=1000, Blend=2000, Clean=3000).status_code == 200
    assert order() == ["Mix", "Blend", "Clean"]


def test_ac9_reorder_process_not_found_is_404(authed_client):
    resp = _reorder(authed_client, str(uuid4()), [{"id": str(uuid4()), "position": 1000}])
    assert resp.status_code == 404


def test_ac9_reorder_rejects_step_id_not_belonging_to_process(authed_client):
    pid_a = _create_process(authed_client)["id"]
    pid_b = _create_process(authed_client)["id"]
    _add_step(authed_client, pid_a, 1, "In A")
    step_b = _add_step(authed_client, pid_b, 1, "In B").get_json()

    resp = _reorder(authed_client, pid_a, [{"id": step_b["id"], "position": 2000}])
    assert resp.status_code == 404


def test_ac9_reorder_steps_alias_key_works_like_orders(authed_client):
    """The 'steps' key is documented as an alias for 'orders'."""
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Only step").get_json()

    resp = authed_client.post(
        f"/api/core/processes/{pid}/steps/reorder", json={"steps": [{"id": step["id"], "position": 5000}]}
    )
    assert resp.status_code == 200, resp.data
    after = _get_process(authed_client, pid)
    assert Decimal(after["steps"][0]["position"]) == Decimal("5000")


def test_ac9_reorder_normal_in_grid_reorder_succeeds_and_persists(authed_client):
    """Normal-path coverage: valid grid-aligned positions reorder and persist. The
    off-grid-position 500 and the SessionLocal() leak on early returns that this
    review found have since been fixed (see backend.py's reorder_steps +
    ProcessRepository.reorder_steps, and
    tests/e2e/test_process_steps_flow.py::test_ac9_reorder_to_non_grid_position_returns_400)."""
    pid = _create_process(authed_client)["id"]
    s1 = _add_step(authed_client, pid, 1, "First").get_json()
    s2 = _add_step(authed_client, pid, 2, "Second").get_json()

    resp = _reorder(authed_client, pid, [{"id": s1["id"], "position": 9000}, {"id": s2["id"], "position": 1000}])
    assert resp.status_code == 200, resp.data

    after = _get_process(authed_client, pid)
    ordered_ids = [s["id"] for s in after["steps"]]
    assert ordered_ids == [s2["id"], s1["id"]]
    positions = {s["id"]: Decimal(s["position"]) for s in after["steps"]}
    assert positions[s1["id"]] == Decimal("9000")
    assert positions[s2["id"]] == Decimal("1000")


def test_ac9_reorder_writes_process_version_and_emits_event(authed_client, db):
    """FIXED (was a review-found gap): unlike add_step/update_step/delete_step, reorder
    previously wrote no ProcessVersion snapshot and emitted no event — reordering was
    invisible to traceability/activity-log despite being a real state mutation.
    ProcessRepository.reorder_steps now inserts a version + emits
    'process.steps_reordered', same as every other step mutation."""
    pid = _create_process(authed_client)["id"]
    s1 = _add_step(authed_client, pid, 1, "First").get_json()
    s2 = _add_step(authed_client, pid, 2, "Second").get_json()

    version_count_before = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()

    resp = _reorder(authed_client, pid, [{"id": s1["id"], "position": 500 * 20}, {"id": s2["id"], "position": 1000}])
    assert resp.status_code == 200, resp.data

    version_count_after = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    assert version_count_after == version_count_before + 1, "reorder must write exactly one new ProcessVersion"

    latest_version = (
        db.query(ProcessVersion)
        .filter(ProcessVersion.process_id == pid)
        .order_by(ProcessVersion.version_number.desc())
        .first()
    )
    assert latest_version.change_summary == "Reordered steps"

    event = (
        db.query(EntityEvent)
        .filter(EntityEvent.entity_id == pid, EntityEvent.event_type == "process.steps_reordered")
        .order_by(EntityEvent.created_at.desc())
        .first()
    )
    assert event is not None, "reorder must emit a process.steps_reordered event"


# --------------------------------------------------------------------------------------
# Wizard helper: _next_step_position (backend.py:316-333)
# --------------------------------------------------------------------------------------


def test_next_step_position_first_step_defaults_to_1000(authed_client):
    from app.features.process_design.process_design_routes import _next_step_position

    pid = _create_process(authed_client)["id"]
    assert _next_step_position(pid) == Decimal("1000")


def test_next_step_position_continues_the_1000_grid(authed_client):
    from app.features.process_design.process_design_routes import _next_step_position

    pid = _create_process(authed_client)["id"]
    _add_step(authed_client, pid, 1, "First")
    assert _next_step_position(pid) == Decimal("2000")


def test_next_step_position_rounds_up_when_current_max_is_not_grid_aligned():
    """The DB's chk_steps_position_grid CHECK constraint means a real off-grid row can
    never actually persist (see the AC9 GAP notes on reorder for the one place that
    tries and 500s) — so this defensive rounding branch is exercised here by mocking
    the position lookup rather than seeding an impossible row."""
    from app.features.process_design import process_design_routes

    with patch.object(process_design_routes.db_session, "query") as mock_query:
        mock_query.return_value.filter.return_value.order_by.return_value.limit.return_value.scalar.return_value = (
            Decimal("1500")
        )
        result = process_design_routes._next_step_position(uuid4())

    # mp=1500, rem=500, rounds up to 2000, then appends one more grid slot -> 3000.
    assert result == Decimal("3000")


# --------------------------------------------------------------------------------------
# process_docs_validation.py (68% covered per this review's coverage sweep)
# --------------------------------------------------------------------------------------


class TestDetectMimeFromPath:
    """Pure function — no DB, no Flask context needed."""

    def _write(self, tmp_path, content: bytes, suffix=".tmp"):
        p = tmp_path / f"upload{suffix}"
        p.write_bytes(content)
        return p

    def test_pdf_magic_bytes(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"%PDF-1.4 rest of file")
        assert _detect_mime_from_path(path) == "application/pdf"

    def test_doc_magic_bytes(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"\xd0\xcf\x11\xe0" + b"\x00" * 20)
        assert _detect_mime_from_path(path) == "application/msword"

    def test_zip_based_docx_extension_inference(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"PK\x03\x04" + b"\x00" * 20)
        mime = _detect_mime_from_path(path, original_filename="sop.docx")
        assert mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    def test_zip_based_md_extension_inference(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"PK\x03\x04" + b"\x00" * 20)
        mime = _detect_mime_from_path(path, original_filename="notes.md")
        assert mime == "text/markdown"

    def test_zip_based_txt_extension_inference(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"PK\x03\x04" + b"\x00" * 20)
        mime = _detect_mime_from_path(path, original_filename="readme.txt")
        assert mime == "text/plain"

    def test_zip_based_unknown_extension_falls_back_to_octet_stream(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"PK\x03\x04" + b"\x00" * 20)
        mime = _detect_mime_from_path(path, original_filename="archive.zip")
        assert mime == "application/octet-stream"

    def test_no_magic_match_returns_none(self, tmp_path):
        from app.features.process_design.process_docs.process_docs_validation import _detect_mime_from_path

        path = self._write(tmp_path, b"just some plain bytes with no magic header")
        assert _detect_mime_from_path(path) is None


class TestNormalizeContentType:
    def test_strips_charset_parameter(self):
        from app.features.process_design.process_docs.process_docs_validation import _normalize_content_type

        assert _normalize_content_type("application/pdf; charset=utf-8") == "application/pdf"

    def test_lowercases_and_strips_whitespace(self):
        from app.features.process_design.process_docs.process_docs_validation import _normalize_content_type

        assert _normalize_content_type("  APPLICATION/PDF  ") == "application/pdf"

    def test_none_and_empty_return_empty_string(self):
        from app.features.process_design.process_docs.process_docs_validation import _normalize_content_type

        assert _normalize_content_type(None) == ""
        assert _normalize_content_type("") == ""


def test_validate_process_and_step_rejects_step_not_in_process(db):
    from app.features.process_design.process_docs.process_docs_validation import validate_process_and_step

    org = OrganisationFactory()
    db.commit()
    repo = ProcessRepository(db)
    process_a = repo.create_process(org_id=org.id, name="Process A")
    process_b = repo.create_process(org_id=org.id, name="Process B")
    step_b = repo.add_step(process_id=process_b.id, org_id=org.id, step_number=1, position=Decimal("1000"), name="B1")

    ok, err = validate_process_and_step(org.id, process_a.id, step_b.id)
    assert ok is False
    assert "does not belong" in err.lower() or "not found" in err.lower()

    # Sanity: the step against its real, owning process passes.
    ok2, err2 = validate_process_and_step(org.id, process_b.id, step_b.id)
    assert ok2 is True
    assert err2 == ""

    db.query(Step).filter(Step.process_id.in_([process_a.id, process_b.id])).delete(synchronize_session=False)
    db.query(ProcessVersion).filter(ProcessVersion.process_id.in_([process_a.id, process_b.id])).delete(
        synchronize_session=False
    )
    db.query(type(process_a)).filter(type(process_a).id.in_([process_a.id, process_b.id])).delete(
        synchronize_session=False
    )
    db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
    db.commit()


# --------------------------------------------------------------------------------------
# Optimistic concurrency (If-Match) -- Phase D of the live-sync work
# --------------------------------------------------------------------------------------


def test_get_process_exposes_updated_at_on_process_and_steps(authed_client):
    proc = _create_process(authed_client)
    _add_step(authed_client, proc["id"], 1, "Mix")
    body = _get_process(authed_client, proc["id"])
    assert isinstance(body.get("updated_at"), str) and body["updated_at"]
    assert body["steps"] and isinstance(body["steps"][0].get("updated_at"), str)


def test_update_process_without_if_match_is_unchanged_last_write_wins(authed_client):
    proc = _create_process(authed_client)
    r1 = authed_client.put(f"/api/core/processes/{proc['id']}", json={"name": "First"})
    assert r1.status_code == 200
    # A second write with no If-Match still wins, exactly as before.
    r2 = authed_client.put(f"/api/core/processes/{proc['id']}", json={"name": "Second"})
    assert r2.status_code == 200
    assert _get_process(authed_client, proc["id"])["name"] == "Second"


def test_update_process_stale_if_match_returns_409_with_current_state(authed_client):
    proc = _create_process(authed_client)
    stale = _get_process(authed_client, proc["id"])["updated_at"]

    # Someone else saves in the meantime (bumps updated_at).
    assert authed_client.put(f"/api/core/processes/{proc['id']}", json={"name": "Theirs"}).status_code == 200

    resp = authed_client.put(
        f"/api/core/processes/{proc['id']}",
        json={"name": "Mine"},
        headers={"If-Match": stale},
    )
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["error"] == "stale_write"
    assert body["current"]["name"] == "Theirs"
    # The rejected write did not land.
    assert _get_process(authed_client, proc["id"])["name"] == "Theirs"


def test_update_process_current_if_match_succeeds(authed_client):
    proc = _create_process(authed_client)
    current = _get_process(authed_client, proc["id"])["updated_at"]
    resp = authed_client.put(
        f"/api/core/processes/{proc['id']}",
        json={"name": "Renamed"},
        headers={"If-Match": current},
    )
    assert resp.status_code == 200
    assert resp.get_json()["name"] == "Renamed"


def test_update_step_stale_if_match_returns_409(authed_client):
    proc = _create_process(authed_client)
    step = _add_step(authed_client, proc["id"], 1, "Mix").get_json()
    stale = _get_process(authed_client, proc["id"])["steps"][0]["updated_at"]

    assert (
        authed_client.put(f"/api/core/processes/{proc['id']}/steps/{step['id']}", json={"name": "Theirs"}).status_code
        == 200
    )

    resp = authed_client.put(
        f"/api/core/processes/{proc['id']}/steps/{step['id']}",
        json={"name": "Mine"},
        headers={"If-Match": stale},
    )
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "stale_write"


def test_reorder_steps_stale_if_match_returns_409(authed_client):
    proc = _create_process(authed_client)
    s1 = _add_step(authed_client, proc["id"], 1, "One").get_json()
    s2 = _add_step(authed_client, proc["id"], 2, "Two").get_json()
    steps = _get_process(authed_client, proc["id"])["steps"]
    stale = max(s["updated_at"] for s in steps)

    # A step edit bumps a step's updated_at, making `stale` no longer current.
    assert (
        authed_client.put(
            f"/api/core/processes/{proc['id']}/steps/{s1['id']}", json={"description": "touched"}
        ).status_code
        == 200
    )

    resp = _reorder_with_if_match(
        authed_client,
        proc["id"],
        [{"id": s2["id"], "position": 1000}, {"id": s1["id"], "position": 2000}],
        stale,
    )
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "stale_write"


def _reorder_with_if_match(client, process_id, orders, if_match):
    return client.post(
        f"/api/core/processes/{process_id}/steps/reorder",
        json={"orders": orders},
        headers={"If-Match": if_match},
    )


# --------------------------------------------------------------------------------------
# Optimistic concurrency -- the RACE the feature exists to stop (MR !201 P1).
#
# The old code read updated_at, compared it in Python, then called the write later (for
# reorder, on a *different* session). Two requests carrying the same token could both pass
# the compare and both commit -- last write wins, silently. These tests run two writers
# with the same initial token against the real Postgres and assert exactly one 200 and one
# stale_write; the guard is now an `UPDATE ... WHERE updated_at = :expected` equivalent
# (row locked FOR UPDATE + re-checked) inside the write transaction.
# --------------------------------------------------------------------------------------

import threading  # noqa: E402

from sqlalchemy import text  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.core.db.repositories.process_repo import STALE_WRITE  # noqa: E402


def _run_two_writers(target):
    """Run `target(tag)` on two threads released from a common barrier; return the dict of
    outcomes. Each thread owns its own SessionLocal (own connection)."""
    outcomes: dict[str, str] = {}
    barrier = threading.Barrier(2)

    def runner(tag: str):
        session = SessionLocal()
        try:
            # LOCAL: a plain SET outlives the session on its pooled connection and reaches later tests.
            session.execute(text("SET LOCAL lock_timeout = '15s'"))
            barrier.wait(timeout=10)
            outcomes[tag] = target(tag, session)
        except Exception as exc:  # pragma: no cover - surfaced via the assertion below
            outcomes[tag] = f"exc:{type(exc).__name__}:{exc}"
        finally:
            session.close()

    threads = [threading.Thread(target=runner, args=(t,)) for t in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return outcomes


def _new_org(db):
    org = OrganisationFactory()
    db.commit()
    return org.id


def _drop_org(db, org_id):
    db.rollback()
    pids = [p.id for p in db.query(Process.id).filter(Process.org_id == org_id).all()]
    if pids:
        db.query(Step).filter(Step.process_id.in_(pids)).delete(synchronize_session=False)
        db.query(ProcessVersion).filter(ProcessVersion.process_id.in_(pids)).delete(synchronize_session=False)
        db.query(Process).filter(Process.id.in_(pids)).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


def test_update_process_concurrent_if_match_writes_exactly_one_wins(db):
    org_id = _new_org(db)
    try:
        proc = ProcessRepository(db).create_process(org_id, "Race")
        pid = proc.id
        db.commit()
        token = proc.updated_at.isoformat()

        def writer(tag, session):
            r = ProcessRepository(session).update_process(pid, org_id, name=f"name-{tag}", if_match=token)
            return "stale" if r == STALE_WRITE else "ok"

        outcomes = _run_two_writers(writer)
        assert sorted(outcomes.values()) == ["ok", "stale"], outcomes

        db.expire_all()
        assert ProcessRepository(db).get_process_by_id(pid, org_id).name in ("name-A", "name-B")
    finally:
        _drop_org(db, org_id)


def test_update_step_concurrent_if_match_writes_exactly_one_wins(db):
    org_id = _new_org(db)
    try:
        repo = ProcessRepository(db)
        proc = repo.create_process(org_id, "Race")
        step = repo.add_step(proc.id, org_id, 1, "S1", position=Decimal(1000))
        db.commit()
        pid, sid = proc.id, step.id
        token = step.updated_at.isoformat()

        def writer(tag, session):
            r = ProcessRepository(session).update_step(sid, pid, org_id, description=f"d-{tag}", if_match=token)
            return "stale" if r == STALE_WRITE else "ok"

        outcomes = _run_two_writers(writer)
        assert sorted(outcomes.values()) == ["ok", "stale"], outcomes
    finally:
        _drop_org(db, org_id)


def test_reorder_steps_concurrent_if_match_writes_exactly_one_wins(db):
    org_id = _new_org(db)
    try:
        repo = ProcessRepository(db)
        proc = repo.create_process(org_id, "Race")
        s1 = repo.add_step(proc.id, org_id, 1, "S1", position=Decimal(1000))
        s2 = repo.add_step(proc.id, org_id, 2, "S2", position=Decimal(2000))
        db.commit()
        pid, id1, id2 = proc.id, s1.id, s2.id
        token = max(s1.updated_at, s2.updated_at).isoformat()

        def writer(tag, session):
            # tag A puts s1 first; tag B puts s2 first -- both carry the same stale token.
            if tag == "A":
                order = [(id1, Decimal(1000)), (id2, Decimal(2000))]
            else:
                order = [(id2, Decimal(1000)), (id1, Decimal(2000))]
            # reorder_steps() doesn't commit (the caller owns the txn, as the route does);
            # the FOR UPDATE lock it takes is held until this commit.
            code = ProcessRepository(session).reorder_steps(pid, org_id, order, if_match=token)
            session.commit()
            return "stale" if code == STALE_WRITE else ("ok" if code is None else f"code:{code}")

        outcomes = _run_two_writers(writer)
        assert sorted(outcomes.values()) == ["ok", "stale"], outcomes
    finally:
        _drop_org(db, org_id)


# --- GL-U02c: a delete never takes production records with it ---------------------------------


def test_a_workflow_with_batches_cannot_be_deleted(admin_client, db):
    from app.core.db.models.execution import Execution
    from tests.factories import ExecutionFactory

    pid = _create_process(admin_client)["id"]
    _add_step(admin_client, pid, 1, "Only step")
    proc = db.query(Process).filter(Process.id == pid).one()
    batch = ExecutionFactory(org_id=proc.org_id, process_id=proc.id)

    resp = admin_client.delete(f"/api/core/processes/{pid}")
    assert resp.status_code == 409
    assert resp.get_json()["error"].startswith("This workflow has 1 batch recorded against it")
    db.expire_all()
    assert db.query(Execution).filter(Execution.id == batch.id).count() == 1
    assert admin_client.get(f"/api/core/processes/{pid}").status_code == 200
    _remove_batch(db, batch)


def _remove_batch(db, batch):
    from app.core.db.models.execution import Execution

    db.delete(db.get(Execution, batch.id))  # its steps cascade with it
    db.commit()


def test_a_step_that_batches_recorded_cannot_be_deleted(admin_client, db):
    from app.core.db.models.execution_step import ExecutionStep
    from tests.factories import ExecutionFactory

    pid = _create_process(admin_client)["id"]
    step = _add_step(admin_client, pid, 1, "Distil").get_json()
    proc = db.query(Process).filter(Process.id == pid).one()
    batch = ExecutionFactory(org_id=proc.org_id, process_id=proc.id)
    db.expire_all()
    recorded = db.query(ExecutionStep).filter(ExecutionStep.execution_id == batch.id).count()
    assert recorded, "the batch should carry a record of the step"

    resp = admin_client.delete(f"/api/core/processes/{pid}/steps/{step['id']}")
    assert resp.status_code == 409
    assert "1 batch has recorded this step" in resp.get_json()["error"]
    assert db.query(ExecutionStep).filter(ExecutionStep.execution_id == batch.id).count() == recorded
    _remove_batch(db, batch)


def test_a_workflow_with_no_batches_still_deletes(admin_client):
    pid = _create_process(admin_client)["id"]
    assert admin_client.delete(f"/api/core/processes/{pid}").status_code == 200


def test_stock_with_history_is_refused_with_the_reason(admin_client, db):
    from app.core.db.models.inventory_item import InventoryItem
    from app.core.db.models.inventory_wastage import InventoryWastage
    from tests.factories import InventoryItemFactory, WastageFactory

    org_id = db.query(Process).filter(Process.id == _create_process(admin_client)["id"]).one().org_id
    item = InventoryItemFactory(org_id=org_id)
    wastage = WastageFactory(org_id=org_id, inventory_item_id=item.id)

    resp = admin_client.delete(f"/api/core/inventory/{item.id}")
    assert resp.status_code == 409, "was a bare 500 'Failed to delete inventory item'"
    assert "stock history" in resp.get_json()["error"]
    db.expire_all()
    assert db.query(InventoryItem).filter(InventoryItem.id == item.id).count() == 1
    db.delete(db.get(InventoryWastage, wastage.id))
    db.delete(db.get(InventoryItem, item.id))
    db.commit()


def test_a_batch_committed_after_the_check_still_stops_the_delete(admin_client, db, monkeypatch):
    """Codex on !572: count == 0, then a batch commits, then the delete ran and the ORM cascade
    erased it. The foreign key now refuses whatever the timing."""
    from app.core.db.models.execution import Execution
    from tests.factories import ExecutionFactory

    pid = _create_process(admin_client)["id"]
    _add_step(admin_client, pid, 1, "Only step")
    proc = db.query(Process).filter(Process.id == pid).one()
    org_id, process_id = proc.org_id, proc.id
    original = ProcessRepository.delete_process
    late = {}

    def racing(self, process_id, org_id):
        late["batch"] = ExecutionFactory(org_id=org_id, process_id=process_id)
        return original(self, process_id=process_id, org_id=org_id)

    monkeypatch.setattr(ProcessRepository, "delete_process", racing)
    resp = admin_client.delete(f"/api/core/processes/{pid}")
    assert resp.status_code == 409, resp.data
    db.expire_all()
    assert db.query(Execution).filter(Execution.id == late["batch"].id).count() == 1
    assert db.query(Process).filter(Process.id == process_id, Process.org_id == org_id).count() == 1
    _remove_batch(db, late["batch"])


def test_a_step_recorded_after_the_check_still_stops_its_delete(admin_client, db, monkeypatch):
    from app.core.db.models.execution_step import ExecutionStep
    from tests.factories import ExecutionFactory

    pid = _create_process(admin_client)["id"]
    step = _add_step(admin_client, pid, 1, "Distil").get_json()
    proc = db.query(Process).filter(Process.id == pid).one()
    original = ProcessRepository.delete_step
    late = {}

    def racing(self, step_id, process_id, org_id):
        late["batch"] = ExecutionFactory(org_id=org_id, process_id=process_id)
        return original(self, step_id=step_id, process_id=process_id, org_id=org_id)

    monkeypatch.setattr(ProcessRepository, "delete_step", racing)
    resp = admin_client.delete(f"/api/core/processes/{proc.id}/steps/{step['id']}")
    assert resp.status_code == 409, resp.data
    db.expire_all()
    assert db.query(ExecutionStep).filter(ExecutionStep.execution_id == late["batch"].id).count() == 1
    _remove_batch(db, late["batch"])


def test_step_timing_round_trips_and_clears_with_a_new_version_each_time(authed_client, db):
    """GL-P07 B1: how long a step takes, and then waits, is set on the workflow."""
    pid = _create_process(authed_client)["id"]
    step = _add_step(authed_client, pid, 1, "Macerate", duration_minutes=90, wait_minutes=2880).get_json()
    assert (step["duration_minutes"], step["wait_minutes"]) == (90, 2880)
    listed = _get_process(authed_client, pid)["steps"][0]
    assert (listed["duration_minutes"], listed["wait_minutes"]) == (90, 2880)

    versions = db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).count()
    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={"wait_minutes": 4320})
    assert resp.status_code == 200 and resp.get_json()["duration_minutes"] == 90  # only what was sent changes
    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={"wait_minutes": None})
    assert resp.status_code == 200 and resp.get_json()["wait_minutes"] is None
    latest = (
        db.query(ProcessVersion).filter(ProcessVersion.process_id == pid).order_by(ProcessVersion.version_number.desc())
    ).all()
    assert len(latest) == versions + 2
    # The version before the clear recorded the timing; the newest doesn't carry a cleared one.
    assert latest[1].snapshot["steps"][0]["wait_minutes"] == 4320
    assert "wait_minutes" not in latest[0].snapshot["steps"][0]


@pytest.mark.parametrize("value", [-1, 525_601, 1.5, "60", True])
def test_step_timing_must_be_whole_minutes_up_to_a_year(authed_client, value):
    pid = _create_process(authed_client)["id"]
    assert _add_step(authed_client, pid, 1, "Mix", duration_minutes=value).status_code == 400
    step = _add_step(authed_client, pid, 1, "Mix").get_json()
    resp = authed_client.put(f"/api/core/processes/{pid}/steps/{step['id']}", json={"wait_minutes": value})
    assert resp.status_code == 400 and "whole minutes" in resp.get_json()["error"]
