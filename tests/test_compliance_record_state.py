"""A compliance check clears once its lapsed proof is renewed or its open record is closed (SCOUT-20261226), and
not before: a later good record never hides a problem nobody dealt with."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pypdf import PdfReader

from app.core.utils.time import nz_date_words
from app.features.compliant.models import ComplianceRecord
from app.features.compliant.record_state import settle
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401

TODAY = date(2026, 12, 28)
PAST, AHEAD = TODAY - timedelta(days=1), TODAY + timedelta(days=90)
NP3 = "np3-food-control"
NP3_AUDIT = "/api/compliant/np3-audit"
RECORDS = "/api/compliant/records"


def _record(day, *, status="complete", due=None, kind="attestation", title="Proof", details=None, **more):
    return SimpleNamespace(
        id=uuid4(), created_at=datetime(2026, 1, day, tzinfo=UTC), status=status, due_date=due, record_type=kind,
        title=title, details=details or {}, **more,
    )  # fmt: skip


def _closes(record, day):
    return _record(day, details={"resolves": str(record.id), "resolution": "Fixed"})


def _names(settled):
    return {part: len(getattr(settled, part)) for part in ("open", "lapsed", "current")}


LOG = {"np3_log_type": "cleaning"}


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ([_record(1, due=PAST)], (0, 1, 0)),
        ([_record(1, due=PAST), _record(2, due=AHEAD)], (0, 0, 1)),
        ([_record(1, due=PAST), _record(2)], (0, 0, 1)),
        ([_record(1), _record(2, due=PAST)], (0, 1, 1)),  # the newest proof is what lapsed
        ([_record(1, due=AHEAD), _record(2, due=PAST)], (0, 0, 1)),  # an old certificate filed late
        ([_record(1, due=PAST), _record(2, details=LOG)], (0, 1, 1)),  # a log entry isn't a sign-off
        ([_record(1, due=PAST), _record(2, status="open")], (1, 1, 0)),
        ([_record(1, due=PAST, status="superseded")], (0, 0, 0)),
        # One person's certificate doesn't renew another's.
        ([_record(1, due=PAST, kind="competency", title="Ana"), _record(2, kind="competency", title="Bo")], (0, 1, 1)),
        ([_record(1, due=PAST, kind="competency", title="Ana"), _record(2, kind="competency", title="ana ")], (0, 0, 1)),
        ([_record(1, status="open"), _record(2)], (1, 0, 1)),
        ([_record(1, status="failed"), _record(2)], (1, 0, 1)),
        ([_record(1, measured_value=9, limit_value=5), _record(2, measured_value=4, limit_value=5)], (1, 0, 1)),
    ],
)  # fmt: skip
def test_what_still_counts(records, expected):
    assert tuple(_names(settle(records, TODAY)).values()) == expected
    assert tuple(_names(settle(records[::-1], TODAY)).values()) == expected  # whatever order they come in


@pytest.mark.parametrize(
    ("record", "counts_as_proof"),
    [
        (_record(1, status="open", due=PAST, details=LOG), 1),  # its follow-up date has done its job
        (_record(1, status="open"), 1),
        (_record(1, status="open", due=PAST), 1),
        (_record(1, status="failed"), 0),
        (_record(1, measured_value=9, limit_value=5), 0),
        (_record(1, due=PAST, kind="competency"), 0),  # someone who left
    ],
)
def test_closing_finishes_a_record_but_a_failure_is_never_proof(record, counts_as_proof):
    assert settle([record], TODAY).closable(record)
    after = settle([record, _closes(record, 2)], TODAY)
    assert _names(after) == {"open": 0, "lapsed": 0, "current": counts_as_proof}
    assert not after.closable(record)


@pytest.fixture
def client(db, flask_app):
    org, client = _admin_client(db, flask_app)
    settings = {"food_control_programme": "np3", "alcohol_product_types": ["spirits"]}
    assert client.put("/api/compliant/profile", json={"enabled": True, "settings": settings}).status_code == 200
    client.org_id = org.id
    return client


def _check(client, control_id):
    return client.get(f"{NP3_AUDIT}/checks/{control_id}").get_json()["check"]


def _sign_off(client, control_id="registration-scope"):
    done = client.post(
        f"{NP3_AUDIT}/attestations", json={"control_id": control_id, "how_we_meet": "Reviewed.", "confirmed": True}
    )
    assert done.status_code == 201, done.get_json()
    return done.get_json()["record"]["id"]


def _lapse(db, record_id):
    db.query(ComplianceRecord).filter(ComplianceRecord.id == UUID(record_id)).update(
        {ComplianceRecord.due_date: date.today() - timedelta(days=1)}
    )
    db.commit()


def _log(client, result, **fields):
    entry = {
        "event_date": date.today().isoformat(), "equipment": "Still", "issue_found": "Leak", "asset": "Still",
        "work_done": "Checked", "result": result, "corrective_action": "Replace the seal", **fields,
    }  # fmt: skip
    from app.features.compliant.modules.nz_alcohol.np3_audit import np3_log_template

    asked = np3_log_template("maintenance")["fields"]
    fields = {f["key"]: entry.get(f["key"], "Noted") for f in asked if f.get("required") or f["key"] in entry}
    done = client.post(f"{NP3_AUDIT}/checks/maintenance/logs", json={"fields": fields})
    assert done.status_code == 201, done.get_json()
    return done.get_json()["record"]["id"]


def _close(client, record_id, note="Seal replaced"):
    return client.post(f"{RECORDS}/{record_id}/close", json={"note": note})


def test_signing_off_again_clears_a_lapsed_check(client, db):
    _lapse(db, _sign_off(client))
    assert _check(client, "registration-scope")["state"] == "attention"
    _sign_off(client)
    assert _check(client, "registration-scope")["state"] == "ready"


def test_a_follow_up_stays_open_until_someone_closes_it(client):
    opened = _log(client, "action-required")
    _log(client, "ok")
    check = _check(client, "maintenance")
    assert (check["state"], check["open_remediation"]) == ("attention", True)

    assert _close(client, opened).status_code == 201
    check = _check(client, "maintenance")
    assert (check["state"], check["open_remediation"]) == ("ready", False)
    assert len(check["history"]) == len(check["log_entries"]) == 2  # shown as closed, not as one more entry
    entry = next(e for e in check["log_entries"] if e["id"] == opened)
    assert entry["closed"]["note"] == "Seal replaced" and entry["closed"]["by"] and entry["closable"] is False
    assert entry["status"] == "open"  # what was recorded is never rewritten
    health = client.get(NP3_AUDIT).get_json()
    assert health["health"]["open_remediation"] == 0
    assert "open-remediation" not in {item["kind"] for item in health["work_queue"]}


def _customs(client, **more):
    body = {
        "framework_slug": "customs-alcohol", "control_id": "record-retention", "record_type": "attestation",
        "title": "Records kept", "evidence_reference": "Drive", **more,
    }  # fmt: skip
    done = client.post(RECORDS, json=body)
    assert done.status_code == 201, done.get_json()
    return done.get_json()["record"]["id"]


def _customs_state(client):
    frameworks = client.get("/api/compliant/overview").get_json()["frameworks"]
    controls = next(f for f in frameworks if f["slug"] == "customs-alcohol")["controls"]
    control = next(c for c in controls if c["control_id"] == "record-retention")
    return control["state"], control["reason"]


def test_a_customs_check_clears_when_renewed_or_closed(client, db):
    _lapse(db, _customs(client, due_date=date.today().isoformat()))
    assert _customs_state(client)[0] == "attention"
    _customs(client)
    assert _customs_state(client)[0] == "compliant"

    failed = _customs(client, status="failed")
    _customs(client)
    assert _customs_state(client) == ("attention", "Open or failed record")
    assert _close(client, failed).status_code == 201
    assert _customs_state(client)[0] == "compliant"
    rows = client.get(f"{RECORDS}?framework=customs-alcohol").get_json()["records"]
    assert [(r["closed"]["note"], bool(r["closed"]["by"])) for r in rows if r["closed"]] == [("Seal replaced", True)]
    assert not any(r["closable"] for r in rows)


def test_closing_a_failure_leaves_the_check_needing_proof(client):
    assert _close(client, _customs(client, status="failed")).status_code == 201
    assert _customs_state(client)[0] == "setup"


def test_what_cannot_be_closed(client, db, flask_app):
    done, opened = _customs(client), _customs(client, status="open")
    assert _close(client, done).status_code == 409
    for note in ("", "   "):
        assert _close(client, opened, note).status_code == 400
    assert _close(client, "not-an-id").status_code == _close(client, uuid4()).status_code == 404
    _, stranger = _admin_client(db, flask_app)
    assert _close(stranger, opened).status_code == 404
    assert _customs_state(client)[0] == "attention"
    assert _close(client, opened).status_code == 201
    assert _close(client, opened).status_code == 409
    forged = {"framework_slug": "customs-alcohol", "control_id": "record-retention", "record_type": "attestation"}
    forged |= {"title": "x", "evidence_reference": "y", "details": {"resolves": opened}}
    assert client.post(RECORDS, json=forged).status_code == 400


def test_home_stops_counting_a_closed_record(client, db):
    from app.features.dashboard.routes.dashboard_routes import _dashboard_compliant_workspace_summary as summary

    opened, _ = _customs(client, status="open"), _customs(client, status="failed")
    assert summary(client.org_id, db)["attention_count"] == 2
    assert _close(client, opened).status_code == 201
    assert summary(client.org_id, db)["attention_count"] == 1


def test_a_reported_wine_problem_can_be_closed_and_only_then_clears(client):
    settings = {"food_control_programme": "np3", "alcohol_product_types": ["wine"]}
    assert client.put("/api/compliant/profile", json={"enabled": True, "settings": settings}).status_code == 200

    def item():
        groups = client.get("/api/compliant/wine").get_json()["checklist"]
        return next(i for g in groups for i in g["items"] if i["control"] == "nonconformance")

    for what in ("Glass in a bottle", "Wrong closure"):
        done = client.post("/api/compliant/wine/problems", json={"kind": "critical", "description": what})
        assert done.status_code == 201, done.get_json()
    # A later record doesn't bury the ones left open.
    recorded = {"framework": "wine-standards", "control": "nonconformance", "title": "Monthly look, nothing found"}
    done = client.post("/api/compliant/wine/records", json=recorded | {"done_on": date.today().isoformat()})
    assert done.status_code == 201, done.get_json()
    for left in ("(2 open)", ""):
        assert item()["status"] in ("due", "overdue") and left in item()["detail"]
        assert _close(client, item()["close_id"], "Told MPI").status_code == 201
    assert (item()["status"], item()["close_id"]) == ("ok", None)


def test_an_auditor_sees_who_closed_it_when_and_why_and_the_original_is_untouched(client, db):
    from app.core.db.models.user import User
    from app.features.compliant.np3_pack import current_pack_pdf

    opened = _log(client, "action-required")

    def stored():
        db.expire_all()
        row = db.get(ComplianceRecord, UUID(opened))
        return {column.key: getattr(row, column.key) for column in ComplianceRecord.__table__.columns}

    before = stored()
    who = db.query(User).filter(User.org_id == client.org_id).one()
    who.first_name, who.last_name = "Ana", "Smith"
    db.commit()
    assert _close(client, opened, "Seal replaced and tested").status_code == 201
    assert stored() == before
    how = next(r for r in db.query(ComplianceRecord).filter_by(org_id=client.org_id) if r.id != UUID(opened))
    assert (how.created_by_user_id, how.details["resolves"]) == (who.id, opened)

    who.first_name, who.last_name = "Someone", "Else"  # the name is as it was on the day, whatever happens since
    db.commit()
    closed = next(e for e in _check(client, "maintenance")["history"] if e["id"] == opened)["closed"]
    assert (closed["by"], closed["note"]) == ("Ana Smith", "Seal replaced and tested")
    assert datetime.fromisoformat(closed["at"]) == how.created_at
    pack = "".join(page.extract_text() for page in PdfReader(BytesIO(current_pack_pdf(db, client.org_id))).pages)
    assert f"Closed {nz_date_words(how.created_at)} by Ana Smith: Seal replaced and tested" in " ".join(pack.split())


@pytest.mark.parametrize(("role", "expected"), [("AUDITOR", 403), ("SALES", 403), ("PRODUCTION", 201)])
def test_closing_needs_the_same_permission_as_recording(client, db, role, expected):
    from app.core.db.models.user import User, UserRole
    from app.core.security.access_policy import requirement_for

    assert requirement_for("compliant.compliant_api.close_record", "POST") == "compliance.record"
    assert requirement_for("compliant.compliant_api.create_record", "POST") == "compliance.record"
    opened = _customs(client, status="open")
    who = db.query(User).filter(User.org_id == client.org_id).one()
    who.role = UserRole[role]
    if role == "AUDITOR":
        who.access_expires_at = datetime.now(UTC) + timedelta(days=5)
    db.commit()
    assert _close(client, opened).status_code == expected


def test_closing_a_certificate_adds_no_training_and_licensing_agrees(client, db):
    from app.features.compliant.modules.nz_alcohol import licensing

    body = {"framework_slug": "liquor-licence", "control_id": "certified-manager", "record_type": "competency"}
    body |= {"title": "Ana", "evidence_reference": "Certificate", "due_date": date.today().isoformat()}
    done = client.post(RECORDS, json=body)
    assert done.status_code == 201, done.get_json()
    _lapse(db, done.get_json()["record"]["id"])
    assert _close(client, done.get_json()["record"]["id"], "Ana has left").status_code == 201
    assert [r.title for r in licensing.training_records(db, client.org_id)] == ["Ana"]

    training = {"framework_slug": "liquor-licence", "record_type": "attestation", "evidence_reference": "x"}
    control = next(c["control_id"] for c in licensing.checks(db, client.org_id, date.today()) if not c["from_register"])
    done = client.post(RECORDS, json=training | {"control_id": control, "title": "Failed", "status": "failed"})
    assert done.status_code == 201, done.get_json()

    def state():
        return next(c for c in licensing.checks(db, client.org_id, date.today()) if c["control_id"] == control)["state"]

    assert state() == "attention"
    assert _close(client, done.get_json()["record"]["id"]).status_code == 201
    assert state() == "missing"  # closed, but a failure was never proof
