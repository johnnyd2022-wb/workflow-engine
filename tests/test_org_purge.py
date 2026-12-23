"""The test DB must not keep the organisations a run creates (finding 4ff460ee).

`tests/org_purge.py` records every org inserted in the process and `tests/conftest.py` purges
the survivors at session end. These tests pin the three parts: the tracker sees every way an
org gets created, the purge removes an org with everything it owns and nothing of anyone
else's, and the session-end backstop is actually wired in.
"""

import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import MetaData, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.features.hub.models.feed import HubComment, HubPost
from app.features.hub.models.members import HubMember
from tests import org_purge
from tests.factories import (
    ExecutionFactory,
    InventoryItemFactory,
    OrganisationFactory,
    ProcessFactory,
    UserFactory,
)
from tests.org_purge import created_org_ids, purge_orgs, purge_orgs_named

REPO_ROOT = Path(__file__).resolve().parents[1]


def _org_row_counts(db, org_id) -> dict[str, int]:
    """table -> rows belonging to the org, for every table in the live schema."""
    metadata = MetaData()
    metadata.reflect(bind=db.get_bind())
    counts = {}
    for table in metadata.tables.values():
        if table.name == "organisations":
            counts[table.name] = db.scalar(select(func.count()).select_from(table).where(table.c.id == org_id))
        elif "org_id" in table.c:
            counts[table.name] = db.scalar(select(func.count()).select_from(table).where(table.c.org_id == org_id))
    return counts


def _populate(db, org):
    """A user who has logged something, a process with steps, an execution, and stock."""
    # A unique email, not the factory's per-process sequence: its test-user-0 restarts at 0 in every
    # process, and a user leaked by an earlier run still holds that address.
    user = UserFactory(org_id=org.id, email=f"purge-{uuid4().hex[:8]}@example.test")
    process = ProcessFactory(org_id=org.id, name=f"Purge Process {uuid4().hex[:8]}")
    for number in (1, 2):
        ProcessRepository(db).add_step(
            process_id=process.id,
            org_id=org.id,
            step_number=number,
            position=number * 1000,
            name=f"Step {number}",
            inputs=[{"name": "In", "quantity": 1, "unit": "kg"}],
            outputs=[{"name": "Out", "quantity": 1, "unit": "kg"}],
        )
    ExecutionFactory(org_id=org.id, process_id=process.id)
    InventoryItemFactory(org_id=org.id)
    db.add(AuditLog(org_id=org.id, user_id=user.id, action="login", entity="user"))
    db.commit()


def test_tracker_records_an_org_however_it_is_created_through_the_orm(db):
    via_factory = OrganisationFactory()
    via_repository = OrganisationRepository(db).create_org(f"Purge Repo Org {uuid4()}")
    via_model = Organisation(name=f"Purge Model Org {uuid4()}")
    db.add(via_model)
    db.commit()

    ids = [via_factory.id, via_repository.id, via_model.id]
    try:
        assert set(ids) <= created_org_ids()
    finally:
        purge_orgs(db, ids)


def test_purge_removes_an_org_and_everything_it_owns_and_nothing_else(db):
    doomed = OrganisationFactory()
    neighbour = OrganisationFactory()
    _populate(db, doomed)
    _populate(db, neighbour)
    doomed_id, neighbour_id = doomed.id, neighbour.id
    neighbour_before = _org_row_counts(db, neighbour_id)

    try:
        before = _org_row_counts(db, doomed_id)
        # The assertion below would hold vacuously on an empty org; make sure this one owns rows
        # across the user, audit, process, step, execution and inventory tables.
        populated = {name for name, count in before.items() if count}
        assert {"organisations", "users", "audit_logs", "processes", "execution_steps", "inventory_items"} <= populated

        assert purge_orgs(db, [doomed_id]) == 1

        leftovers = {name: count for name, count in _org_row_counts(db, doomed_id).items() if count}
        assert leftovers == {}
        assert _org_row_counts(db, neighbour_id) == neighbour_before
    finally:
        purge_orgs(db, [doomed_id, neighbour_id])


def test_rows_that_appear_during_a_purge_are_deleted_too(db, monkeypatch):
    """A delete can fire a trigger that writes, so the purge looks again before the org itself goes."""
    org = OrganisationFactory()
    user = UserFactory(org_id=org.id)
    db.commit()
    org_id, user_id = org.id, user.id
    real, asked = org_purge._Plan.occupied, []

    def late(self, session, org_ids):
        asked.append(True)
        found = real(self, session, org_ids)
        return [table for table in found if table.name != "users"] if len(asked) == 1 else found

    # The first look misses the user, as if the row were written while the rest was being deleted.
    monkeypatch.setattr(org_purge._Plan, "occupied", late)
    db.add(AuditLog(org_id=org_id, user_id=None, action="purge-test", entity="organisation"))
    db.commit()
    assert purge_orgs(db, [org_id]) == 1
    assert db.query(User).filter(User.id == user_id).count() == 0
    assert len(asked) == 3


def test_no_other_session_can_add_rows_once_the_purge_has_looked(db, monkeypatch):
    """A post written just after the look would go by cascade, taking a neighbour's comment with it."""
    org, neighbour = OrganisationFactory(), OrganisationFactory()
    db.flush()
    members = []
    for owner in (org, neighbour):
        user = UserFactory(org_id=owner.id, email=f"purge-{uuid4().hex[:8]}@example.test")
        db.flush()
        members.append(HubMember(org_id=owner.id, user_id=user.id, display_name="Purge"))
    db.add_all(members)
    db.commit()
    org_id, neighbour_id, author_id, commenter_id = org.id, neighbour.id, members[0].id, members[1].id
    real, blocked = org_purge._Plan.occupied, []

    def then_someone_posts(self, session, org_ids):
        found = real(self, session, org_ids)
        if not blocked:
            with Session(db.get_bind()) as other:
                other.execute(text("SET LOCAL lock_timeout = '300ms'"))
                post = HubPost(org_id=org_id, author_id=author_id, kind="question", body="Late post")
                try:
                    other.add(post)
                    other.flush()
                    other.add(HubComment(org_id=neighbour_id, author_id=commenter_id, post_id=post.id, body="Reply"))
                    other.commit()
                    blocked.append(False)
                except OperationalError as error:
                    assert "lock timeout" in str(error)
                    blocked.append(True)
        return found

    monkeypatch.setattr(org_purge._Plan, "occupied", then_someone_posts)
    try:
        assert purge_orgs(db, [org_id]) == 1
        assert blocked == [True]
    finally:
        monkeypatch.undo()
        purge_orgs(db, [org_id, neighbour_id])


def test_purge_by_name_finds_orgs_a_server_process_created(db):
    name = f"Purge Named Org {uuid4()}"
    org = OrganisationFactory(name=name)
    bystander = OrganisationFactory()
    db.commit()
    org_id, bystander_id = org.id, bystander.id

    try:
        assert purge_orgs_named(db, [name]) == 1
        assert db.get(Organisation, org_id) is None
        assert db.get(Organisation, bystander_id) is not None
    finally:
        purge_orgs(db, [org_id, bystander_id])


def test_purge_of_orgs_that_are_already_gone_is_a_no_op(db):
    assert purge_orgs(db, [uuid4(), uuid4()]) == 0


def test_a_deliberately_persistent_org_is_not_tracked(db, monkeypatch):
    """Fixtures that create "Whistlebird Demo" if absent rely on it persisting, and another session
    sharing the database may be using it: the backstop must not take it away at session end."""
    name = f"Purge Persistent Org {uuid4()}"
    monkeypatch.setattr(org_purge, "_PERSISTENT_ORG_NAMES", frozenset({name}))
    persistent = OrganisationFactory(name=name)
    ordinary = OrganisationFactory()
    db.commit()
    persistent_id, ordinary_id = persistent.id, ordinary.id

    try:
        assert persistent_id not in created_org_ids()
        assert ordinary_id in created_org_ids()
    finally:
        purge_orgs(db, [persistent_id, ordinary_id])


def test_a_refused_purge_deletes_nothing_of_any_org_then_takes_them_all_at_once(db):
    """An outsider's comment on A's post blocks A. A's own comment on B's post cascades from B, so
    deleting B in a transaction of its own would take a row of A's, which is staying. The orgs
    between A and B, created in id order, are what once put the two in separate transactions."""
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.features.hub.services import feed
    from app.features.hub.services.membership import resolve_viewer

    ids = sorted(uuid4() for _ in range(120))
    for org_id in ids:
        db.add(Organisation(id=org_id, name=f"Purge Many Org {org_id}"))
        db.flush()
    outsider_id = OrganisationFactory().id
    everyone = [*ids, outsider_id]
    db.commit()
    try:
        viewers = []
        for org_id in (ids[0], ids[-1], outsider_id):
            email = f"purge-{uuid4().hex[:8]}@example.test"
            user = UserFactory(org_id=org_id, email=email, role=UserRole.ADMIN)
            FeatureSubscriptionRepository(db).grant(org_id, "hub")
            viewers.append(resolve_viewer(db, user))
        first, last, outsider = viewers
        feed.add_comment(db, outsider, feed.create_post(db, first, kind="update", body="A")["id"], "Not going")
        feed.add_comment(db, first, feed.create_post(db, last, kind="update", body="B")["id"], "A's, on B's post")
        db.commit()
        linked = (ids[0], ids[-1], outsider_id)
        before = [_org_row_counts(db, org_id) for org_id in linked]
        assert before[0]["hub_comments"] == 1

        with pytest.raises(RuntimeError, match="still present after purge.*hub_comments.post_id"):
            purge_orgs(db, ids)

        assert [_org_row_counts(db, org_id) for org_id in linked] == before
        assert db.scalar(select(func.count()).select_from(Organisation).where(Organisation.id.in_(ids))) == len(ids)

        assert purge_orgs(db, everyone) == len(everyone)
        assert [sum(_org_row_counts(db, org_id).values()) for org_id in linked] == [0, 0, 0]
    finally:
        db.rollback()
        purge_orgs(db, everyone)


def test_a_purge_that_leaves_an_org_behind_raises_instead_of_going_quiet(db, monkeypatch):
    org = OrganisationFactory()
    db.commit()
    org_id = org.id

    monkeypatch.setattr(org_purge, "_delete_orgs", lambda session, metadata, org_ids: None)
    try:
        with pytest.raises(RuntimeError, match="still present after purge"):
            purge_orgs(db, [org_id])
    finally:
        monkeypatch.undo()
        purge_orgs(db, [org_id])


def test_purge_with_nothing_tracked_never_touches_the_database():
    """A session that inserted no org (a pure-unit selection, or no database reachable) must not
    error at teardown: the purge returns before it asks the session for anything."""

    class NoDatabase:
        def __getattr__(self, name):
            raise AssertionError(f"touched the database: {name}")

    assert purge_orgs(NoDatabase(), []) == 0


def test_the_session_end_backstop_removes_an_org_a_test_left_behind(db, tmp_path):
    """Run a probe that leaks an org and a user, then look in the database once its pytest
    session has ended. This is the test that goes red if the autouse fixture in
    tests/conftest.py is removed or stops purging."""
    out = tmp_path / "leaked_org_id"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/_org_leak_probe.py", "-q", "-p", "no:cacheprovider"],
        cwd=REPO_ROOT,
        env={**os.environ, "ORG_PURGE_PROBE_OUT": str(out)},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    leaked_id = UUID(out.read_text())
    try:
        assert (
            db.execute(select(func.count()).select_from(Organisation).where(Organisation.id == leaked_id)).scalar() == 0
        )
    finally:
        purge_orgs(db, [leaked_id])
