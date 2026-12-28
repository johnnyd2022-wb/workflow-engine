"""A saved link between steps can't be broken by editing the recipe, however it is saved
(BUG-RECIPE-STALE-OUTPUT-LINKS), and one that is broken already can be lived with and mended."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import threading
import time
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.db import SessionLocal
from app.core.db.models.execution import Execution
from app.core.db.models.process_version import ProcessVersion
from app.core.db.models.step import Step
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.domain.recipe_links import RecipeLinkError
from tests.test_process_design import _add_step, _create_process, _get_process, _reorder, admin_client  # noqa: F401

QUERY = Path(__file__).resolve().parents[1] / "scripts" / "broken_recipe_links.sql"


def _out(name):
    return {"id": str(uuid4()), "name": name, "quantity": 1, "unit": "L"}


def _use(output, **more):
    return {"name": output["name"], "source_output_id": output["id"], "quantity": 750, "unit": "mL", **more}


class Recipe:
    """Mix makes Base and Spent; Blend uses Base and makes Blended; Bottle uses Blended."""

    def __init__(self, client, db, name="Gin"):
        self.client, self.db = client, db
        self.id = _create_process(client, name)["id"]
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
    return Recipe(admin_client, db)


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
