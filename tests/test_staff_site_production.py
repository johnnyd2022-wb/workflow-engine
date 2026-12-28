"""Recording production for someone limited to some sites (S2S-SITES-STAFF): they start batches at their own sites,
record the steps of batches there, and see nothing of a batch anywhere else.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.execution import Execution
from app.core.db.models.execution_evidence import ExecutionEvidence
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.org_role import OrgRole
from app.core.db.models.process import Process
from app.core.db.models.process_step_document import ProcessStepDocument
from app.core.db.models.site import Site
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.core.security.staff_site_roles import lock_role_administration, replace_site_config
from app.core.security.staff_site_scope import load_staff_site_scope
from app.features.execution import record_step, site_production
from app.features.inventory.site_recording import chosen_site
from tests.factories import InventoryItemFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_staff_site_recording import _blocked
from tests.test_staff_site_roles import _person
from tests.test_staff_site_stock import PAGE, _staff, switched_on, two_sites  # noqa: F401

API = "/api/core/executions"
EVIDENCE = "/api/core/evidence"
OPTIONS = "/api/core/record-options"
STOCK = "/api/core/inventory"
LOTS = f"{OPTIONS}/lots"
CHOOSE = "Choose one of your sites."
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"


def _ids(db, execution_id):
    """The batch's steps, in order."""
    rows = db.query(ExecutionStep.id).filter(ExecutionStep.execution_id == UUID(str(execution_id)))
    return [str(row.id) for row in rows.order_by(ExecutionStep.step_number)]


def _start(client, process_id, site=None, **more):
    body = {"process_id": str(process_id), **({"site_id": str(getattr(site, "id", site))} if site else {}), **more}
    return client.post(API, json=body)


def _record(client, execution_id, step_id, inputs=(), outputs=(), data=None, **more):
    return client.post(
        f"{API}/{execution_id}/steps/{step_id}/complete",
        json={
            "actual_inputs": list(inputs),
            "actual_outputs": list(outputs),
            "execution_data": data or {},
            **more,
        },
    )


def _upload(client, execution_id, **more):
    return client.post(
        f"{EVIDENCE}/upload",
        data={"execution_id": str(execution_id), "file": (BytesIO(PNG), "proof.png", "image/png"), **more},
        content_type="multipart/form-data",
    )


@pytest.fixture
def floor(two_sites, db):
    """One workflow of two steps, with a batch at the shed, one at the bond store and one at no site."""
    o, admin, shed, bond, mine, theirs = two_sites
    process_id = admin.post("/api/core/processes", json={"name": "Shed gin"}).get_json()["id"]
    for number, name in ((1, "Steep"), (2, "Bottle")):
        made = admin.post(
            f"/api/core/processes/{process_id}/steps",
            json={
                "step_number": number,
                "name": name,
                "inputs": [{"name": "Juniper", "quantity": "2", "unit": mine.unit}],
                "outputs": [{"name": f"{name}ed gin", "quantity": "10", "unit": "L"}],
            },
        )
        assert made.status_code == 201, made.get_json()
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.OPENING_BALANCE):
        mine.quantity = theirs.quantity = 20
        db.commit()
    here, there, nowhere = (_start(admin, process_id, site).get_json()["id"] for site in (shed, bond, shed))
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    db.execute(text("UPDATE executions SET site_id=NULL WHERE id=:id"), {"id": nowhere})
    db.commit()
    assert db.query(Execution.site_id).filter(Execution.id == UUID(nowhere)).scalar() is None
    yield SimpleNamespace(
        org_id=o.id, admin=admin, shed=shed, bond=bond, mine=mine.id, theirs=theirs.id, unit=mine.unit,
        process_id=process_id, here=here, there=there, nowhere=nowhere,
    )  # fmt: skip
    db.rollback()
    for model in (ExecutionEvidence, ProcessStepDocument):
        db.query(model).filter(model.org_id == o.id).delete(synchronize_session=False)
    db.commit()


def _books(db, org_id):
    """Every lot, batch, step and file: what a refusal must leave alone."""
    db.expire_all()
    db.rollback()
    return (
        set(db.query(InventoryItem.id, InventoryItem.site_id, InventoryItem.quantity).filter_by(org_id=org_id)),
        set(db.query(Execution.id, Execution.site_id, Execution.status).filter_by(org_id=org_id)),
        set(db.query(ExecutionStep.id, ExecutionStep.status).filter_by(org_id=org_id)),
        set(db.query(ExecutionEvidence.id, ExecutionEvidence.evidence_status).filter_by(org_id=org_id)),
    )


def _used(floor, lot=None, quantity="2", **more):
    return {
        "name": "Juniper",
        "inventory_item_id": str(lot or floor.mine),
        "quantity": quantity,
        "unit": floor.unit,
        **more,
    }


def _made(**more):
    return {"name": "Steeped gin", "quantity": "10", "unit": "L", **more}


# ---- starting a batch ------------------------------------------------------------------------------------------


def test_a_batch_starts_at_their_site(floor, db, flask_app, switched_on):
    """Named or, with one site, left out: never the business's default site."""
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    for site in (floor.shed, None):
        made = _start(staff, floor.process_id, site)
        assert made.status_code == 201, made.get_json()
        assert db.query(Execution.site_id).filter(Execution.id == UUID(made.get_json()["id"])).scalar() == floor.shed.id


def test_with_two_sites_a_batch_says_which(floor, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed, floor.bond)
    before = _books(db, floor.org_id)
    refused = _start(staff, floor.process_id)
    assert (refused.status_code, refused.get_json()) == (400, {"error": CHOOSE})
    assert _books(db, floor.org_id) == before


def test_no_batch_starts_at_a_site_that_is_not_theirs(floor, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    before = _books(db, floor.org_id)
    answers = {
        (r.status_code, r.get_data(as_text=True))
        for r in (_start(staff, floor.process_id, s) for s in (floor.bond, uuid4()))
    }
    assert answers == {(400, '{"error":"' + CHOOSE + '"}\n')}
    assert _books(db, floor.org_id) == before


# ---- a batch anywhere else -------------------------------------------------------------------------------------


def test_a_batch_elsewhere_is_as_if_it_did_not_exist(floor, db, flask_app, switched_on, monkeypatch):
    """Another site's, one with no site, and an unknown id: one answer, and nothing written, wherever it is asked."""
    # Their own batches say how many seconds they have waited, so a tick between two answers would tell them apart.
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime.now(UTC)
    monkeypatch.setattr(record_step, "datetime", clock)
    evidence = _upload(floor.admin, floor.there).get_json()["id"]
    loose = _upload(floor.admin, floor.nowhere).get_json()["id"]
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    before = _books(db, floor.org_id)
    here_step, there_step, nowhere_step = (_ids(db, b)[0] for b in (floor.here, floor.there, floor.nowhere))
    batches = [(floor.there, there_step), (floor.nowhere, nowhere_step), (str(uuid4()), str(uuid4()))]
    asked = {
        "batch": (404, [staff.get(f"{API}/{b}") for b, _ in batches]),
        "with workflow": (404, [staff.get(f"{API}/{b}/with-process") for b, _ in batches]),
        # Its own step, and a step of another batch under one of theirs.
        "record": (404, [_record(staff, b, s, [_used(floor)], [_made()]) for b, s in batches]),
        "record under theirs": (404, [_record(staff, floor.here, s, [_used(floor)]) for _, s in batches]),
        "record their step under it": (404, [_record(staff, b, here_step) for b, _ in batches]),
        "say what isn't allowed": (404, [_record(staff, b, s, [{"item_id": "x"}]) for b, s in batches]),
        "upload": (404, [_upload(staff, b) for b, _ in batches]),
        "files": (200, [staff.get(f"{EVIDENCE}/list?execution_id={b}") for b, _ in batches]),
        "download": (404, [staff.get(f"{EVIDENCE}/{e}/download") for e in (evidence, loose, uuid4())]),
        "delete": (404, [staff.delete(f"{EVIDENCE}/{e}") for e in (evidence, loose, uuid4())]),
        "just recorded": (200, [staff.get(f"{OPTIONS}?recorded={b}") for b, _ in batches]),
        "lots for it": (200, [staff.get(f"{LOTS}?for_batch={b}") for b, _ in batches]),
    }
    for what, (status, answers) in asked.items():
        assert {r.status_code for r in answers} == {status}, what
        assert len({r.get_data(as_text=True) for r in answers}) == 1, what
    assert asked["files"][1][0].get_json() == {"evidence": []}
    assert asked["lots for it"][1][0].get_json()["inventory_items"] == []
    assert asked["just recorded"][1][0].get_json()["recorded"] is None
    assert _books(db, floor.org_id) == before


# ---- the record page and its lists -----------------------------------------------------------------------------


def test_the_lists_count_their_batches_alone(floor, db, flask_app, switched_on):
    db.query(Execution).filter(Execution.id == UUID(floor.there)).update(
        {"started_at": datetime.now(UTC) + timedelta(days=1)}, synchronize_session=False
    )
    db.commit()
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    body = staff.get(f"{OPTIONS}?recorded={floor.here}").get_json()
    assert [b["execution_id"] for b in body["batches"]] == [floor.here] and body["batches_total"] == 1
    assert body["recorded"]["batch"]["execution_id"] == floor.here
    (workflow,) = body["workflows"]
    started = db.query(Execution.started_at).filter(Execution.id == UUID(floor.here)).scalar()
    assert (workflow["in_flight"], datetime.fromisoformat(workflow["last_started_at"])) == (1, started)
    for other in (floor.there, floor.nowhere):
        assert other not in staff.get(OPTIONS).get_data(as_text=True)
    # Someone at every site is told of all three.
    everything = floor.admin.get(OPTIONS).get_json()
    assert everything["batches_total"] == 3 and everything["workflows"][0]["in_flight"] == 3


def test_a_workflow_only_used_elsewhere_can_be_started_and_says_nothing_of_it(floor, db, flask_app, switched_on):
    cellar = Site(org_id=floor.org_id, name=f"C-{uuid4()}")
    db.add(cellar)
    db.commit()
    staff, _, _ = _staff(flask_app, floor.admin, cellar)
    body = staff.get(OPTIONS).get_json()
    assert body["batches"] == [] and body["batches_total"] == 0
    (workflow,) = body["workflows"]
    assert (workflow["name"], workflow["in_flight"], workflow["last_started_at"]) == ("Shed gin", 0, None)


def test_the_pages_open_and_lead_only_where_they_can_go(floor, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed, floor.bond)
    assert staff.get("/core/record", headers=PAGE).status_code == 200
    step = staff.get(f"/api/core/processes/{floor.process_id}").get_json()["steps"][0]["id"]
    start = f"/core/flows/batches/start?id={floor.process_id}"
    for url in (f"{start}&draft=1&step_id={step}", f"{start}&execution_id={floor.here}&return_to=/core/flows"):
        page = staff.get(url, headers=PAGE)
        html = page.get_data(as_text=True)
        assert page.status_code == 200 and 'returnTo: "/core/record"' in html and "limitedToSites: true" in html
        assert ("data-batch-site" in html) is ("draft" in url)  # where a batch is made is asked once, as it starts
        assert '<a href="/core">' not in html
    everyone = floor.admin.get(f"{start}&draft=1&step_id={step}", headers=PAGE).get_data(as_text=True)
    assert "data-batch-site" not in everyone and "limitedToSites: false" in everyone
    assert 'href="/core/record"' in staff.get("/core/inventory/view", headers=PAGE).get_data(as_text=True)


# ---- what a batch and its workflow tell them -------------------------------------------------------------------


def test_a_batch_tells_them_which_step_is_next_and_not_what_was_recorded(floor, db, flask_app, switched_on):
    done = _record(floor.admin, floor.here, _ids(db, floor.here)[0], [_used(floor)], [_made()], {"Note": "Secret note"})
    assert done.status_code == 200, done.get_json()
    assert _upload(floor.admin, floor.here).status_code == 201
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    alone = staff.get(f"{API}/{floor.here}")
    both = staff.get(f"{API}/{floor.here}/with-process").get_json()
    batch = alone.get_json()
    assert batch == both["execution"]
    assert set(batch) == {
        "id", "process_id", "product_image_url", "status", "started_at", "completed_at", "execution_steps",
    }  # fmt: skip
    assert [(s["step_name"], s["status"]) for s in batch["execution_steps"]] == [
        ("Steep", "completed"),
        ("Bottle", "ready"),
    ]
    assert set(batch["execution_steps"][0]) == {
        "id", "step_id", "step_number", "status", "started_at", "completed_at", "step_name",
    }  # fmt: skip
    assert "Secret note" not in alone.get_data(as_text=True)
    assert "Secret note" in floor.admin.get(f"{API}/{floor.here}").get_data(as_text=True)


def test_a_workflow_shows_its_steps_and_no_other_settings(floor, db, flask_app, switched_on):
    kept = {"fifo_auto_select": True}
    db.get(Process, UUID(str(floor.process_id))).settings = {**kept, "secret": 1}
    db.commit()
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    alone = staff.get(f"/api/core/processes/{floor.process_id}").get_json()
    assert alone == staff.get(f"{API}/{floor.here}/with-process").get_json()["process"]
    assert [s["name"] for s in alone["steps"]] == ["Steep", "Bottle"]
    assert alone["settings"] == kept and alone["product_image_url"] is None


def test_they_read_a_steps_instructions(floor, flask_app, switched_on):
    step = floor.admin.get(f"/api/core/processes/{floor.process_id}").get_json()["steps"][0]["id"]
    written = {"process_id": floor.process_id, "step_id": step, "title": "How to steep", "content_markdown": "Slowly."}
    assert floor.admin.post("/api/core/process-docs/inline", json=written).status_code in (200, 201)
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    (doc,) = staff.get(f"/api/core/process-docs/{step}").get_json()["documents"]
    assert (doc["title"], doc["content_markdown"]) == ("How to steep", "Slowly.")
    assert staff.post("/api/core/process-docs/inline", json=written).status_code == 403


# ---- the lots to pick from -------------------------------------------------------------------------------------


def test_the_picker_offers_lots_where_the_batch_is_made(floor, db, flask_app, switched_on):
    """Even to someone who works at both: a batch can only use what is at its own site."""
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed, floor.bond)

    def offered(query):
        return {line["id"] for line in staff.get(f"{LOTS}?{query}").get_json()["inventory_items"]}

    assert offered(f"for_batch={floor.here}") == {str(floor.mine)}
    assert offered(f"for_batch={floor.there}") == {str(floor.theirs)}
    assert offered(f"for_batch=new&site_id={floor.shed.id}") == {str(floor.mine)}
    assert offered("for_batch=new") == {str(floor.mine), str(floor.theirs)}


def test_the_picker_says_what_is_past_its_date_or_not_ready(floor, db, flask_app, switched_on):
    good, last_day, old = (
        InventoryItemFactory(org_id=floor.org_id, site_id=floor.shed.id, name=name, expiry_date=when)
        for name, when in (
            ("Good", date.today() + timedelta(days=9)),
            ("Last day", date.today()),
            ("Old", date.today() - timedelta(days=1)),
        )
    )
    ready = (datetime.now(UTC) + timedelta(days=5)).isoformat()
    young = InventoryItemFactory(
        org_id=floor.org_id, site_id=floor.shed.id, name="Young", extra_data={"ready_date_actual": {"date": ready}}
    )
    db.commit()
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    lines = {line["id"]: line for line in staff.get(f"{LOTS}?for_batch=new").get_json()["inventory_items"]}
    assert {i for i, line in lines.items() if line["expired"]} == {str(old.id)}
    warned = {
        i: [f["check_id"] for f in line["system_findings"]] for i, line in lines.items() if line["system_findings"]
    }
    assert warned == {str(young.id): ["output_ready_date"]}
    assert {str(good.id), str(last_day.id)} <= set(lines)
    plain = {line["id"]: line for line in staff.get(STOCK).get_json()["inventory_items"]}
    assert plain[str(young.id)]["system_findings"] == [] and "expired" not in plain[str(old.id)]


def test_the_picker_says_which_goods_belong_to_a_customer(floor, flask_app, switched_on, monkeypatch):
    from app.features.inventory import site_stock

    asked = []

    def refused(_db, org_id, item_ids, execution_id):
        asked.append((org_id, list(item_ids), execution_id))
        return {floor.mine: "Theirs alone"}

    monkeypatch.setattr(site_stock, "refused_goods", refused)
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    (line,) = staff.get(f"{LOTS}?for_batch={floor.here}").get_json()["inventory_items"]
    assert line["input_block_reason"] == "Theirs alone"
    assert asked == [(floor.org_id, [floor.mine], UUID(floor.here))]


# ---- recording a step ------------------------------------------------------------------------------------------


def test_they_record_a_step_and_what_it_made_is_at_their_site(floor, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    first, second = _ids(db, floor.here)
    done = _record(staff, floor.here, first, [_used(floor)], [_made(library_remainder_ml=None)], {"Note": "Fine"})
    assert done.status_code == 200, done.get_json()
    db.expire_all()
    assert Decimal(db.get(InventoryItem, floor.mine).quantity) == 18
    (gin,) = db.query(InventoryItem).filter_by(org_id=floor.org_id, name="Steeped gin").all()
    assert (gin.site_id, Decimal(gin.quantity), gin.source_execution_id) == (floor.shed.id, 10, UUID(floor.here))
    assert staff.get(OPTIONS).get_json()["batches"][0]["step_name"] == "Bottle"
    # Typing how much, with no lot picked, is how a step that doesn't track its inputs is recorded.
    assert _record(staff, floor.here, second, [{"name": "Water", "quantity": 1, "unit": "L"}]).status_code == 200
    assert staff.get(f"{OPTIONS}?recorded={floor.here}").get_json()["recorded"]["finished"] is True


def test_a_step_cannot_use_a_lot_from_another_site(floor, db, flask_app, switched_on):
    """Not even one of their own other sites; and a lot elsewhere answers as an unknown one does."""
    before = _books(db, floor.org_id)
    step = _ids(db, floor.here)[0]
    for sites in ((floor.shed,), (floor.shed, floor.bond)):
        staff, _, _ = _staff(flask_app, floor.admin, *sites)
        answers = {
            (r.status_code, r.get_data(as_text=True))
            for r in (_record(staff, floor.here, step, [_used(floor, lot)]) for lot in (floor.theirs, uuid4()))
        }
        assert len(answers) == 1 and answers.pop()[0] == 400
    assert _books(db, floor.org_id) == before


@pytest.mark.parametrize(
    "inputs, outputs, data",
    [
        ([{"item_id": "THEIRS", "name": "Juniper", "quantity": 1, "unit": "kg"}], [], {}),
        (["Juniper"], [], {}),
        ([], [{"name": "Gin", "quantity": 1, "unit": "L", "untracked_item_id": "MINE"}], {}),
        ([], [{"name": "Gin", "quantity": 1, "unit": "L", "inventory_item_id": "THEIRS"}], {}),
        ([], [{"name": "Gin", "quantity": 1, "unit": "L", "item_id": "THEIRS"}], {}),
        ([], ["Gin"], {}),
        ([], [], {"evidence_ids": ["THEIRS"]}),
    ],
)
def test_nothing_else_can_ride_along_with_a_step(floor, db, flask_app, switched_on, inputs, outputs, data):
    """Each of these names a lot or a file the site check doesn't look at."""
    names = {"THEIRS": str(floor.theirs), "MINE": str(floor.mine)}
    inputs, outputs = (
        [{k: names.get(v, v) for k, v in e.items()} if isinstance(e, dict) else e for e in entries]
        for entries in (inputs, outputs)
    )
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    before = _books(db, floor.org_id)
    refused = _record(staff, floor.here, _ids(db, floor.here)[0], inputs, outputs, data)
    assert refused.status_code == 400
    assert refused.get_json() == {"error": "Your role can only record what a step used and made at your site."}
    assert _books(db, floor.org_id) == before


def test_an_archived_site_or_sites_switched_off_take_no_more_records(floor, db, flask_app, switched_on):
    evidence = _upload(floor.admin, floor.here).get_json()["id"]
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    before = _books(db, floor.org_id)
    step = _ids(db, floor.here)[0]
    for change in ("UPDATE sites SET is_active=false WHERE id=:site", "UPDATE organisations SET multiple_sites_enabled=false WHERE id=:org"):  # fmt: skip
        db.execute(
            text(change), {k: v for k, v in (("site", floor.shed.id), ("org", floor.org_id)) if f":{k}" in change}
        )
        db.commit()
        for refused in (
            _start(staff, floor.process_id, floor.shed),
            _record(staff, floor.here, step, [_used(floor)], [_made()]),
            _upload(staff, floor.here),
            staff.delete(f"{EVIDENCE}/{evidence}"),
        ):
            assert refused.status_code == 400, refused.get_json()
        assert _books(db, floor.org_id) == before


# ---- evidence --------------------------------------------------------------------------------------------------


def test_they_add_read_and_remove_files_on_their_batch(floor, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    assert staff.get(f"{EVIDENCE}/config").get_json()["max_file_size_bytes"] > 0
    added = _upload(staff, floor.here)
    assert added.status_code == 201, added.get_json()
    file_id = added.get_json()["id"]
    assert [e["id"] for e in staff.get(f"{EVIDENCE}/list?execution_id={floor.here}").get_json()["evidence"]] == [
        file_id
    ]
    assert staff.get(f"{EVIDENCE}/{file_id}/download").data == PNG
    assert staff.delete(f"{EVIDENCE}/{file_id}").status_code == 200
    assert staff.get(f"{EVIDENCE}/list?execution_id={floor.here}").get_json()["evidence"] == []


def test_a_file_for_a_batch_that_isnt_theirs_is_never_read(floor, db, flask_app, switched_on, monkeypatch):
    from app.features.execution.evidence import evidence_routes

    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    read = []
    monkeypatch.setattr(
        evidence_routes, "validate_file_streaming", lambda: read.append(1) or (False, "no", *[None] * 4)
    )
    assert _upload(staff, floor.there).status_code == 404 and read == []
    assert _upload(staff, floor.here).status_code == 400 and read == [1]


def test_a_site_lost_while_a_file_uploads_keeps_the_file_out(floor, db, flask_app, switched_on, monkeypatch, tmp_path):
    """The file is read before the lock, so their sites are read again under it."""
    from app.features.execution.evidence import evidence_routes

    staff, _, role = _staff(flask_app, floor.admin, floor.shed)
    kept = tmp_path / "upload"
    kept.write_bytes(PNG)

    def slow_read():
        with Session(db.bind) as other:
            lock_role_administration(other, floor.org_id)
            replace_site_config(other, other.get(OrgRole, UUID(role["id"])), "selected", frozenset([floor.bond.id]))
            other.commit()
        return True, "", str(kept), "image/png", "proof.png", len(PNG)

    monkeypatch.setattr(evidence_routes, "validate_file_streaming", slow_read)
    before = _books(db, floor.org_id)
    refused = _upload(staff, floor.here)
    assert (refused.status_code, refused.get_json()) == (404, {"error": "Execution not found or access denied"})
    assert _books(db, floor.org_id) == before and not kept.exists()


# ---- roles, the switch and everyone else -----------------------------------------------------------------------


def test_recording_works_for_a_role_that_cannot_open_inventory(floor, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed, permissions=["production.view", "production.record"])
    for path in ("/core", "/core/dashboard", "/core/inventory/view"):
        landed = staff.get(path, headers=PAGE, follow_redirects=True)
        assert (landed.request.path, landed.status_code) == ("/core/record", 200), path
    lots = staff.get(f"{LOTS}?for_batch={floor.here}")
    assert [line["id"] for line in lots.get_json()["inventory_items"]] == [str(floor.mine)]
    recorded = _record(staff, floor.here, _ids(db, floor.here)[0], [_used(floor)], [_made()])
    assert recorded.status_code == 200, recorded.get_json()
    # The list that shows everything about stock still needs the permission to see stock.
    assert staff.get(STOCK).status_code == 403


def test_the_lot_list_opens_nothing_for_anyone_else(floor, flask_app, switched_on):
    """Someone at every site keeps the inventory list, and the permission it needs."""
    assert floor.admin.get(LOTS).status_code == 403
    looking, _, _ = _staff(flask_app, floor.admin, floor.shed, permissions=["inventory.view", "production.view"])
    assert looking.get(LOTS).status_code == 403
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed)
    assert staff.get(f"{LOTS}?for_batch=x").status_code == staff.get(f"{LOTS}?site_id=x").status_code == 400


def test_a_role_that_only_looks_records_nothing(floor, db, flask_app, switched_on):
    evidence = _upload(floor.admin, floor.here).get_json()["id"]
    staff, _, _ = _staff(flask_app, floor.admin, floor.shed, permissions=["inventory.view", "production.view"])
    before = _books(db, floor.org_id)
    for refused in (
        _start(staff, floor.process_id, floor.shed),
        _record(staff, floor.here, _ids(db, floor.here)[0]),
        _upload(staff, floor.here),
        staff.delete(f"{EVIDENCE}/{evidence}"),
        staff.get(OPTIONS),
    ):
        assert refused.status_code == 403
    assert _books(db, floor.org_id) == before
    assert "/core/record" not in staff.get("/core/inventory/view", headers=PAGE).get_data(as_text=True)


def test_everyone_else_records_as_before(floor, db, flask_app, switched_on):
    """Someone at every site: any batch, all that was recorded on it, and the default site when none is named."""
    _, email = _person(floor.admin, "member")
    staff = _login(flask_app, email)
    default = db.query(Site.id).filter_by(org_id=floor.org_id, is_default=True).scalar()
    made = _start(staff, floor.process_id).get_json()["id"]
    assert db.query(Execution.site_id).filter(Execution.id == UUID(made)).scalar() == default
    used = [_used(floor, floor.theirs)]
    assert _record(staff, floor.there, _ids(db, floor.there)[0], used, [_made()]).status_code == 200
    step = staff.get(f"{API}/{floor.there}").get_json()["execution_steps"][0]
    assert step["actual_inputs"][0]["inventory_item_id"] == str(floor.theirs)


# ---- a role changed at the same moment -------------------------------------------------------------------------


def _write(session, floor, scope, step_id, action):
    """What each route does under its lock, up to the point where it would write. True when it may."""
    if action == "start":
        try:
            return chosen_site(session, scope, floor.shed_id) == floor.shed_id
        except ValueError as refused:
            assert str(refused) == CHOOSE
            return False
    if action == "file":
        return site_production.locked_own_batch(session, scope, UUID(floor.here)) is not None
    from app.core.db.repositories.execution_repo import ExecutionRepository

    assert site_production.owns_step(session, scope, UUID(floor.here), UUID(step_id))
    step = ExecutionRepository(session).complete_step(
        execution_id=UUID(floor.here), execution_step_id=UUID(step_id), org_id=floor.org_id, commit=False
    )
    theirs = site_production.still_theirs(session, scope, step.execution)
    if not theirs:
        session.rollback()
    return theirs


@pytest.mark.parametrize("action", ["start", "file", "record"])
@pytest.mark.parametrize("change_first", [True, False])
def test_losing_a_site_and_recording_there_take_turns(floor, db, flask_app, switched_on, action, change_first):
    """The request read the person's sites before the change. Whichever takes the lock first finishes first, and a
    record that comes second sees the change."""
    _, person, role = _staff(flask_app, floor.admin, floor.shed)
    floor.shed_id, bond_id, role_id = floor.shed.id, floor.bond.id, UUID(role["id"])
    step_id = _ids(db, floor.here)[0]
    stale = load_staff_site_scope(db, floor.org_id, UUID(person["id"]))
    assert stale.permits(floor.shed_id)
    db.rollback()

    def change(session):
        lock_role_administration(session, floor.org_id)
        replace_site_config(session, session.get(OrgRole, role_id), "selected", frozenset([bond_id]))
        session.flush()

    def record(session):
        return _write(session, floor, stale, step_id, action)

    with Session(db.bind) as first, Session(db.bind) as second, ThreadPoolExecutor(1) as pool:
        steps = (change, record) if change_first else (record, change)
        one = steps[0](first)
        pid = second.scalar(text("SELECT pg_backend_pid()"))

        def later():
            done = steps[1](second)
            second.commit()
            return done

        future = pool.submit(later)
        try:
            waited = _blocked(first, pid)
        finally:
            first.commit()
        two = future.result(timeout=10)
    assert waited
    assert (two if change_first else one) is (not change_first)


def test_a_site_lost_while_a_step_records_takes_the_record_back(floor, db, flask_app, switched_on, monkeypatch):
    """The step is locked before the organisation, so the check that counts comes after both."""
    from app.features.execution import execution_routes

    staff, _, role = _staff(flask_app, floor.admin, floor.shed)
    real = execution_routes.owns_step

    def then_lose_it(*args):
        theirs = real(*args)
        with Session(db.bind) as other:
            lock_role_administration(other, floor.org_id)
            replace_site_config(other, other.get(OrgRole, UUID(role["id"])), "selected", frozenset([floor.bond.id]))
            other.commit()
        return theirs

    monkeypatch.setattr(execution_routes, "owns_step", then_lose_it)
    before = _books(db, floor.org_id)
    refused = _record(staff, floor.here, _ids(db, floor.here)[0], [_used(floor)], [_made()])
    assert (refused.status_code, refused.get_json()) == (404, {"error": "Execution step not found"})
    assert _books(db, floor.org_id) == before
