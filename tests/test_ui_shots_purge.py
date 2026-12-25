"""`scripts/ui_shots.py purge` removes a whole seed, sales returns included, and nothing else.

A destroyed return points at its wastage record with ON DELETE RESTRICT. The purge used to
delete wastage from a hand-written list before the returns, so it died on that foreign key
and left the seed in the shared test database.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import MetaData, func, select, text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import demo_orgs  # noqa: E402
import ui_shots  # noqa: E402

from app.core.db.repositories.inventory_repo import InventoryRepository  # noqa: E402
from tests import org_purge  # noqa: E402


def _rows(db, org_id) -> dict[str, int]:
    """Counted here from the live schema, not with the helper the purge itself reports from."""
    metadata = MetaData()
    metadata.reflect(bind=db.get_bind())
    counts = {}
    for table in metadata.tables.values():
        owner = table.c.id if table.name == "organisations" else table.c.get("org_id")
        if owner is not None:
            counts[table.name] = db.scalar(select(func.count()).select_from(table).where(owner == org_id))
    return {name: count for name, count in counts.items() if count}


def _seed_with_returns(db, home, monkeypatch) -> UUID:
    """What a page-design run does: `seed stock lineage`, then one return of each condition."""
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.services.sales_returns import record_return

    monkeypatch.setattr(ui_shots, "HOME", home)
    monkeypatch.setattr(ui_shots, "STATE", home / "state.json")
    assert ui_shots.cmd_seed(argparse.Namespace(kinds=["stock", "lineage"])) == 0
    state = json.loads(ui_shots.STATE.read_text())
    org_id = UUID(state["org_id"])
    sale = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org_id).first()
    for condition in ("resaleable", "damaged", "destroyed"):
        record_return(
            db,
            org_id,
            UUID(state["user_id"]),
            condition=condition,
            quantity="1",
            received_on=date.today(),
            allocation_id=sale.id,
        )
    db.commit()
    return org_id


@pytest.fixture
def seeds(db, tmp_path, monkeypatch):
    """Two identical seeds, the second one current: (neighbour org id, doomed org id)."""
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    ids = []
    try:
        for name in ("neighbour", "doomed"):
            ids.append(_seed_with_returns(db, tmp_path / name, monkeypatch))
        yield ids
    finally:
        db.rollback()
        org_purge.purge_orgs(db, ids)


def test_purge_of_a_seed_with_returns_leaves_nothing_and_touches_no_other_org(db, seeds, capsys):
    neighbour, doomed = seeds
    before, neighbour_before = _rows(db, doomed), _rows(db, neighbour)
    assert before["sales_returns"] == 3
    assert {"inventory_wastage", "lot_holds", "inventory_items", "users"} <= before.keys()
    capsys.readouterr()

    assert ui_shots.cmd_purge(None) == 0

    assert _rows(db, doomed) == {}
    assert _rows(db, neighbour) == neighbour_before
    assert not ui_shots.STATE.exists()
    printed = capsys.readouterr().out.splitlines()
    assert {line for line in printed if line.startswith("ui-shots: deleted ")} == {
        f"ui-shots: deleted {count} from {table}" for table, count in before.items()
    }


def test_purge_that_leaves_rows_says_so_exits_non_zero_and_can_be_run_again(db, seeds, monkeypatch, capsys):
    _neighbour, doomed = seeds
    with monkeypatch.context() as broken:
        broken.setattr(org_purge, "purge_orgs", lambda session, org_ids: 0)
        assert ui_shots.cmd_purge(None) == 1
    assert "purge FAILED" in capsys.readouterr().out
    assert ui_shots.STATE.exists()

    assert ui_shots.cmd_purge(None) == 0
    assert _rows(db, doomed) == {}


def test_purge_refuses_before_deleting_when_any_org_is_not_a_seed(db, seeds):
    """A state file naming a real org must not cost even the seeded org beside it."""
    neighbour, doomed = seeds
    db.execute(
        text("UPDATE organisations SET name = :name WHERE id = :id"), {"name": f"Real {uuid4()}", "id": neighbour}
    )
    db.commit()
    state = json.loads(ui_shots.STATE.read_text())
    ui_shots.STATE.write_text(json.dumps({**state, "extra_orgs": [{"org_id": str(neighbour)}]}))
    before = _rows(db, doomed), _rows(db, neighbour)

    assert ui_shots.cmd_purge(None) == 2
    assert (_rows(db, doomed), _rows(db, neighbour)) == before


# ── Other orgs' rows, names, and foreign-key cycles ─────────────────────────────────────


@pytest.fixture
def seed_home(db, tmp_path, monkeypatch):
    """Point the harness at an empty home; whatever a test adds to `ids` is purged together."""
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setattr(ui_shots, "HOME", tmp_path)
    monkeypatch.setattr(ui_shots, "STATE", tmp_path / "state.json")
    ids = []
    try:
        yield ids
    finally:
        db.rollback()
        org_purge.purge_orgs(db, ids)


def _seed(ids, *kinds) -> list[UUID]:
    assert ui_shots.cmd_seed(argparse.Namespace(kinds=list(kinds))) == 0
    state = json.loads(ui_shots.STATE.read_text())
    seeded = [UUID(entry["org_id"]) for entry in (state, *state.get("extra_orgs", []))]
    ids.extend(seeded)
    return seeded


def _hub_neighbour(db, ids):
    """A business that is not part of the seed: (org id, its Hub viewer)."""
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.features.hub.services.membership import resolve_viewer
    from tests.factories import OrganisationFactory, UserFactory

    org = OrganisationFactory(name=f"Neighbour {uuid4()}")
    user = UserFactory(org_id=org.id, email=f"neighbour-{uuid4().hex[:8]}@example.test", role=UserRole.ADMIN)
    FeatureSubscriptionRepository(db).grant(org.id, "hub")
    db.commit()
    ids.append(org.id)
    return org.id, resolve_viewer(db, user)


def _member(db, org_id):
    from app.core.db.models.user import User
    from app.features.hub.services.membership import resolve_viewer

    state = json.loads(ui_shots.STATE.read_text())
    assert state["org_id"] == str(org_id)
    return resolve_viewer(db, db.get(User, UUID(state["user_id"])))


def _neighbour_comments(db, viewer, theirs):
    from app.features.hub.services import feed

    feed.add_comment(db, viewer, feed.create_post(db, theirs, kind="update", body="Seeded")["id"], "Mine to keep")


def _neighbour_messages(db, viewer, theirs):
    from app.features.hub.services import messages

    messages.send(db, viewer, messages.start(db, theirs, viewer.id)["id"], "Mine to keep")


def _neighbour_post_shows_seeded_offer(db, viewer, theirs):
    """ON DELETE SET NULL: the neighbour's row would be changed, not deleted."""
    from app.features.hub.models import HubOffer, HubPost

    offer = db.query(HubOffer).filter(HubOffer.org_id == theirs.org_id).first()
    db.add(HubPost(org_id=viewer.org_id, author_id=viewer.id, kind="offer", body="Look at this", offer_id=offer.id))


@pytest.mark.parametrize(
    ("link", "named"),
    [
        (_neighbour_comments, "hub_comments.post_id"),
        (_neighbour_messages, "hub_messages.conversation_id"),
        (_neighbour_post_shows_seeded_offer, "hub_posts.offer_id"),
    ],
)
def test_purge_refuses_when_a_delete_would_touch_a_neighbours_hub_row(db, seed_home, capsys, link, named):
    seeded = _seed(seed_home, "hub")
    neighbour, viewer = _hub_neighbour(db, seed_home)
    link(db, viewer, _member(db, seeded[0]))
    db.commit()
    before = {org_id: _rows(db, org_id) for org_id in (neighbour, *seeded)}

    assert ui_shots.cmd_purge(None) == 1

    assert {org_id: _rows(db, org_id) for org_id in before} == before
    printed = capsys.readouterr().out
    assert "refusing to purge" in printed and named in printed
    assert ui_shots.STATE.exists()


def test_purge_keeps_a_neighbour_the_seeded_org_commented_on(db, seed_home):
    """The link points the other way here, so nothing of the neighbour's is in the way."""
    from app.features.hub.services import feed

    seeded = _seed(seed_home, "hub")
    neighbour, viewer = _hub_neighbour(db, seed_home)
    post = feed.create_post(db, viewer, kind="update", body="Mine to keep")
    before = _rows(db, neighbour)
    feed.add_comment(db, _member(db, seeded[0]), post["id"], "From the seed")
    db.commit()
    # The comment left the neighbour a notification about it, which is the neighbour's own row.
    db.execute(text("DELETE FROM hub_notifications WHERE org_id = :org"), {"org": neighbour})
    db.commit()

    assert ui_shots.cmd_purge(None) == 0

    assert [_rows(db, org_id) for org_id in seeded] == [{}] * len(seeded)
    assert _rows(db, neighbour) == before


def test_purge_of_a_premises_moves_seed_breaks_the_receipt_cycle(db, seed_home):
    """lot -> receipt -> transfer -> source lot: no order of whole-table deletes works."""
    (org_id,) = _seed(seed_home, "premises", "moves")
    assert {"site_stock_transfers", "site_stock_receipts"} <= _rows(db, org_id).keys()
    received = text("SELECT count(*) FROM inventory_items WHERE org_id = :org AND transfer_receipt_id IS NOT NULL")
    assert db.scalar(received, {"org": org_id}) > 0

    assert ui_shots.cmd_purge(None) == 0

    assert _rows(db, org_id) == {}


def test_demo_purge_takes_the_recorded_ids_and_never_a_lookalike_name(db, seed_home, monkeypatch, capsys):
    from app.core.db.models.organisation import Organisation
    from tests.factories import OrganisationFactory

    # Enough history to delete; all of it is built in test_demo_orgs_coverage.py.
    monkeypatch.setattr(
        demo_orgs, "_seed_history", lambda db, org_id, user: ui_shots._seed_stock(db, org_id, InventoryRepository(db))
    )
    lookalike = OrganisationFactory(name=f"{demo_orgs.PREFIX}Real customer {uuid4()}")
    db.commit()
    lookalike_id = lookalike.id
    seed_home.append(lookalike_id)
    before = _rows(db, lookalike_id)

    assert demo_orgs.cmd_purge(None) == 0  # nothing recorded: nothing to delete
    assert _rows(db, lookalike_id) == before

    assert demo_orgs.cmd_load(None) == 0
    loaded = demo_orgs._org_ids()
    seed_home.extend(loaded)
    assert len(loaded) == 2 and lookalike_id not in loaded
    assert demo_orgs.cmd_load(None) == 2
    # Renamed since: still the org that was loaded.
    db.get(Organisation, loaded[0]).name = f"Renamed {uuid4()}"
    db.commit()
    capsys.readouterr()
    assert demo_orgs.cmd_status(None) == 0
    assert "Real customer" not in capsys.readouterr().out

    assert demo_orgs.cmd_purge(None) == 0

    assert [_rows(db, org_id) for org_id in loaded] == [{}, {}]
    assert _rows(db, lookalike_id) == before
    assert demo_orgs._org_ids() == []


def test_demo_load_stops_before_creating_anything_when_an_unrecorded_org_has_the_name(db, seed_home, capsys):
    from tests.factories import OrganisationFactory

    org = OrganisationFactory(name=demo_orgs.ESTABLISHED)
    db.commit()
    seed_home.append(org.id)

    assert demo_orgs.cmd_load(None) == 2

    assert "not recorded" in capsys.readouterr().out
    assert demo_orgs._org_ids() == []


def test_demo_purge_that_fails_exits_non_zero_and_keeps_the_ids(db, seed_home, monkeypatch):
    from tests.factories import OrganisationFactory

    org = OrganisationFactory(name=f"{demo_orgs.PREFIX}{uuid4()}")
    db.commit()
    org_id = org.id
    seed_home.append(org_id)
    demo_orgs._record(org)
    with monkeypatch.context() as broken:
        broken.setattr(org_purge, "purge_orgs", lambda session, org_ids: 0)
        assert demo_orgs.cmd_purge(None) == 1
    assert demo_orgs._org_ids() == [org_id]
