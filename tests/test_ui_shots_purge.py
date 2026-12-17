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

import ui_shots  # noqa: E402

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
