"""`scripts/ui_shots.py seed` finishes for the kinds that used to stop part way (WB UI-SHOTS-SEED-CRASHES)."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import ui_shots  # noqa: E402

from app.core.db.models.site_transfer import SiteStockTransfer  # noqa: E402
from app.core.db.models.stocktake import Stocktake, StocktakeLine  # noqa: E402
from tests import org_purge  # noqa: E402


@pytest.fixture
def seed(db, tmp_path, monkeypatch):
    """seed(*kinds) -> the seeded organisation's id."""
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setattr(ui_shots, "HOME", tmp_path)
    monkeypatch.setattr(ui_shots, "STATE", tmp_path / "state.json")

    def run(*kinds):
        assert ui_shots.cmd_seed(argparse.Namespace(kinds=list(kinds))) == 0
        return UUID(json.loads(ui_shots.STATE.read_text())["org_id"])

    yield run
    db.rollback()
    if ui_shots.STATE.exists():  # written before the first kind, so a seed that failed is removed too
        org_purge.purge_orgs(db, [UUID(json.loads(ui_shots.STATE.read_text())["org_id"])])


def test_the_stocktake_under_way_always_shows_each_kind_of_difference(db, seed):
    """Which lot was which came from random ids: one time in four a tank within its tolerance was the one to
    investigate, and the seed stopped."""
    org_id = seed("stock", "stocktake")
    under_way = db.query(Stocktake).filter(Stocktake.org_id == org_id, Stocktake.status != "done").one()
    lines = db.query(StocktakeLine).filter(StocktakeLine.stocktake_id == under_way.id).all()
    assert Counter(line.status for line in lines) == {"open": 2, "investigating": 1, "matched": 1}
    differences = {line.counted_quantity - line.expected_quantity for line in lines if line.status == "open"}
    assert differences == {Decimal(-6), Decimal(2)}


@pytest.mark.parametrize(
    "kinds",
    [
        ("compliance", "premises", "moves"),  # Compliance refuses to move a product it can't identify
        ("lineage", "sales", "premises", "moves", "excise", "transfers"),  # excise moves stock to a rep's car
    ],
)
def test_premises_and_moves_seed_with_the_customs_kinds_in_any_order(db, seed, kinds):
    org_id = seed(*kinds)
    assert db.query(SiteStockTransfer).filter(SiteStockTransfer.org_id == org_id).count() == 4
