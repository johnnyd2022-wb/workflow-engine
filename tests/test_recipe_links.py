"""A saved link between steps can't be broken by editing the recipe, however it is saved
(BUG-RECIPE-STALE-OUTPUT-LINKS), and one that is broken already can be lived with and mended."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import threading
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.db import SessionLocal
from app.core.db.models.execution import Execution
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.process import Process
from app.core.db.models.process_version import ProcessVersion
from app.core.db.models.step import Step
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.domain.library_stock import library_output_id
from app.core.domain.recipe_links import RecipeLinkError
from app.features.planning import input_sync
from app.features.planning.material_adapter import raw_inputs
from tests.factories import InventoryItemFactory, OrganisationFactory, ProcessFactory
from tests.test_process_design import _add_step, _create_process, _get_process, _reorder, admin_client  # noqa: F401

QUERY = Path(__file__).resolve().parents[1] / "scripts" / "broken_recipe_links.sql"
SHARED_QUERY = QUERY.with_name("shared_output_ids.sql")


def _out(name):
    return {"id": str(uuid4()), "name": name, "quantity": 1, "unit": "L"}


def _use(output, **more):
    return {"name": output["name"], "source_output_id": output["id"], "quantity": 750, "unit": "mL", **more}


class Recipe:
    """Mix makes Base and Spent; Blend uses Base and makes Blended; Bottle uses Blended."""

    def __init__(self, client, db, name="Gin"):
        self.client, self.db = client, db
        self.id = _create_process(client, name)["id"]
        self.org_id = db.get(Process, UUID(self.id)).org_id
        self.base, self.spent, self.blended = _out("Base"), _out("Spent"), _out("Blended")
        self.ids = {}
        self.add("Mix", outputs=[self.base, self.spent])
        self.add("Blend", inputs=[_use(self.base)], outputs=[self.blended])
        self.add("Bottle", inputs=[_use(self.blended)])

    def add(self, name, **fields):
        done = _add_step(self.client, self.id, len(self.ids) + 1, name, **fields)
        if done.status_code == 201:
            self.ids[name] = done.get_json()["id"]
        return done

    def _url(self, name):
        return f"/api/core/processes/{self.id}/steps/{self.ids[name]}"

    def put(self, step, /, **fields):
        return self.client.put(self._url(step), json=fields)

    def delete(self, name):
        return self.client.delete(self._url(name))

    def step(self, name):
        return next(s for s in _get_process(self.client, self.id)["steps"] if s["id"] == self.ids[name])

    def force(self, name, **fields):
        """As saved before these checks existed."""
        self.db.query(Step).filter(Step.id == UUID(self.ids[name])).update(fields)
        self.db.commit()


@pytest.fixture
def recipe(admin_client, db):
    recipe = Recipe(admin_client, db)
    yield recipe
    db.rollback()
    db.query(InventoryItem).filter_by(org_id=recipe.org_id).delete()
    for batch in db.query(Execution).filter_by(org_id=recipe.org_id):
        db.delete(batch)
    db.commit()


def _refused(response, field, words, status=400):
    body = response.get_json()
    assert response.status_code == status, body
    assert words in body["error"]
    if field:
        assert body["errors"][field] == body["error"]


def test_renaming_an_output_keeps_the_link_and_shows_the_new_name(recipe, db):
    recipe.put("Bottle", inputs=[_use(recipe.blended), _use(recipe.base, name="Our own word for it")])
    renamed = recipe.base | {"name": "Strained base"}
    assert recipe.put("Mix", outputs=[renamed, recipe.spent]).status_code == 200
    assert recipe.step("Blend")["inputs"] == [_use(recipe.base, name="Strained base")]  # amount and unit kept
    assert recipe.step("Bottle")["inputs"][1]["name"] == "Our own word for it"
    versions = db.query(ProcessVersion).filter(ProcessVersion.process_id == UUID(recipe.id))
    latest = versions.order_by(ProcessVersion.version_number.desc()).first()
    blend = next(s for s in latest.snapshot["steps"] if s["name"] == "Blend")
    assert blend["inputs"][0]["name"] == "Strained base"  # the version a new batch runs


def test_an_output_or_step_that_others_use_cannot_be_removed(recipe):
    recipe.put("Bottle", inputs=[_use(recipe.blended), _use(recipe.base)])
    words = "Blend and Bottle use Base. Pick something else there first, then remove Base."
    _refused(recipe.put("Mix", outputs=[recipe.spent]), "outputs", words)
    # An API client that sends the output back without its id would break the link just the same.
    _refused(recipe.put("Mix", outputs=[{"name": "Base"}, recipe.spent]), "outputs", words)
    _refused(recipe.delete("Mix"), None, words, 409)
    assert recipe.step("Mix")["outputs"] == [recipe.base, recipe.spent]

    assert recipe.put("Mix", outputs=[recipe.base]).status_code == 200  # nobody uses Spent
    _refused(recipe.delete("Blend"), None, "Bottle uses Blended.", 409)
    assert recipe.put("Bottle", inputs=[]).status_code == 200
    assert recipe.delete("Blend").status_code == recipe.delete("Mix").status_code == 200


def test_a_step_cannot_be_moved_past_the_one_it_uses_by_changing_its_position(recipe):
    words = "Blend uses Base, which Mix makes. Keep Blend after Mix, or change what Blend uses first."
    _refused(recipe.put("Mix", position=9000), "position", words)
    _refused(recipe.put("Mix", position=2000), "position", words)  # the same place isn't before it
    assert recipe.put("Bottle", position=9000).status_code == 200


def test_a_save_cannot_add_a_link_that_does_not_hold(recipe):
    clean = _out("Clean")
    later = "Mix uses Clean, which Rinse makes. Keep Mix after Rinse"
    recipe.add("Rinse", outputs=[clean])
    _refused(recipe.put("Mix", inputs=[_use(clean)]), "inputs", later)
    _refused(recipe.put("Mix", inputs=[_use(recipe.base)]), "inputs", "Mix can't use Base, because it makes it itself.")
    circle = "Mix can't use Blended. Blend makes it, but needs what Mix makes first."
    _refused(recipe.put("Mix", inputs=[_use(recipe.blended)]), "inputs", circle)
    gone = "Rinse uses Old base, but no step makes it any more."
    for never in (str(uuid4()), "not-an-id"):
        link = {"name": "Old base", "source_output_id": never}
        _refused(recipe.put("Rinse", inputs=[link]), "inputs", gone)
        _refused(recipe.add("New", inputs=[link]), "inputs", "New uses Old base")
    own = _out("Own")
    _refused(recipe.add("New", inputs=[_use(own)], outputs=[own]), "inputs", "New can't use Own")
    assert "New" not in recipe.ids and recipe.step("Mix")["inputs"] == []


def test_another_businesss_output_cannot_be_linked(recipe, db):
    from app.core.db.models.user import UserRole
    from tests.test_process_design import _make_logged_in_client

    others = _make_logged_in_client(db, UserRole.ADMIN)
    theirs = Recipe(next(others), db)
    try:
        _refused(recipe.put("Mix", inputs=[_use(theirs.base)]), "inputs", "Mix uses Base, but no step makes it")
    finally:
        next(others, None)


def test_a_recipe_saved_with_bad_links_opens_and_can_be_mended(recipe):
    lost = {"name": "Lost", "source_output_id": str(uuid4()), "quantity": 1, "unit": "L"}
    recipe.force("Mix", inputs=[_use(recipe.blended), _use(recipe.base), lost], position=Decimal(9000))
    mix = recipe.step("Mix")
    # Anything that adds no new problem is still saved, on the bad step and on the others.
    assert recipe.put("Mix", name="Mix it", inputs=mix["inputs"], outputs=mix["outputs"]).status_code == 200
    assert recipe.put("Bottle", description="By hand").status_code == 200
    assert recipe.add("Label").status_code == 201
    orders = [{"id": recipe.ids[n], "position": p} for n, p in (("Blend", 1000), ("Bottle", 2000), ("Mix", 3000))]
    assert _reorder(recipe.client, recipe.id, orders).status_code == 200
    # One more bad link is refused, and each one that goes is saved.
    another = {**lost, "source_output_id": str(uuid4())}
    _refused(recipe.put("Mix", inputs=[*mix["inputs"], another]), "inputs", "no step makes it any more")
    for left in (mix["inputs"][:2], mix["inputs"][:1], []):
        assert recipe.put("Mix", inputs=left).status_code == 200
    orders = [{"id": recipe.ids[n], "position": p} for n, p in (("Mix", 1000), ("Blend", 2000), ("Bottle", 3000))]
    assert _reorder(recipe.client, recipe.id, orders).status_code == 200
    _refused(recipe.put("Mix", position=9000), "position", "Keep Blend after Mix")


def test_links_to_another_workflow_work_and_are_protected_from_its_side(recipe):
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    assert tonic.put("Mix", inputs=[_use(recipe.blended)]).status_code == 200
    # Each may use what the other makes: tails go back into the next batch.
    assert recipe.put("Mix", inputs=[_use(tonic.spent)]).status_code == 200
    assert recipe.put("Blend", position=2000).status_code == 200

    recipe.put("Bottle", inputs=[])
    _refused(recipe.put("Blend", outputs=[]), "outputs", "Mix in Tonic uses Blended.")
    _refused(recipe.delete("Blend"), None, "Mix in Tonic uses Blended.", 409)
    whole = recipe.client.delete(f"/api/core/processes/{recipe.id}")
    _refused(whole, None, "Mix in Tonic uses what this workflow makes.", 409)
    assert tonic.put("Mix", inputs=[]).status_code == 200
    assert recipe.client.delete(f"/api/core/processes/{recipe.id}").status_code == 200


def _while_unsaved(first, second):
    """Run ``second`` in another session while ``first`` is done but not committed; what became of ``second``."""
    outcome = {}

    def run():
        with SessionLocal() as session:
            session.execute(text("SET LOCAL lock_timeout = '15s'"))
            try:
                second(ProcessRepository(session))
                session.commit()
                outcome["result"] = "saved"
            except RecipeLinkError as refused:
                outcome["result"] = str(refused)

    with SessionLocal() as session:
        first(ProcessRepository(session))
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.7)
        session.commit()
        thread.join(timeout=20)
    return outcome["result"]


@pytest.mark.parametrize("same_workflow", [True, False])
def test_two_people_saving_at_once_cannot_make_a_bad_link_between_them(recipe, same_workflow):
    org_id = recipe.db.get(Step, UUID(recipe.ids["Mix"])).org_id
    recipe.db.rollback()
    pid, mix = UUID(recipe.id), UUID(recipe.ids["Mix"])
    user = pid if same_workflow else UUID(Recipe(recipe.client, recipe.db, "Tonic").id)

    def link(repo):
        repo.add_step(user, org_id, 9, "Taste", position=Decimal(9000), inputs=[_use(recipe.spent)], commit=False)

    result = _while_unsaved(link, lambda repo: repo.update_step(mix, pid, org_id, outputs=[recipe.base]))
    assert result.startswith("Taste uses Spent." if same_workflow else "Taste in Tonic uses Spent.")


def test_a_move_and_a_new_link_at_the_same_moment(recipe):
    recipe.add("Rinse")
    org_id = recipe.db.get(Step, UUID(recipe.ids["Mix"])).org_id
    recipe.db.rollback()
    pid = UUID(recipe.id)
    mix, blend, bottle, rinse = (UUID(recipe.ids[name]) for name in ("Mix", "Blend", "Bottle", "Rinse"))
    result = _while_unsaved(
        lambda repo: repo.reorder_steps(
            pid, org_id, [(rinse, Decimal(1000)), (mix, Decimal(2000)), (blend, Decimal(3000)), (bottle, Decimal(4000))]
        ),
        lambda repo: repo.update_step(rinse, pid, org_id, inputs=[_use(recipe.spent)]),
    )
    assert result.startswith("Rinse uses Spent, which Mix makes. Keep Rinse after Mix")
    assert recipe.step("Rinse")["inputs"] == []


def test_editing_a_recipe_never_holds_up_a_batch(recipe):
    org_id = recipe.db.get(Step, UUID(recipe.ids["Mix"])).org_id
    recipe.db.rollback()
    pid = UUID(recipe.id)
    with SessionLocal() as editing, SessionLocal() as recording:
        ProcessRepository(editing)._locked_links(pid, org_id)
        recording.execute(text("SET LOCAL lock_timeout = '1s'"))
        recording.add(Execution(org_id=org_id, process_id=pid))
        recording.flush()
        recording.rollback()


def test_the_query_lists_every_recipe_with_a_broken_link(recipe):
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    lost = {"name": "Lost", "source_output_id": str(uuid4())}
    recipe.force("Mix", inputs=[_use(recipe.base), _use(recipe.blended), lost, _use(tonic.base)])
    recipe.db.execute(text("SET TRANSACTION READ ONLY"))
    found = recipe.db.execute(text(QUERY.read_text().replace(":", r"\:"))).mappings().all()
    recipe.db.rollback()
    ours = {row["input"]: row["problem"] for row in found if str(row["process_id"]) in (recipe.id, tonic.id)}
    assert ours == {"Base": "the step makes it itself", "Blended": "made later, by Blend", "Lost": "nothing makes it"}


# --- "Start new": every old step goes, or none does ---


def _delete_together(recipe, *names):
    ids = [recipe.ids[name] for name in names]
    return recipe.client.post(f"/api/core/processes/{recipe.id}/steps/delete", json={"step_ids": ids})


def _names(recipe):
    return [step["name"] for step in _get_process(recipe.client, recipe.id)["steps"]]


def test_old_steps_go_together_whatever_their_order_and_a_retry_is_safe(recipe, db):
    recipe.add("Fresh start")
    done = _delete_together(recipe, "Mix", "Blend", "Bottle")  # one at a time, Mix would be refused
    assert (done.status_code, done.get_json()) == (200, {"deleted": ["Mix", "Blend", "Bottle"]})
    assert _names(recipe) == ["Fresh start"]
    assert _delete_together(recipe, "Mix", "Blend", "Bottle").get_json() == {"deleted": []}
    versions = db.query(ProcessVersion).filter(ProcessVersion.process_id == UUID(recipe.id))
    latest = versions.order_by(ProcessVersion.version_number.desc()).first()
    assert latest.change_summary == "Deleted steps: Mix, Blend, Bottle"


def test_no_old_step_goes_when_another_workflow_or_a_batch_needs_one(recipe, db):
    recipe.add("Fresh start")
    everything = _names(recipe)
    tonic = Recipe(recipe.client, db, "Tonic")
    assert tonic.put("Mix", inputs=[_use(recipe.base)]).status_code == 200
    _refused(_delete_together(recipe, "Mix", "Blend", "Bottle"), None, "Mix in Tonic uses Base.", 409)
    assert _names(recipe) == everything
    assert tonic.put("Mix", inputs=[]).status_code == 200

    from app.core.db.models.execution_step import ExecutionStep

    org_id = db.get(Step, UUID(recipe.ids["Blend"])).org_id
    batch = Execution(org_id=org_id, process_id=UUID(recipe.id))
    batch.execution_steps.append(ExecutionStep(org_id=org_id, step_id=UUID(recipe.ids["Blend"]), step_number=2))
    db.add(batch)
    db.commit()
    words = "1 batch has recorded Blend, so these steps can't be deleted"
    _refused(_delete_together(recipe, "Mix", "Blend", "Bottle"), None, words, 409)
    assert _names(recipe) == everything
    db.delete(batch)
    db.commit()


def test_another_businesss_steps_cannot_be_deleted(recipe, db):
    from app.core.db.models.user import UserRole
    from tests.test_process_design import _make_logged_in_client

    others = _make_logged_in_client(db, UserRole.ADMIN)
    theirs = Recipe(next(others), db)
    try:
        url = f"/api/core/processes/{theirs.id}/steps/delete"
        assert recipe.client.post(url, json={"step_ids": list(theirs.ids.values())}).status_code == 404
        mixed = f"/api/core/processes/{recipe.id}/steps/delete"
        assert recipe.client.post(mixed, json={"step_ids": [theirs.ids["Mix"]]}).get_json() == {"deleted": []}
        assert _names(theirs) == ["Mix", "Blend", "Bottle"]
        assert recipe.client.post(mixed, json={"step_ids": []}).status_code == 400
    finally:
        next(others, None)


# --- An output's id is how a link finds it, so no two outputs may have the same one ---


def test_a_save_cannot_give_two_outputs_one_id(recipe):
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    copied = recipe.base | {"name": "Heads"}
    said = "Heads is already an output of Mix in Gin. If you have just saved this step, reload the page."
    _refused(recipe.add("Cut", outputs=[copied]), "outputs", said)
    _refused(recipe.put("Bottle", outputs=[copied]), "outputs", said)
    _refused(tonic.put("Bottle", outputs=[_out("New"), copied]), "outputs", said)
    _refused(
        recipe.put("Mix", outputs=[recipe.base, recipe.spent, copied]), "outputs", "Heads is in Mix more than once."
    )
    fresh = _out("Fresh")
    _refused(recipe.add("Cut", outputs=[fresh, fresh]), "outputs", "Fresh is in Cut more than once.")
    # The step it already belongs to can still be saved, and an id no other output has any more can be used.
    assert recipe.put("Mix", outputs=[recipe.spent, recipe.base]).status_code == 200
    assert recipe.put("Mix", outputs=[recipe.base]).status_code == 200
    assert recipe.add("Settle", outputs=[recipe.spent]).status_code == 201


def test_another_businesss_output_id_is_not_mentioned(recipe, db):
    from app.core.db.models.user import UserRole
    from tests.test_process_design import _make_logged_in_client

    others = _make_logged_in_client(db, UserRole.ADMIN)
    theirs = Recipe(next(others), db)
    try:
        assert recipe.add("Cut", outputs=[theirs.base]).status_code == 201
    finally:
        next(others, None)


@pytest.mark.parametrize("same_workflow", [True, False])
def test_two_people_adding_the_same_output_at_once(recipe, same_workflow):
    org_id = recipe.db.get(Step, UUID(recipe.ids["Mix"])).org_id
    recipe.db.rollback()
    pid = UUID(recipe.id)
    other = pid if same_workflow else UUID(Recipe(recipe.client, recipe.db, "Tonic").id)
    copied = _out("Copied")

    def add(process_id, name, output):
        return lambda repo: repo.add_step(
            process_id, org_id, 9, name, position=Decimal(9000), outputs=[output], commit=False
        )

    result = _while_unsaved(add(pid, "Cut", copied), add(other, "Trim", _typed_differently(copied)))
    assert result.startswith("Copied is already an output of Cut in Gin.")


SHARED = "can't be told apart from another output in your workflows"


def _typed_differently(output):
    return {**output, "id": "{" + output["id"].upper() + "}"}


def test_an_id_is_the_same_however_it_is_typed(recipe):
    """Codex on !1067: the same UUID in capitals got past every check."""
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    copied = _typed_differently(recipe.base) | {"name": "Heads"}
    _refused(tonic.put("Bottle", outputs=[copied]), "outputs", "Heads is already an output of Mix in Gin.")
    _refused(
        recipe.put("Mix", outputs=[recipe.base, recipe.spent, copied]), "outputs", "Heads is in Mix more than once."
    )
    # Its own step can send it like that, and an input can ask for it like that. Both are saved in one form.
    assert recipe.put("Mix", outputs=[_typed_differently(recipe.base), recipe.spent]).status_code == 200
    assert recipe.step("Mix")["outputs"] == [recipe.base, recipe.spent]
    assert tonic.put("Mix", inputs=[_use(_typed_differently(recipe.base))]).status_code == 200
    assert tonic.step("Mix")["inputs"] == [_use(recipe.base)]
    # And in a recipe saved before that, a copy or a link is found all the same.
    recipe.force("Mix", outputs=[_typed_differently(recipe.base), recipe.spent])
    _refused(tonic.put("Bottle", outputs=[recipe.base]), "outputs", "Base is already an output of Mix in Gin.")
    assert tonic.put("Mix", inputs=[]).status_code == 200
    recipe.put("Blend", inputs=[])
    tonic.force("Mix", inputs=[_use(_typed_differently(recipe.base))])
    _refused(recipe.put("Mix", outputs=[recipe.spent]), "outputs", "Mix in Tonic uses Base.")


@pytest.mark.parametrize("side", ["Mix", "Blend"])
def test_saving_one_side_of_a_link_typed_differently_keeps_it(recipe, db, side):
    """Codex on !1067: both sides had the id in capitals. Saving one made planning buy in what Mix makes."""
    typed = _typed_differently(recipe.base)
    recipe.force("Mix", outputs=[typed, recipe.spent])
    recipe.force("Blend", inputs=[_use(typed)])
    if side == "Mix":
        saved = recipe.put("Mix", outputs=[typed | {"name": "Strained base"}, recipe.spent])
    else:
        saved = recipe.put("Blend", inputs=[_use(typed)])
    assert saved.status_code == 200, saved.get_json()
    db.expire_all()
    assert raw_inputs(db.query(Step).filter_by(process_id=UUID(recipe.id)).all()) == []
    # The recipe page compares them too.
    assert recipe.step("Mix")["outputs"][0]["id"] == recipe.step("Blend")["inputs"][0]["source_output_id"]


def test_another_workflows_output_typed_differently_is_still_planned_for(recipe, db):
    """The demand for what a batch needs from another workflow finds that output by the same rule."""
    tonic = Recipe(recipe.client, db, "Tonic")
    tonic.force("Mix", inputs=[_use(_typed_differently(recipe.blended))])
    catalog = [{"id": recipe.blended["id"], "process_id": recipe.id, "unit": "L"}]
    batch = SimpleNamespace(
        id=uuid4(), process_id=UUID(tonic.id), execution_id=None, proposed_start_date=date(2027, 1, 4), priority=0
    )
    with (
        patch.object(input_sync, "_batches", return_value=[batch]),
        patch.object(input_sync, "output_catalog", return_value=catalog),
        patch.object(input_sync, "_taken", return_value=set()),
    ):
        assert list(input_sync._needed(db, recipe.org_id, {})) == [recipe.blended["id"]]


def _library(output, name="Cleaner"):
    return _out(name) | {"id": str(library_output_id(output["id"]))}


@pytest.mark.parametrize("typed", [dict, _typed_differently])
def test_an_output_cannot_have_the_id_of_anothers_library_stock(recipe, typed):
    """Codex on !1067: before either has stock, so only the ids can say so. Whichever is saved first."""
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    words = "can't be added like this, because its stock couldn't be told apart from"
    cleaner, gin = typed(_library(recipe.base)), _out("Gin bottles")
    _refused(tonic.put("Bottle", outputs=[cleaner]), "outputs", f"Cleaner {words} Base.")
    _refused(recipe.put("Mix", outputs=[recipe.base, recipe.spent, cleaner]), "outputs", f"Cleaner {words} Base.")
    assert tonic.put("Bottle", outputs=[typed(_library(gin))]).status_code == 200  # nothing has made it a library id
    _refused(recipe.add("Fill", outputs=[typed(gin)]), "outputs", f"Gin bottles {words} Cleaner.")
    _refused(recipe.add("Fill", outputs=[_library(gin, "Rinse"), gin]), "outputs", "Rinse is already an output of")


def test_two_people_adding_an_output_and_its_library_id_at_once(recipe):
    org_id, pid, gin = recipe.org_id, UUID(recipe.id), _out("Gin bottles")
    other = UUID(Recipe(recipe.client, recipe.db, "Tonic").id)
    recipe.db.rollback()

    def add(process_id, name, output):
        return lambda repo: repo.add_step(
            process_id, org_id, 9, name, position=Decimal(9000), outputs=[output], commit=False
        )

    result = _while_unsaved(add(pid, "Fill", gin), add(other, "Rinse", _library(gin)))
    assert result.startswith("Cleaner can't be added like this")


@pytest.mark.parametrize("step", ["Fill", "Rinse", "Wash"])
def test_no_step_with_an_output_and_its_library_id_is_recorded(recipe, db, step):
    """Saved before the check: the step that makes either, or uses either, can't be recorded."""
    gin = _out("Gin bottles")
    recipe.add("Fill")
    recipe.add("Rinse")
    recipe.add("Wash")
    recipe.force("Fill", outputs=[gin])
    recipe.force("Rinse", outputs=[_library(gin)])
    recipe.force("Wash", inputs=[_use(_library(gin))])
    repo = ProcessRepository(db)
    with pytest.raises(RecipeLinkError, match=SHARED):
        repo.refuse_recording_shared_outputs(recipe.org_id, db.get(Step, UUID(recipe.ids[step])))
    repo.refuse_recording_shared_outputs(recipe.org_id, db.get(Step, UUID(recipe.ids["Mix"])))


def _stock(recipe, output, name="Old stock"):
    lot = InventoryItemFactory(org_id=recipe.org_id, name=name, source_output_id=UUID(output["id"]))
    recipe.db.commit()
    return lot


def test_an_id_that_library_stock_was_made_under_is_never_used_again(recipe):
    """A bottle kept as a reference sample has an id worked out from its output's."""
    lot = {"id": str(library_output_id(recipe.spent["id"]))}
    _stock(recipe, lot)
    assert recipe.put("Mix", outputs=[recipe.base]).status_code == 200
    _refused(recipe.add("Cut", outputs=[recipe.spent]), "outputs", "Spent can't be added like this")


@pytest.mark.parametrize("typed", [dict, _typed_differently])
def test_an_id_that_stock_was_made_under_is_never_used_again(recipe, typed):
    """Codex on !1067: remove an output that has stock, give its id to another, and the old stock looks like that one."""
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    _stock(recipe, recipe.spent)
    assert recipe.put("Mix", outputs=[recipe.base, recipe.spent]).status_code == 200  # still its own
    assert recipe.put("Mix", outputs=[recipe.base]).status_code == 200
    again = typed(recipe.spent) | {"name": "Heads"}
    said = "Heads can't be added like this, because stock was already made"
    for answer in (tonic.put("Bottle", outputs=[again]), recipe.add("Cut", outputs=[again])):
        _refused(answer, "outputs", said)
    _refused(recipe.put("Mix", outputs=[recipe.base, again]), "outputs", said)  # nor by the step that had it
    assert tonic.put("Bottle", outputs=[_out("Heads")]).status_code == 200


def test_another_businesss_output_and_stock_do_not_refuse_an_id(recipe, db):
    theirs, fresh = ProcessFactory(org_id=OrganisationFactory().id), _out("Fresh")
    db.add(
        Step(org_id=theirs.org_id, process_id=theirs.id, step_number=1, position=1000, name="Theirs", outputs=[fresh])
    )
    db.commit()
    lot = InventoryItemFactory(org_id=theirs.org_id, source_output_id=UUID(fresh["id"]))
    db.commit()
    assert recipe.add("Cut", outputs=[fresh]).status_code == 201
    db.delete(lot)
    db.query(Step).filter_by(process_id=theirs.id).delete()
    db.commit()


@pytest.mark.parametrize("typed", [dict, _typed_differently])
@pytest.mark.parametrize("copy_in", ["the same step", "another workflow"])
def test_outputs_that_already_share_an_id_are_left_for_support(recipe, db, typed, copy_in):
    """Codex on !1067: mending one made its old stock look like the other's. So neither goes, and nothing uses them."""
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    heads = typed(recipe.base) | {"name": "Heads"}
    if copy_in == "the same step":
        recipe.force("Mix", outputs=[recipe.base, recipe.spent, heads])
    else:
        tonic.force("Bottle", outputs=[heads])
    before = _get_process(recipe.client, recipe.id)["steps"]

    called = "Heads" if copy_in == "the same step" else "Base"
    _refused(recipe.put("Mix", outputs=[recipe.spent]), "outputs", f"{called} {SHARED}, so it can't be removed here.")
    _refused(recipe.delete("Mix"), None, SHARED, 409)
    _refused(recipe.client.delete(f"/api/core/processes/{recipe.id}"), None, SHARED, 409)
    _refused(recipe.put("Bottle", inputs=[_use(recipe.base)]), "inputs", f"Base {SHARED}, so nothing can be linked")
    if copy_in == "another workflow":
        _refused(tonic.put("Bottle", outputs=[]), "outputs", f"Heads {SHARED}")
        _refused(
            tonic.put("Bottle", outputs=[_out("Heads")]), "outputs", "Contact biz-e support and we'll put it right"
        )
    assert _get_process(recipe.client, recipe.id)["steps"] == before
    # Anything else about them can still be changed.
    assert recipe.put("Mix", description="Slowly").status_code == 200
    assert recipe.put("Mix", outputs=recipe.step("Mix")["outputs"]).status_code == 200

    # And no more stock is made or used that nobody could place.
    org_id = recipe.org_id
    batch = ExecutionRepository(db).create_execution(org_id=org_id, process_id=UUID(recipe.id))
    mix = next(step for step in batch.execution_steps if step.step_id == UUID(recipe.ids["Mix"]))
    url = f"/api/core/executions/{batch.id}/steps/{mix.id}/complete"
    made = {"output_id": recipe.base["id"], "name": "Base", "quantity": 1, "unit": "L"}
    body = {"actual_inputs": [], "actual_outputs": [made], "execution_data": {}}
    answer = recipe.client.post(url, json=body)
    assert answer.status_code == 400 and SHARED in answer.get_json()["error"], answer.get_json()
    assert "Mix can't be recorded yet. Contact biz-e support" in answer.get_json()["error"]
    assert db.query(InventoryItem).filter_by(org_id=org_id).count() == 0


def _query(recipe):
    db, org_id = recipe.db, recipe.org_id
    db.execute(text("SET TRANSACTION READ ONLY"))
    found = db.execute(text(SHARED_QUERY.read_text().replace(":", r"\:"))).mappings().all()
    db.rollback()
    return {(row["problem"], row["found_in"]): row["lots"] for row in found if row["org_id"] == org_id}


def test_the_query_before_a_deploy_lists_every_id_that_cannot_place_a_lot(recipe, db):
    tonic = Recipe(recipe.client, recipe.db, "Tonic")
    _stock(recipe, recipe.base)
    assert _query(recipe) == {}
    tonic.force("Bottle", outputs=[_typed_differently(recipe.base) | {"name": "Heads"}])
    assert _query(recipe) == {("shared", "Base in Mix (Gin), Heads in Bottle (Tonic)"): 1}

    # Blend made this one. The id has since gone to Mix.
    tonic.force("Bottle", outputs=[])
    org_id = recipe.org_id
    batch = ExecutionRepository(db).create_execution(org_id=org_id, process_id=UUID(recipe.id))
    blend = next(step for step in batch.execution_steps if step.step_id == UUID(recipe.ids["Blend"]))
    lot = _stock(recipe, recipe.spent)
    lot.source_execution_id, lot.source_execution_step_id = batch.id, blend.id
    db.commit()
    assert _query(recipe) == {("reused", "Spent in Mix (Gin)"): 1}
