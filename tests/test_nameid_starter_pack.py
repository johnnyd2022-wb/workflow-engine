"""NAMEID-STARTER-PACK: a starter pack knows its workflow and final product by id, never by name.

Audit F6 (`.agents/reports/audit/name-as-id-2026-12.md`): applying a pack used to take any workflow
called the pack's name for the pack's own, and required ABV on every output called the pack's
final product name.
"""

import json
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process, ProcessCategory
from app.core.db.models.step import Step
from app.core.db.repositories.process_repo import ProcessRepository
from app.features.compliant.modules.nz_alcohol.workflow_rules import matching_abv_rule, validate_abv_rules
from app.features.compliant.platform.workflow_rules import completion_constraints
from app.features.compliant.service import ComplianceService
from app.features.process_templates.catalog.starter_packs import get_pack
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401 -- fixture re-export

CIDER = get_pack("cider")
APPLY = "/api/core/process-templates/starter-packs/cider/apply"


def _cleanup(db, org_id):
    db.rollback()
    clear_org_synthetic_data(db, org_id)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def org(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    client.put("/api/compliant/profile", json={"enabled": True, "industry_module": "nz_alcohol", "settings": {}})
    yield org, client
    _cleanup(db, org.id)


def _own_workflow(db, org_id, name: str, output_name: str) -> tuple[Process, Step]:
    """A workflow the business made itself, named like the pack and making the pack's product."""
    repo = ProcessRepository(db)
    process = repo.create_process(org_id=org_id, name=name, category=ProcessCategory.MANUFACTURING)
    step = repo.add_step(
        process_id=process.id,
        org_id=org_id,
        step_number=1,
        position=1000,
        name="Our own way",
        inputs=[],
        outputs=[{"id": str(uuid4()), "name": output_name, "quantity": 1, "unit": "units"}],
    )
    db.commit()
    return process, step


def _final_step(db, process_id) -> Step:
    return db.query(Step).filter(Step.process_id == process_id).order_by(Step.position.desc()).first()


def _abv_labels(db, org_id, step_id) -> set[str]:
    return {c.prompt_label for c in completion_constraints(db, org_id, step_id)}


def _rules(db, org_id) -> list[dict]:
    return ComplianceService(db).get_profile(org_id).settings.get("abv_product_rules") or []


def test_a_business_own_workflow_with_the_pack_name_is_never_touched(org, db):
    o, client = org
    own, own_step = _own_workflow(db, o.id, CIDER.name, CIDER.final_output)
    own_settings, own_outputs = dict(own.settings or {}), list(own_step.outputs)

    resp = client.post(APPLY)
    assert resp.status_code == 201, resp.get_json()
    body = resp.get_json()
    assert body["created"] is True and body["process_id"] != str(own.id)
    # The pack's workflow can be told apart from the business's own.
    assert body["process_name"] == f"{CIDER.name} (starter pack)"
    assert db.get(Process, body["process_id"]).name == body["process_name"]

    db.expire_all()
    own = db.get(Process, own.id)
    assert own.name == CIDER.name and (own.settings or {}) == own_settings
    assert db.get(Step, own_step.id).outputs == own_outputs
    # ABV is required on the pack's final product only, not on the business's same-named one.
    assert "ABV (%)" in _abv_labels(db, o.id, _final_step(db, body["process_id"]).id)
    assert "ABV (%)" not in _abv_labels(db, o.id, own_step.id)
    assert not any(r.get("pattern") for r in _rules(db, o.id))

    # And the business's own workflow still isn't the pack's on the next apply.
    again = client.post(APPLY).get_json()
    assert again["created"] is False and again["process_id"] == body["process_id"]


def test_a_second_clash_gets_a_numbered_name(org, db):
    o, client = org
    _own_workflow(db, o.id, CIDER.name, "Ours")
    _own_workflow(db, o.id, f"{CIDER.name} (starter pack)", "Also ours")
    assert client.post(APPLY).get_json()["process_name"] == f"{CIDER.name} (starter pack 2)"


def test_renaming_the_pack_workflow_then_applying_again_makes_no_duplicate(org, db):
    o, client = org
    first = client.post(APPLY).get_json()
    process = db.get(Process, first["process_id"])
    process.name = "Our orchard cider"
    final = _final_step(db, process.id)
    final.outputs = [{**final.outputs[0], "name": "Orchard cider 330ml"}]
    db.commit()

    again = client.post(APPLY)
    assert again.status_code == 200, again.get_json()
    body = again.get_json()
    assert body["created"] is False and body["process_id"] == first["process_id"]
    assert body["process_name"] == "Our orchard cider"
    assert body["compliance_changes"] == []
    assert db.query(Process).filter(Process.org_id == o.id).count() == 1
    # The renamed product is still the one ABV is required on.
    assert "ABV (%)" in _abv_labels(db, o.id, final.id)


def test_the_preset_lands_on_the_created_output_id(org, db):
    o, client = org
    body = client.post(APPLY).get_json()
    process = db.get(Process, body["process_id"])
    final_output_id = _final_step(db, process.id).outputs[0]["id"]
    assert process.settings == {"starter_pack_id": "cider", "starter_pack_final_output_id": final_output_id}
    assert _rules(db, o.id) == [{"match_type": "output", "output_id": final_output_id}]
    assert body["compliance_changes"] == [
        "Added cider to your product types",
        f"ABV is now required on “{CIDER.final_output}”",
    ]


def test_a_removed_final_product_is_not_guessed_at(org, db):
    o, client = org
    profile = ComplianceService(db).get_profile(o.id)
    first = client.post(APPLY).get_json()
    ComplianceService(db).upsert_profile(o.id, {"settings": {**profile.settings, "abv_product_rules": []}})
    final = _final_step(db, first["process_id"])
    final.outputs = [{"id": str(uuid4()), "name": CIDER.final_output, "quantity": 1, "unit": "units"}]
    db.commit()

    again = client.post(APPLY).get_json()
    assert again["created"] is False and again["compliance_changes"] == []
    assert _rules(db, o.id) == []


def test_pack_apply_rolls_back_when_the_preset_cannot_be_saved(org, db):
    o, client = org
    rules = [{"match_type": "contains", "pattern": f"Product {n}"} for n in range(100)]
    endpoint = "/api/compliant/nz-alcohol/abv-rules"
    assert client.put(endpoint, json={"rules": rules}).status_code == 200

    failed = client.post(APPLY)
    assert failed.status_code == 400, failed.get_json()
    assert db.query(Process).filter(Process.org_id == o.id).count() == 0
    assert db.query(Step).filter(Step.org_id == o.id).count() == 0
    assert _rules(db, o.id) == rules

    assert client.put(endpoint, json={"rules": []}).status_code == 200
    assert client.post(APPLY).status_code == 201


def test_different_packs_keep_their_own_presets_in_one_org(org, db):
    o, client = org
    cider = client.post(APPLY)
    beer = client.post("/api/core/process-templates/starter-packs/beer/apply")
    assert cider.status_code == beer.status_code == 201
    output_ids = [_final_step(db, r.get_json()["process_id"]).outputs[0]["id"] for r in (cider, beer)]
    assert len(set(output_ids)) == 2
    assert {r["output_id"] for r in _rules(db, o.id)} == set(output_ids)
    assert set(ComplianceService(db).get_profile(o.id).settings["alcohol_product_types"]) == {"cider", "beer"}


def test_reapply_after_a_later_step_does_not_claim_to_require_abv(org, db):
    o, client = org
    first = client.post(APPLY).get_json()
    process = db.get(Process, first["process_id"])
    final = _final_step(db, process.id)
    assert client.put("/api/compliant/nz-alcohol/abv-rules", json={"rules": []}).status_code == 200
    ProcessRepository(db).add_step(
        process.id, o.id, final.step_number + 1, "Send for dispatch", position=final.position + 1000
    )

    response = client.post(APPLY)
    assert response.status_code == 200 and response.get_json()["compliance_changes"] == []
    assert _rules(db, o.id) == []


def test_another_orgs_pack_workflow_is_not_this_orgs(org, db, flask_app):  # noqa: F811
    o, client = org
    other, other_client = _admin_client(db, flask_app)
    try:
        other_client.put(
            "/api/compliant/profile", json={"enabled": True, "industry_module": "nz_alcohol", "settings": {}}
        )
        theirs = other_client.post(APPLY).get_json()
        ours = client.post(APPLY)
        assert ours.status_code == 201 and ours.get_json()["process_id"] != theirs["process_id"]
        assert ours.get_json()["process_name"] == CIDER.name  # their workflow's name doesn't clash with ours
        their_final = _final_step(db, theirs["process_id"]).outputs[0]["id"]
        assert {"match_type": "output", "output_id": their_final} not in _rules(db, o.id)
    finally:
        _cleanup(db, other.id)


def test_an_output_rule_matches_its_output_and_never_a_namesake():
    wanted, namesake = str(uuid4()), str(uuid4())
    rules = [{"match_type": "output", "output_id": wanted}]
    assert validate_abv_rules(rules) is None
    assert matching_abv_rule("Gin", rules, wanted) == rules[0]
    assert matching_abv_rule("Gin", rules, namesake) is None
    assert matching_abv_rule("Gin", rules) is None
    assert validate_abv_rules([{"match_type": "output", "output_id": "Gin"}])
    assert validate_abv_rules([{"match_type": "output", "output_id": wanted, "pattern": "Gin"}])
    assert validate_abv_rules(rules + [{"match_type": "output", "output_id": wanted.upper()}])


def test_the_abv_rules_api_keeps_output_rules_and_names_each_candidates_output(org, db):
    o, client = org
    own, own_step = _own_workflow(db, o.id, "Gin", "Gin")
    output_id = own_step.outputs[0]["id"]
    rules = [{"match_type": "output", "output_id": output_id}, {"pattern": "Vodka", "match_type": "exact"}]
    resp = client.put("/api/compliant/nz-alcohol/abv-rules", json={"rules": rules})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["rules"] == rules
    candidate = next(c for c in body["candidates"] if c["process_id"] == str(own.id))
    assert candidate["output_id"] == output_id and candidate["matched_rule"] == rules[0]
    assert "ABV (%)" in _abv_labels(db, o.id, own_step.id)
    bad = client.put(
        "/api/compliant/nz-alcohol/abv-rules", json={"rules": [{"match_type": "output", "output_id": "x"}]}
    )
    assert bad.status_code == 400


def test_both_abv_writes_check_output_ownership_and_keep_existing_stale_rules(org, db, flask_app):  # noqa: F811
    o, client = org
    other, _ = _admin_client(db, flask_app)
    try:
        _, foreign = _own_workflow(db, other.id, "Their gin", "Gin")
        _, own = _own_workflow(db, o.id, "Our gin", "Gin")
        valid = {"match_type": "output", "output_id": own.outputs[0]["id"]}
        abv_url = "/api/compliant/nz-alcohol/abv-rules"
        profile_url = "/api/compliant/profile"
        assert client.put(abv_url, json={"rules": [valid]}).status_code == 200

        for output_id in (foreign.outputs[0]["id"], str(uuid4())):
            unrelated = {"match_type": "output", "output_id": output_id}
            for endpoint, payload in (
                (abv_url, {"rules": [unrelated]}),
                (profile_url, {"settings": {"abv_product_rules": [unrelated]}}),
            ):
                response = client.put(endpoint, json=payload)
                assert response.status_code == 400, response.get_json()
                assert _rules(db, o.id) == [valid]

        own.outputs = []
        db.commit()
        settings = {"alcohol_product_types": ["spirits"]}
        assert client.put(profile_url, json={"settings": settings, "preserve_abv_rules": True}).status_code == 200
        assert _rules(db, o.id) == [valid]
        assert client.put(abv_url, json={"rules": [valid]}).status_code == 200
        assert client.put(profile_url, json={"settings": settings}).status_code == 200
        assert "abv_product_rules" not in ComplianceService(db).get_profile(o.id).settings
    finally:
        _cleanup(db, other.id)


# --- legacy data ----------------------------------------------------------------------------------


def test_migration_marks_only_unambiguous_pack_workflows_and_reverses(db):
    from app.core.db.migrations.versions import nameid_starter_pack_fill_001 as backfill

    suffix = "\n\nCreated from the cider starter pack."
    orgs = {key: uuid4() for key in ("sole", "twins", "own_named", "edited_tail", "already", "no_snapshot")}
    processes: dict[str, object] = {}
    outputs: dict[str, str] = {}

    def settings(conn):
        rows = conn.execute(
            text("SELECT id, settings FROM processes WHERE org_id = ANY(:orgs)"), {"orgs": list(orgs.values())}
        ).all()
        return {pid: s for pid, s in rows}

    db.commit()
    with db.bind.connect() as conn:
        transaction = conn.begin()
        try:
            with Operations.context(MigrationContext.configure(conn)):
                backfill.downgrade()

                seq = dict.fromkeys(orgs, 0)

                def event(key, org_key, correlation, kind, payload):
                    seq[org_key] += 1
                    conn.execute(
                        text(
                            "INSERT INTO entity_events (id,org_id,seq,entity_type,entity_id,event_type,actor_type,"
                            "payload,correlation_id,created_at) VALUES (:id,:org,:seq,'process',:pid,:kind,"
                            "'user',CAST(:payload AS jsonb),:correlation,now())"
                        ),
                        {
                            "id": uuid4(),
                            "org": orgs[org_key],
                            "seq": seq[org_key],
                            "pid": processes[key],
                            "kind": kind,
                            "payload": json.dumps(payload),
                            "correlation": correlation,
                        },
                    )

                def workflow(key, org_key, name, description, last_step="Package", settings="{}"):
                    pid = uuid4()
                    processes[key] = pid
                    conn.execute(
                        text(
                            "INSERT INTO processes (id,org_id,name,description,is_draft,settings,created_at,updated_at)"
                            " VALUES (:id,:org,:name,:d,true,CAST(:s AS jsonb),now(),now())"
                        ),
                        {"id": pid, "org": orgs[org_key], "name": name, "d": description, "s": settings},
                    )
                    for number, step_name in ((1, "Receive fruit or juice"), (2, last_step)):
                        out = str(uuid4())
                        outputs[f"{key}:{number}"] = out
                        conn.execute(
                            text(
                                "INSERT INTO steps (id,process_id,org_id,step_number,position,name,inputs,outputs,"
                                "execution_prompts,created_at,updated_at) VALUES (:id,:p,:org,:n,:pos,:name,"
                                "'[]'::jsonb,CAST(:o AS jsonb),'[]'::jsonb,now(),now())"
                            ),
                            {
                                "id": uuid4(),
                                "p": pid,
                                "org": orgs[org_key],
                                "n": number,
                                "pos": number * 1000,
                                "name": step_name,
                                "o": f'[{{"id": "{out}", "name": "Packaged cider"}}]',
                            },
                        )

                for key, org_id in orgs.items():
                    conn.execute(
                        text(
                            "INSERT INTO organisations (id,name,status,created_at,updated_at) "
                            "VALUES (:id,:name,'ACTIVE',now(),now())"
                        ),
                        {"id": org_id, "name": f"Starter pack migration {key} {org_id}"},
                    )
                workflow("sole", "sole", "Our orchard cider", "Edited description")
                workflow("twin_a", "twins", CIDER.name, CIDER.description + suffix)
                workflow("twin_b", "twins", CIDER.name, CIDER.description + suffix)
                workflow("own_named", "own_named", CIDER.name, CIDER.description + suffix)
                workflow("edited_tail", "edited_tail", CIDER.name, CIDER.description + suffix, last_step="Keg")
                workflow("marked", "already", "Renamed cider", "", settings='{"starter_pack_id": "cider"}')
                workflow("unmarked", "already", CIDER.name, CIDER.description + suffix)
                workflow("no_snapshot", "no_snapshot", CIDER.name, CIDER.description + suffix)

                original_output = str(uuid4())
                for key, org_key, output in (
                    ("sole", "sole", outputs["sole:2"]),
                    ("twin_a", "twins", outputs["twin_a:2"]),
                    ("twin_b", "twins", outputs["twin_b:2"]),
                    ("edited_tail", "edited_tail", original_output),
                    ("unmarked", "already", outputs["unmarked:2"]),
                    ("no_snapshot", "no_snapshot", None),
                ):
                    correlation = uuid4()
                    if output:
                        event(key, org_key, correlation, "process.step_added", {"step": {"outputs": [{"id": output}]}})
                    event(
                        key,
                        org_key,
                        correlation,
                        "process_templates.starter_pack_applied",
                        {"pack_id": "cider", "created": True},
                    )
                event(
                    "own_named",
                    "own_named",
                    uuid4(),
                    "process_templates.starter_pack_applied",
                    {"pack_id": "cider", "created": False},
                )
                conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

                backfill.upgrade()
                expected = {pid: {} for pid in processes.values()}
                expected[processes["marked"]] = {"starter_pack_id": "cider"}
                expected[processes["sole"]] = {
                    "starter_pack_id": "cider",
                    "starter_pack_final_output_id": outputs["sole:2"],
                }
                expected[processes["edited_tail"]] = {
                    "starter_pack_id": "cider",
                    "starter_pack_final_output_id": original_output,
                }
                expected[processes["no_snapshot"]] = {"starter_pack_id": "cider"}
                assert settings(conn) == expected

                backfill.downgrade()
                backfill.upgrade()
                assert settings(conn) == expected

                # A value the app wrote since is kept by the downgrade.
                conn.execute(
                    text(
                        'UPDATE processes SET settings = settings || \'{"starter_pack_final_output_id": "x"}\''
                        " WHERE id = :id"
                    ),
                    {"id": processes["edited_tail"]},
                )
                backfill.downgrade()
                after = settings(conn)
                assert after[processes["sole"]] == {}
                assert after[processes["edited_tail"]]["starter_pack_final_output_id"] == "x"
                assert after[processes["marked"]] == {"starter_pack_id": "cider"}
                backfill.upgrade()
        finally:
            transaction.rollback()
