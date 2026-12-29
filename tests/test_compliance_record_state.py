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
PAST, AHEAD = date(2026, 12, 27), date(2027, 3, 28)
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


def many_customs(client, db, count, control="movement-evidence", start=0):
    """``count`` finished records, each a minute newer than the one before. ``start`` counts minutes from an hour on."""
    first = datetime.now(UTC) + timedelta(hours=1, minutes=start)
    rows = [
        ComplianceRecord(
            org_id=client.org_id, framework_slug="customs-alcohol", control_id=control, record_type="attestation",
            title=f"{control} {n}", status="complete", created_at=first + timedelta(minutes=n),
        )
        for n in range(count)
    ]  # fmt: skip
    db.add_all(rows)
    db.commit()
    return [str(row.id) for row in rows]


def _records(client, **asked):
    answer = client.get(RECORDS, query_string={"framework": "customs-alcohol", **asked})
    assert answer.status_code == 200, answer.get_json()
    return answer.get_json()


def test_a_busy_check_never_hides_another_checks_records(client, db):
    """CUSTOMS-HISTORY-200: only the newest 200 across all of Customs were sent, so this one had no history."""
    old = _customs(client, status="open")
    many_customs(client, db, 200)
    mine = _records(client, control="record-retention")
    assert [r["id"] for r in mine["records"]] == [old] and mine["records"][0]["closable"]
    assert mine["total_count"] == 1

    everything = _records(client)
    assert len(everything["records"]) == 200 and everything["total_count"] == 201
    assert [r["id"] for r in everything["outstanding"]] == [old]
    assert {c["control_id"]: c["count"] for c in everything["checks"]} == {
        "movement-evidence": 200, "record-retention": 1,
    }  # fmt: skip
    rest = _records(client, before=everything["records"][-1]["id"])
    assert [r["id"] for r in rest["records"]] == [old] and rest["has_more"] is False
    assert rest["outstanding"] == []


def test_every_record_is_reached_once_even_when_one_is_added_meanwhile(client, db):
    ids = many_customs(client, db, 7)
    page = _records(client, limit=3)
    seen = [r["id"] for r in page["records"]]
    many_customs(client, db, 2, start=60)
    while page["has_more"]:
        page = _records(client, limit=3, before=seen[-1])
        seen += [r["id"] for r in page["records"]]
    assert seen == ids[::-1]


def test_a_closed_record_far_back_is_not_outstanding(client, db):
    old = _customs(client, status="open")
    assert _close(client, old).status_code == 201
    many_customs(client, db, 3)
    page = _records(client, limit=2)
    assert page["outstanding"] == [] and page["total_count"] == 4
    assert _records(client, limit=2, before=page["records"][-1]["id"])["records"][-1]["closed"]["note"]


@pytest.mark.parametrize("asked", [{"before": "x"}, {"before": str(uuid4())}, {"limit": 0}, {"limit": 201}])
def test_a_page_that_cannot_be_given_is_refused(client, asked):
    _customs(client)
    assert client.get(RECORDS, query_string=asked).status_code == 400


def test_the_audit_pack_holds_every_record(client, db):
    many_customs(client, db, 230)
    made = client.post("/api/compliant/reports/customs-alcohol", json={})
    assert made.status_code in (200, 201), made.get_json()
    assert len(made.get_json()["report"]["payload"]["records"]) == 230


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


# --- One closure or renewal clears one record, whatever programme or check it is about (MR 1062 review) ---


def _about(day, control="registration-scope", framework=NP3, **more):
    return _record(day, control_id=control, framework_slug=framework, **more)


LOT_A, LOT_B = {"lot_id": "a"}, {"lot_id": "b"}


@pytest.mark.parametrize(
    ("other", "replaces"),
    [
        (_about(2, due=AHEAD, details=LOT_A), True),
        (_about(2, due=AHEAD, details=LOT_B), False),
        (_about(2, due=AHEAD), False),
        (_about(2, due=AHEAD, details=LOT_A, framework="np2-food-control"), False),
        (_about(2, due=AHEAD, details=LOT_A, control="labelling"), False),
    ],
)
def test_only_the_same_thing_renews_a_lapsed_record(other, replaces):
    lapsed = _about(1, due=PAST, details=LOT_A)
    after = settle([lapsed, other], TODAY)
    assert (after.lapsed == []) is replaces
    assert after.closable(lapsed) is not replaces  # a lot that's sold is never renewed, so a person can close it


def test_closing_one_record_leaves_a_lapsed_one_lapsed():
    lapsed, opened = _record(1, due=PAST), _record(2, status="open")
    assert settle([lapsed, opened, _closes(opened, 3)], TODAY).lapsed == [lapsed]


def test_the_person_who_typed_two_certificates_in_does_not_make_them_one():
    typist = uuid4()
    ana = _record(1, due=PAST, kind="competency", title="Ana", owner_user_id=typist)
    bo = _record(2, due=AHEAD, kind="competency", title="Bo", owner_user_id=typist)
    assert settle([ana, bo], TODAY).lapsed == [ana]


def _control(client, framework, control_id):
    frameworks = client.get("/api/compliant/overview").get_json()["frameworks"]
    controls = next(f for f in frameworks if f["slug"] == framework)["controls"]
    return next(c for c in controls if c["control_id"] == control_id)


def _add(client, framework, control_id, **more):
    body = {"framework_slug": framework, "control_id": control_id, "record_type": "attestation", "title": "Proof"}
    done = client.post(RECORDS, json=body | {"evidence_reference": "Drive"} | more)
    assert done.status_code == 201, done.get_json()
    return done.get_json()["record"]["id"]


def _programme(client, slug):
    settings = {"food_control_programme": slug, "alcohol_product_types": ["spirits"]}
    assert client.put("/api/compliant/profile", json={"enabled": True, "settings": settings}).status_code == 200


def _shared_controls():
    from itertools import permutations

    from app.features.compliant.modules.nz_alcohol.catalogue import NZ_ALCOHOL_FRAMEWORKS

    controls = {f["slug"]: {c for c, _ in f["controls"]} for f in NZ_ALCOHOL_FRAMEWORKS}
    names = ("np1", "np2", "np3")
    return [
        (one, other, min(shared))
        for one, other in permutations(names, 2)
        if (shared := (controls[f"{one}-food-control"] & controls[f"{other}-food-control"]) - {"staff-competency"})
    ]


@pytest.mark.parametrize(("one", "other", "control"), _shared_controls())
def test_one_programmes_proof_never_counts_for_another(client, db, one, other, control):
    _programme(client, one)
    _lapse(db, _add(client, f"{one}-food-control", control))
    _programme(client, other)
    assert _control(client, f"{other}-food-control", control)["state"] == "setup"  # nor does its lapse
    _add(client, f"{other}-food-control", control)
    assert _control(client, f"{other}-food-control", control)["state"] == "compliant"
    _programme(client, one)
    assert _control(client, f"{one}-food-control", control)["state"] == "attention"


def _declare(client, litres, **more):
    period = {"record_type": "reading", "period_start": "2026-11-01", "period_end": "2026-11-30"}
    return _add(client, "customs-alcohol", "reconciliation", **period, declared_litres_of_alcohol=litres, **more)


@pytest.fixture
def customs_reads(client, monkeypatch):
    """What the reconciliation check says when biz-e works out 100 litres of alcohol."""
    from app.features.compliant.service import ComplianceService

    live = {
        "production_litres_of_alcohol": "100", "wastage_litres_of_alcohol": "0", "profiled_product_count": 1,
        "unprofiled_movement_count": 0, "unsupported_unit_movement_count": 0,
    }  # fmt: skip
    monkeypatch.setattr(ComplianceService, "customs_reconciliation", lambda self, org_id: live)

    def state():
        control = _control(client, "customs-alcohol", "reconciliation")
        return control["state"], control["reason"]

    return state


TEN_LITRES_OUT = ("attention", "Declared LAL differs from calculated LAL by 10")


@pytest.mark.parametrize("status", ["failed", "open"])
def test_closing_a_declaration_never_hides_a_customs_difference(client, customs_reads, status):
    # Closed with nothing else declared: what was declared still differs.
    only = _declare(client, "90", status=status)
    assert _close(client, only).status_code == 201
    assert customs_reads() == TEN_LITRES_OUT
    # A completed declaration that differs isn't covered by a closed one that agrees.
    _declare(client, "90")
    assert _close(client, _declare(client, "100", status=status)).status_code == 201
    assert customs_reads() == TEN_LITRES_OUT
    _declare(client, "100")
    assert customs_reads()[0] == "compliant"


def test_a_review_date_passing_never_hides_a_customs_difference(client, db, customs_reads):
    _declare(client, "100", due_date=(date.today() + timedelta(days=10)).isoformat())
    newest = _declare(client, "90", due_date=date.today().isoformat())
    assert customs_reads() == TEN_LITRES_OUT
    _lapse(db, newest)  # only the date moves on: nothing new was declared
    assert customs_reads() == TEN_LITRES_OUT
    _declare(client, "100")
    assert customs_reads()[0] == "compliant"


def test_two_open_records_without_a_reading_exceed_no_limit(client):
    for _ in range(2):
        _customs(client, status="open")
    assert _customs_state(client) == ("attention", "Open or failed record")


def _licensing(client, db, control):
    from app.features.compliant.modules.nz_alcohol import licensing

    db.expire_all()
    return next(c for c in licensing.checks(db, client.org_id, date.today()) if c["control_id"] == control)["state"]


def test_licensing_clears_an_open_record_once_closed_and_not_before(client, db):
    check = ("liquor-licence", "licence-conditions")
    opened = _add(client, *check, status="open", due_date=date.today().isoformat())
    _lapse(db, opened)
    _add(client, *check)  # a good record since doesn't deal with it
    assert _licensing(client, db, check[1]) == "attention"
    assert _close(client, opened).status_code == 201
    assert _licensing(client, db, check[1]) == "current"


def test_licensing_register_does_not_hide_an_open_record(client, db):
    from app.features.compliant.modules.nz_alcohol.licensing import derived_control_state

    check = ("liquor-licence", "licence-scope")
    assert derived_control_state(db, client.org_id, check[1], date.today()) is not None
    opened = _add(client, *check, status="open")
    assert _licensing(client, db, check[1]) == "attention"
    assert _close(client, opened).status_code == 201
    assert _licensing(client, db, check[1]) == "setup"


def test_the_evidence_pdf_shows_how_a_certificate_was_closed(client, db):
    from app.features.compliant.np3_pack import current_pack_pdf

    def pack():
        pages = PdfReader(BytesIO(current_pack_pdf(db, client.org_id))).pages
        return " ".join("".join(page.extract_text() for page in pages).split())

    due = {"record_type": "competency", "due_date": date.today().isoformat()}
    certificate = _add(client, NP3, "staff-competency", title="Ana food safety certificate", **due)
    _lapse(db, certificate)
    assert _close(client, certificate, "Ana has left the business").status_code == 201
    assert "Ana food safety certificate" in pack() and "Ana has left the business" in pack()
    # With a training table on the page as well.
    from app.features.compliant.modules.nz_alcohol.np3_audit import NP3_TRAINING_CATEGORIES

    fields = {"event_date": date.today().isoformat(), "employee_name": "Bo Li"}
    fields["training_topic"] = NP3_TRAINING_CATEGORIES[0][0]
    done = client.post(f"{NP3_AUDIT}/checks/staff-competency/logs", json={"fields": fields})
    assert done.status_code == 201, done.get_json()
    text = pack()
    assert "Bo Li" in text and "Ana has left the business" in text


def test_a_closure_is_not_counted_or_exported_as_another_record(client):
    opened = _customs(client, status="open", title="Seal broken")
    assert _close(client, opened, "Seal replaced").status_code == 201
    listed = client.get(f"{RECORDS}?framework=customs-alcohol").get_json()
    assert listed["total_count"] == len(listed["records"]) == 1

    made = client.post("/api/compliant/reports/customs-alcohol", json={"period_start": "2026-01-01"})
    assert made.status_code == 201, made.get_json()
    (record,) = made.get_json()["report"]["payload"]["records"]
    assert (record["id"], record["closed"]["note"]) == (opened, "Seal replaced")
    page, sheet = (
        client.get(f"/api/compliant/reports/{made.get_json()['report']['report_id']}?format={kind}").get_data(True)
        for kind in ("html", "csv")
    )
    for text in (page, sheet):
        assert "Seal broken" in text and "Seal replaced" in text and "Closed: Seal broken" not in text


def test_a_file_cannot_be_put_on_a_closure(client, db):
    opened = _add(client, NP3, "registration-scope", status="open")
    closing_id = _close(client, opened).get_json()["record"]["id"]
    files = f"{NP3_AUDIT}/records/{closing_id}/files"
    sent = {"file": (BytesIO(b"%PDF-1.4 x"), "x.pdf")}
    assert client.post(files, data=sent, content_type="multipart/form-data").status_code == 404
