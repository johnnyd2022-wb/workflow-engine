"""The Whistlebird load selects its organisation and its workflows by id, never by name.

NAMEID-SCRIPTS-ORG-BY-NAME (audit `.agents/reports/audit/name-as-id-2026-12.md`, F9). These
run the real script functions against throwaway orgs in the test database: renaming the org
or a workflow in the app must never make a re-run create a second one, another org that
holds the old name must never be touched, and an ambiguous legacy workflow must stop the run
rather than be guessed.
"""

import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.db.models.organisation import Organisation
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.process_repo import ProcessRepository
from tests.factories import OrganisationFactory

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import whistlebird_migration as wm  # noqa: E402


def _url(db) -> str:
    return db.get_bind().url.render_as_string(hide_password=False)


def _delete_org(db, org_id) -> None:
    db.rollback()
    for table in wm.RESET_TABLES:
        db.execute(text(f"DELETE FROM {wm._identifier(table)} WHERE org_id = :org"), {"org": org_id})
    db.execute(text("DELETE FROM users WHERE org_id = :org"), {"org": org_id})
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def orgs(db):
    """Two throwaway tenants: the load's target and a neighbour that must never be written."""
    target, neighbour = OrganisationFactory(), OrganisationFactory()
    db.commit()
    try:
        yield target, neighbour
    finally:
        _delete_org(db, target.id)
        _delete_org(db, neighbour.id)


def _processes(db, org_id) -> list[tuple]:
    return db.execute(
        text("SELECT id, name, settings ->> :s FROM processes WHERE org_id = :org ORDER BY name"),
        {"s": wm.WORKFLOW_KEY_SETTING, "org": org_id},
    ).all()


def _rename_org(db, org_id, name) -> None:
    db.execute(text("UPDATE organisations SET name = :n WHERE id = :id"), {"n": name, "id": org_id})
    db.commit()


def test_every_created_workflow_carries_its_migration_key(db, orgs):
    target, _neighbour = orgs

    report = wm.setup_product_workflows(_url(db), str(target.id))

    assert sorted(report["created"]) == sorted(wm.PRODUCT_WORKFLOWS)
    assert {key for _id, _name, key in _processes(db, target.id)} == set(wm.WORKFLOW_KEYS.values())


def test_rerun_after_renaming_the_org_and_a_workflow_creates_nothing_new(db, orgs):
    target, neighbour = orgs
    url = _url(db)
    wm.setup_product_workflows(url, target.id)
    before = _processes(db, target.id)
    wildflower_id = wm.workflow_process_ids(db, target.id)[wm.WILDFLOWER_WORKFLOW]

    old_name = target.name
    _rename_org(db, target.id, f"Whistlebird Distillery {uuid4().hex[:8]}")
    # The neighbour now holds the target's old name: a name lookup would pick it.
    _rename_org(db, neighbour.id, old_name)
    db.execute(text("UPDATE processes SET name = 'Wildflower Gin (2026 recipe)' WHERE id = :id"), {"id": wildflower_id})
    db.commit()

    report = wm.setup_product_workflows(url, target.id)

    after = _processes(db, target.id)
    assert report["created"] == []
    assert len(after) == len(before) == len(wm.PRODUCT_WORKFLOWS)
    assert {row[0] for row in after} == {row[0] for row in before}
    # The founder's rename stands, and the workflow is still the one the load uses.
    assert next(row for row in after if row[0] == wildflower_id)[1] == "Wildflower Gin (2026 recipe)"
    assert wm.workflow_process_ids(db, target.id)[wm.WILDFLOWER_WORKFLOW] == wildflower_id
    assert _processes(db, neighbour.id) == []


def test_a_single_untagged_legacy_workflow_is_adopted_not_duplicated(db, orgs):
    target, _neighbour = orgs
    repository = ProcessRepository(db)
    solstice = repository.create_process(org_id=target.id, name=wm.SOLSTICE_WORKFLOW)
    green_gold = repository.create_process(org_id=target.id, name="Green Gold gin")
    db.commit()

    report = wm.setup_product_workflows(_url(db), target.id)

    assert wm.SOLSTICE_WORKFLOW not in report["created"]
    assert wm.GREEN_GOLD_WORKFLOW not in report["created"]
    ids = wm.workflow_process_ids(db, target.id)
    assert ids[wm.SOLSTICE_WORKFLOW] == solstice.id
    assert ids[wm.GREEN_GOLD_WORKFLOW] == green_gold.id
    rows = {row[0]: row for row in _processes(db, target.id)}
    assert rows[green_gold.id][1] == wm.GREEN_GOLD_WORKFLOW  # the one documented legacy rename
    assert len(rows) == len(wm.PRODUCT_WORKFLOWS)


def test_adoption_persists_when_workflow_definitions_need_no_repairs(db, orgs):
    target, _neighbour = orgs
    url = _url(db)
    wm.setup_product_workflows(url, target.id)
    before = wm.workflow_process_ids(db, target.id)
    db.execute(
        text("UPDATE processes SET settings = settings - :key WHERE org_id = :org"),
        {"key": wm.WORKFLOW_KEY_SETTING, "org": target.id},
    )
    db.commit()

    report = wm.setup_product_workflows(url, target.id)

    assert report["created"] == report["inputs_repaired"] == []
    assert wm.workflow_process_ids(db, target.id) == before


def test_ambiguous_untagged_legacy_workflows_refuse_and_write_nothing(db, orgs):
    target, _neighbour = orgs
    repository = ProcessRepository(db)
    repository.create_process(org_id=target.id, name=wm.SOLSTICE_WORKFLOW)
    repository.create_process(org_id=target.id, name=wm.SOLSTICE_WORKFLOW)
    db.commit()
    before = _processes(db, target.id)

    with pytest.raises(wm.TargetOrgError, match="Cannot tell which untagged workflow") as refused:
        wm.setup_product_workflows(_url(db), target.id)

    assert str(refused.value).count(f"'{wm.SOLSTICE_WORKFLOW}' created ") == 2
    assert _processes(db, target.id) == before


def test_two_workflows_carrying_one_key_refuse(db, orgs):
    target, _neighbour = orgs
    wm.setup_product_workflows(_url(db), target.id)
    ProcessRepository(db).create_process(
        org_id=target.id, name="Copy", settings={wm.WORKFLOW_KEY_SETTING: wm.WORKFLOW_KEYS[wm.ROSELLA_WORKFLOW]}
    )
    db.commit()

    with pytest.raises(wm.TargetOrgError, match="More than one workflow"):
        wm.workflow_process_ids(db, target.id)
    with pytest.raises(wm.TargetOrgError, match="More than one workflow"):
        wm.loaded_executions_by_workflow(db, target.id)
    with pytest.raises(wm.TargetOrgError, match="More than one workflow"):
        wm.setup_product_workflows(_url(db), target.id)


def test_executions_are_counted_by_workflow_key_after_a_rename(db, orgs):
    target, neighbour = orgs
    wm.setup_product_workflows(_url(db), target.id)
    wildflower_id = wm.workflow_process_ids(db, target.id)[wm.WILDFLOWER_WORKFLOW]
    ExecutionRepository(db).create_execution(target.id, wildflower_id)
    db.execute(text("UPDATE processes SET name = 'Renamed' WHERE id = :id"), {"id": wildflower_id})
    # A neighbour's untagged process with the load's name is not the load's workflow.
    other = ProcessRepository(db).create_process(org_id=neighbour.id, name=wm.WILDFLOWER_WORKFLOW)
    db.commit()
    ExecutionRepository(db).create_execution(neighbour.id, other.id)

    assert wm.loaded_executions_by_workflow(db, target.id) == {wm.WILDFLOWER_WORKFLOW: 1}
    assert wm.loaded_executions_by_workflow(db, neighbour.id) == {}


def test_missing_org_id_refuses(db, orgs):
    with pytest.raises(wm.TargetOrgError, match="No organisation has id"):
        wm.setup_product_workflows(_url(db), uuid4())


def test_reset_refuses_an_org_that_is_no_longer_the_disposable_tenant(db, orgs, monkeypatch):
    target, neighbour = orgs
    url = _url(db)
    wm.setup_product_workflows(url, target.id)
    wm.setup_product_workflows(url, neighbour.id)
    # The neighbour holds the disposable tenant's name; the target (selected by id) does not.
    monkeypatch.setattr(wm, "WHISTLEBIRD_ORG_NAME", neighbour.name)
    monkeypatch.setenv("WHISTLEBIRD_DISPOSABLE_ORG_ID", str(target.id))

    with pytest.raises(wm.TargetOrgError, match="only permitted on the disposable"):
        wm.reset_target_org(url, target.id)
    with pytest.raises(wm.TargetOrgError, match="configured disposable organisation ID"):
        wm.reset_target_org(url, neighbour.id)
    with pytest.raises(wm.TargetOrgError, match="configured disposable organisation ID"):
        wm.sync_whistlebird_admin_password(url, neighbour.id)
    assert len(_processes(db, target.id)) == len(wm.PRODUCT_WORKFLOWS)
    assert len(_processes(db, neighbour.id)) == len(wm.PRODUCT_WORKFLOWS)

    # Explicitly designating the other disposable test org permits its reset only.
    monkeypatch.setenv("WHISTLEBIRD_DISPOSABLE_ORG_ID", str(neighbour.id))
    report = wm.reset_target_org(url, neighbour.id)
    assert report["org_id"] == str(neighbour.id)
    assert _processes(db, neighbour.id) == []
    assert len(_processes(db, target.id)) == len(wm.PRODUCT_WORKFLOWS)


def test_ensure_with_an_id_uses_that_org_and_without_one_never_reuses_a_name(db, orgs, monkeypatch):
    target, neighbour = orgs
    url = _url(db)
    email = f"wb-admin-{uuid4().hex[:8]}@example.test"
    org_count = db.execute(text("SELECT count(*) FROM organisations")).scalar_one()

    report = wm.ensure_target_org_admin(url, target.id, email, "a-long-test-password")
    assert report == {"org_id": str(target.id), "org_created": False, "admin_created": True}
    assert db.execute(text("SELECT org_id FROM users WHERE email = :e"), {"e": email}).scalar_one() == target.id

    # Without an id the tenant is created by name; an existing org with that name is never reused.
    monkeypatch.setattr(wm, "WHISTLEBIRD_ORG_NAME", neighbour.name)
    with pytest.raises(wm.TargetOrgError, match="already exists; pass its id as --org-id"):
        wm.ensure_target_org_admin(url, None, f"other-{email}", "a-long-test-password")
    assert db.execute(text("SELECT count(*) FROM organisations")).scalar_one() == org_count
    assert db.execute(text("SELECT count(*) FROM users WHERE org_id = :o"), {"o": neighbour.id}).scalar_one() == 0
