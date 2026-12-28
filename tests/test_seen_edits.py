"""TASK-EDIT-SAVES-WHOLE-FORM: an edit form left open must not undo what somebody else saved meanwhile.

The task, supplier and contract forms used to send every field. Fixing a typo in the title of a task that a colleague
had since finished reopened it. A page now sends what changed and what it showed (``app/core/utils/seen_edits.py``).
"""

from decimal import Decimal
from threading import Thread
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.db import engine
from app.core.db.models.core_task import CoreTask
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.supplier import Supplier
from app.core.db.models.task_board_lane import TaskBoardLane
from app.core.db.models.user import UserRole
from app.core.utils.seen_edits import plain
from app.features.crm.models.crm_task import CRMTask
from tests.factories import UserFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture
from tests.test_contract_orders import API, CUSTOMERS, _customer, _login, _order
from tests.test_contract_orders import world as contract_world  # noqa: F401 -- fixture

BOTH = pytest.mark.parametrize("tasks", ["/api/core/tasks", "/api/crm/tasks"], ids=["system", "sales"])


@pytest.fixture
def world(contract_world, db):  # noqa: F811
    yield contract_world
    db.rollback()
    org_ids = [org.id for org in contract_world["orgs"]]
    for model in (CRMTask, CoreTask, TaskBoardLane, Supplier):
        db.query(model).filter(model.org_id.in_(org_ids)).delete(synchronize_session=False)
    db.commit()


def _task(client, tasks, **fields):
    response = client.post(tasks, json={"title": "Ring the bottle store", **fields})
    assert response.status_code == 201, response.get_json()
    return response.get_json()["task"]


def _put(client, tasks, task, **body):
    response = client.put(f"{tasks}/{task['id']}", json=body)
    return response.status_code, response.get_json()


def _whole_form(task, **changes):
    """What the old pages sent on every save."""
    fields = ("title", "description", "due_date", "priority", "status", "assigned_to_user_id")
    return {**{field: task[field] for field in fields}, **changes}


@BOTH
def test_a_page_from_before_this_fix_cannot_reopen_a_finished_task(world, tasks):
    client = world["clients"][0]
    task = _task(client, tasks)
    assert _put(client, tasks, task, status="completed")[0] == 200

    status, body = _put(client, tasks, task, **_whole_form(task, title="Ring the bottle shop"))

    assert (status, body["code"]) == (409, "reload_needed")
    assert "Reload the page" in body["error"] and "Nothing was saved" in body["error"]
    # Choosing to reopen it, on its own, still works: that is what unticking a task sends.
    status, body = _put(client, tasks, task, status="pending")
    assert (status, body["task"]["status"], body["task"]["title"]) == (200, "pending", "Ring the bottle store")


@BOTH
def test_a_title_fix_leaves_a_task_somebody_finished_alone(world, tasks):
    client = world["clients"][0]
    task = _task(client, tasks)
    _put(client, tasks, task, status="completed", description="Rang them, all good")

    status, body = _put(client, tasks, task, title="Ring the bottle shop", seen={"title": task["title"]})

    saved = body["task"]
    assert (status, saved["title"], saved["status"]) == (200, "Ring the bottle shop", "completed")
    assert saved["description"] == "Rang them, all good" and saved["completed_at"]


@BOTH
def test_a_change_over_somebody_elses_says_what_it_is_now_and_can_then_be_saved(world, db, tasks):
    client = world["clients"][0]
    task = _task(client, tasks, due_date="2026-11-20")
    _put(client, tasks, task, status="completed", due_date="2026-12-04")
    mine = {"status": "in_progress", "due_date": "2026-11-27"}

    status, body = _put(client, tasks, task, **mine, seen={"status": "pending", "due_date": "2026-11-20"})

    assert (status, body["code"]) == (409, "changed_elsewhere")
    assert "Status is now Done (it was To do)." in body["error"]
    assert "Due date is now 4 Dec 2026 (it was 20 Nov 2026)." in body["error"]
    assert body["now"] == {"status": "completed", "due_date": "2026-12-04"}
    model = CoreTask if "core" in tasks else CRMTask
    db.expire_all()
    assert db.get(model, UUID(task["id"])).status == "completed", "a refused save writes nothing"
    # Having read that, saving again is a decision.
    status, body = _put(client, tasks, task, **mine, seen=body["now"])
    assert (status, body["task"]["status"], body["task"]["due_date"]) == (200, "in_progress", "2026-11-27")


@BOTH
def test_agreeing_with_somebody_else_is_not_a_clash(world, tasks):
    client = world["clients"][0]
    task = _task(client, tasks)
    _put(client, tasks, task, status="completed")
    status, body = _put(client, tasks, task, status="completed", seen={"status": "pending"})
    assert (status, body["task"]["status"]) == (200, "completed")


@BOTH
def test_a_clash_over_who_does_it_names_people_not_ids(world, db, tasks):
    org, client = world["orgs"][0], world["clients"][0]
    mere = UserFactory(org_id=org.id, first_name="Mere", last_name="Tai", email=f"seen-{uuid4().hex}@example.test")
    sam = UserFactory(org_id=org.id, first_name="Sam", last_name="Lee", email=f"seen-{uuid4().hex}@example.test")
    db.commit()
    task = _task(client, tasks)
    _put(client, tasks, task, assigned_to_user_id=str(mere.id))

    status, body = _put(client, tasks, task, assigned_to_user_id=str(sam.id), seen={"assigned_to_user_id": None})

    assert status == 409 and "Assigned to is now Mere Tai (it was nobody)." in body["error"]
    assert str(mere.id) not in body["error"]


@BOTH
def test_a_due_date_can_be_cleared(world, tasks):
    client = world["clients"][0]
    task = _task(client, tasks, due_date="2026-11-20")
    status, body = _put(client, tasks, task, due_date=None, seen={"due_date": "2026-11-20"})
    assert (status, body["task"]["due_date"]) == (200, None)


@BOTH
def test_a_save_waits_for_one_in_progress_and_then_sees_it(world, tasks):
    client, table = world["clients"][0], "core_tasks" if "core" in tasks else "crm_tasks"
    task = _task(client, tasks)
    answers = []
    with engine.connect() as other:
        finish = text(f"UPDATE {table} SET status = 'completed' WHERE id = :id")  # noqa: S608 -- fixed table names
        other.execute(finish, {"id": task["id"]})
        body = {"status": "in_progress", "seen": {"status": "pending"}}
        saving = Thread(target=lambda: answers.append(_put(client, tasks, task, **body)))
        saving.start()
        saving.join(1.5)
        assert saving.is_alive() and not answers, "the edit read the task without waiting for the save in progress"
        other.commit()
        saving.join(20)
    assert answers[0][0] == 409 and answers[0][1]["now"] == {"status": "completed"}


@BOTH
@pytest.mark.parametrize("seen", ["completed", ["status"], {"status": {"a": 1}}])
def test_a_malformed_seen_is_refused(world, tasks, seen):
    client = world["clients"][0]
    task = _task(client, tasks)
    assert _put(client, tasks, task, status="completed", seen=seen)[0] == 400


@BOTH
def test_another_organisation_still_gets_not_found(world, tasks):
    task = _task(world["clients"][0], tasks)
    assert _put(world["clients"][1], tasks, task, title="Mine", seen={"title": "x"})[0] == 404


def test_a_supplier_edit_keeps_details_somebody_else_corrected(world, db):
    client = world["clients"][0]
    created = client.post("/api/core/suppliers", json={"name": "Davis", "phone": "04 1", "lead_time_days": "5"})
    url = f"/api/core/suppliers/{created.get_json()['supplier']['id']}"
    client.put(url, json={"phone": "04 384 2210", "lead_time_days": "9"})

    saved = client.put(url, json={"notes": "Closed Mondays", "seen": {"notes": ""}}).get_json()["supplier"]
    assert (saved["phone"], saved["lead_time_days"], saved["notes"]) == ("04 384 2210", 9, "Closed Mondays")

    clash = client.put(
        url, json={"phone": "04 2", "lead_time_days": "7", "seen": {"phone": "04 1", "lead_time_days": "5"}}
    )
    body = clash.get_json()
    assert clash.status_code == 409
    assert "Phone is now 04 384 2210 (it was 04 1). Lead time is now 9 (it was 5)." in body["error"]
    assert client.put(url, json={"phone": "04 2", "seen": body["now"]}).status_code == 200


def test_long_text_is_not_quoted_back(world):
    client = world["clients"][0]
    created = client.post("/api/core/suppliers", json={"name": "Davis", "notes": "a" * 200}).get_json()["supplier"]
    url = f"/api/core/suppliers/{created['id']}"
    client.put(url, json={"notes": "b" * 200})
    body = client.put(url, json={"notes": "c", "seen": {"notes": "a" * 200}}).get_json()
    assert "Notes has different text." in body["error"] and "bbb" not in body["error"]


def test_a_contract_order_edit_keeps_its_new_status(world, db):
    client = world["clients"][0]
    order = _order(client, _customer(client)["id"], status="draft")
    url = f"{API}/{order['id']}"
    assert client.patch(url, json={"status": "confirmed"}).status_code == 200

    saved = client.patch(url, json={"due_date": "2026-12-01", "seen": {"due_date": "2026-11-20"}})
    assert saved.status_code == 200 and saved.get_json()["order"]["status"] == "confirmed"

    clash = client.patch(url, json={"status": "cancelled", "seen": {"status": "draft"}})
    assert clash.status_code == 409
    assert "Status is now Confirmed (it was Draft)." in clash.get_json()["error"]
    # What is recorded is the order, not how the page asked.
    events = db.query(EntityEvent).filter(EntityEvent.entity_id == UUID(order["id"])).all()
    assert events and all("seen" not in event.payload for event in events)


def _line(client):
    order = _order(client, _customer(client)["id"])
    return f"{API}/{order['id']}/lines/{order['lines'][0]['id']}"


def _showed(quantity, unit="bottles"):
    return {"quantity": quantity, "unit": unit}


def test_a_contract_line_edit_compares_quantities_not_how_they_are_written(world):
    client = world["clients"][0]
    url = _line(client)
    assert client.patch(url, json={"quantity": "700", "seen": _showed("600")}).status_code == 200
    clash = client.patch(url, json={"quantity": "650", "seen": _showed("600.0000")})
    assert clash.status_code == 409
    assert "Quantity is now 700 bottles (it was 600 bottles). Your version is 650 bottles." in clash.get_json()["error"]
    assert client.patch(url, json={"quantity": "650", "seen": _showed("700.0")}).status_code == 200


@pytest.mark.parametrize(
    "theirs, mine, said",
    [
        ({"quantity": "450", "unit": "litres"}, {"quantity": "700"}, ("450 litres", "700 bottles")),
        ({"unit": "litres"}, {"quantity": "700"}, ("600 litres", "700 bottles")),
        ({"quantity": "700"}, {"unit": "litres"}, ("700 bottles", "600 litres")),
    ],
    ids=["both-then-quantity", "unit-then-quantity", "quantity-then-unit"],
)
def test_a_contract_line_quantity_is_never_joined_to_a_unit_nobody_saw(world, theirs, mine, said):
    client = world["clients"][0]
    url = _line(client)
    assert client.patch(url, json={**theirs, "seen": _showed("600")}).status_code == 200

    clash = client.patch(url, json={**mine, "seen": _showed("600")})

    body = clash.get_json()
    assert clash.status_code == 409, body
    assert f"Quantity is now {said[0]} (it was 600 bottles). Your version is {said[1]}." in body["error"]
    assert " ".join(body["now"][key] for key in ("quantity", "unit")) == said[0], "the page needs the pair to try again"


def test_a_contract_line_edit_must_say_what_both_quantity_and_unit_showed(world):
    client = world["clients"][0]
    answer = client.patch(_line(client), json={"quantity": "700", "seen": {"quantity": "600"}})
    assert answer.status_code == 400 and "both quantity and unit" in str(answer.get_json())


CCA_PAIR = ("duty_responsibility", "customer_cca_reference")


@pytest.mark.parametrize(
    "theirs, mine, now, version",
    [
        (
            {"customer_cca_reference": "CCA-B"},
            {"duty_responsibility": "customer_underbond"},
            ("producer_licensee", "CCA-B"),
            "Underbond to customer's CCA, CCA-A",
        ),
        (
            {"duty_responsibility": "customer_underbond"},
            {"customer_cca_reference": "CCA-B"},
            ("customer_underbond", "CCA-A"),
            "Producer as licensee, CCA-B",
        ),
    ],
    ids=["cca-then-duty", "duty-then-cca"],
)
def test_goods_are_never_sent_under_bond_to_a_cca_nobody_saw(world, theirs, mine, now, version):
    client = world["clients"][0]
    order = _order(client, _customer(client)["id"], customer_cca_reference="CCA-A")
    url = f"{API}/{order['id']}"
    showed = dict(zip(CCA_PAIR, ("producer_licensee", "CCA-A"), strict=True))
    assert client.patch(url, json={**theirs, "seen": showed}).status_code == 200

    clash = client.patch(url, json={**mine, "seen": showed})

    body = clash.get_json()
    assert clash.status_code == 409, body
    assert "Duty responsibility and Customer CCA reference are now " in body["error"]
    assert "(they were Producer as licensee, CCA-A)" in body["error"] and f"Your version is {version}." in body["error"]
    assert tuple(body["now"][field] for field in CCA_PAIR) == now, "the page needs both to try again"
    # Having seen both, the person can still save their own.
    wanted = {**showed, **mine}
    saved = client.patch(url, json={**wanted, "seen": body["now"]})
    assert saved.status_code == 200, saved.get_json()
    assert {field: saved.get_json()["order"][field] for field in CCA_PAIR} == wanted


def test_an_order_edit_must_say_what_both_duty_and_cca_showed(world):
    client = world["clients"][0]
    order = _order(client, _customer(client)["id"], customer_cca_reference="CCA-A")
    answer = client.patch(
        f"{API}/{order['id']}",
        json={"duty_responsibility": "customer_underbond", "seen": {"duty_responsibility": "producer_licensee"}},
    )
    assert answer.status_code == 400 and "both duty_responsibility and customer_cca_reference" in str(answer.get_json())


def _lane(client, tasks, title="Waiting on others"):
    response = client.post(f"{tasks}/lanes", json={"title": title})
    assert response.status_code == 201, response.get_json()
    return response.get_json()["lane"]["id"]


@BOTH
def test_a_refused_drag_leaves_a_colleagues_lane_and_status_alone(world, tasks):
    client = world["clients"][0]
    task, lane = _task(client, tasks), _lane(client, tasks)
    _put(client, tasks, task, board_lane_id=lane, status="in_progress")

    seen = {"board_lane_id": None, "status": "pending"}
    status, body = _put(client, tasks, task, board_lane_id=None, status="completed", seen=seen)

    assert status == 409 and "Status is now In progress (it was To do)." in body["error"]
    now = client.get(tasks).get_json()["tasks"]
    row = next(row for row in now if row["id"] == task["id"])
    assert (row["board_lane_id"], row["status"]) == (lane, "in_progress")


@BOTH
def test_a_drag_between_lanes_is_compared_when_the_status_stays_the_same(world, tasks):
    client = world["clients"][0]
    task, theirs, mine = _task(client, tasks), _lane(client, tasks, "Theirs"), _lane(client, tasks, "Mine")
    _put(client, tasks, task, board_lane_id=theirs)

    move = {"board_lane_id": mine, "status": "pending"}
    status, body = _put(client, tasks, task, **move, seen={"board_lane_id": None, "status": "pending"})
    assert status == 409 and "Lane is now Theirs (it was none)." in body["error"]
    assert body["now"] == {"board_lane_id": theirs}

    status, body = _put(client, tasks, task, **move, seen={**body["now"], "status": "pending"})
    assert (status, body["task"]["board_lane_id"]) == (200, mine)


@BOTH
def test_a_task_cannot_be_put_in_a_lane_that_is_not_on_its_board(world, tasks):
    mine, other = world["clients"][:2]
    task = _task(mine, tasks)
    board = "/api/crm/tasks" if "core" in tasks else "/api/core/tasks"
    for lane in (_lane(other, tasks), _lane(mine, board), "nonsense", ["x"]):
        assert _put(mine, tasks, task, board_lane_id=lane)[0] == 400, lane


@BOTH
@pytest.mark.parametrize("field", ["title", "description", "due_date", "priority", "status", "assigned_to_user_id"])
@pytest.mark.parametrize("value", [["completed"], {"a": 1}], ids=["list", "object"])
def test_a_malformed_edit_is_refused_not_a_crash(world, tasks, field, value):
    client = world["clients"][0]
    task = _task(client, tasks)
    for seen in ({}, {"seen": {field: "x"}}):
        assert _put(client, tasks, task, **{field: value}, **seen)[0] == 400


def test_a_system_task_has_no_type_or_customer_to_edit(world):
    client = world["clients"][0]
    task = _task(client, "/api/core/tasks")
    for field in ("task_type", "contact_id"):
        status, body = _put(client, "/api/core/tasks", task, **{field: "call"}, seen={field: "general"})
        assert status == 400 and "unsupported fields" in body["error"]


def test_a_contract_customer_switched_off_stays_off(world):
    client = world["clients"][0]
    customer = _customer(client)
    url = f"{CUSTOMERS}/{customer['id']}"
    client.patch(url, json={"is_active": False})
    saved = client.patch(url, json={"name": "Brand owner Ltd", "seen": {"name": "Brand owner"}}).get_json()["customer"]
    assert (saved["name"], saved["is_active"]) == ("Brand owner Ltd", False)
    # Only an edit has something to have seen.
    assert client.post(CUSTOMERS, json={"name": "New", "seen": {}}).status_code == 400


def test_sales_can_edit_with_their_own_role(world, db, flask_app):  # noqa: F811
    seller = UserFactory(org_id=world["orgs"][0].id, role=UserRole.SALES, email=f"seen-{uuid4().hex}@example.test")
    db.commit()
    client = _login(flask_app, seller)
    task = _task(client, "/api/crm/tasks")
    assert _put(client, "/api/crm/tasks", task, status="completed", seen={"status": "pending"})[0] == 200


def test_plain_values_match_what_a_form_holds():
    assert plain(None) == "" and plain(False) is False and plain(7) == "7"
    assert plain(Decimal("600.0000")) == "600" and plain(" a\r\nb ") == "a\nb"
