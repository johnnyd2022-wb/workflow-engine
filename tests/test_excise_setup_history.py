"""EXCISE-SETUP-NO-HISTORY: who changed a product's Customs setup, when, and from what to what. It was never kept, so
nobody could tell an auditor why the duty on a product moved.
"""

import ast
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import insert, update

from app.core.db import SessionLocal
from app.core.db.models.entity_event import EntityEvent
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.modules.nz_alcohol import excise
from app.features.compliant.product_setup_history import EVENT, SetupBulkWriteError
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_excise_setup_old_page import gin  # noqa: F401 -- fixture
from tests.test_nameid_excise import PRODUCTS_API, SEPT, world  # noqa: F401 -- fixture

ENTRY_API = "/api/compliant/nz-alcohol/excise?period=2026-09-01"
MARK_API = f"{PRODUCTS_API}/not-alcohol"


def _said(row):
    return [change["changes"] for change in row["history"]]


def _events(gin):  # noqa: F811
    gin["db"].rollback()
    return (
        gin["db"].query(EntityEvent).filter_by(org_id=gin["org"].id, event_type=EVENT).order_by(EntityEvent.seq).all()
    )


@pytest.fixture
def profile(gin):  # noqa: F811
    return gin["db"].query(AlcoholProductProfile).filter_by(org_id=gin["org"].id, output_id=gin["harbour"]).one()


def test_each_change_is_kept_with_who_when_and_both_values(gin):  # noqa: F811
    gin["save"](gin["row"](), pack_volume_ml="750", abv_fallback="42.5")
    gin["save"](gin["row"](), tariff_item="")
    gin["save"](gin["row"](), excise_category="gin")
    row = gin["row"]()
    assert _said(row)[:3] == [
        ["Product type set to Gin"],
        ["Tariff item override cleared (it was TEST-HARBOUR)"],
        ["Pack size changed from 700 mL to 750 mL", "ABV fallback changed from 40% to 42.5%"],
    ]
    assert all(change["by"] and change["at"] for change in row["history"][:3])
    last = _events(gin)[-1]
    assert last.actor_id is not None and last.actor_type == "user"
    assert last.diff == {"excise_category": {"before": "", "after": "gin"}}


def test_saving_the_same_values_records_nothing(gin):  # noqa: F811
    before = len(_events(gin))
    assert gin["save"](gin["row"](), pack_volume_ml="700.00", abv_fallback="40.0").status_code == 200
    assert len(_events(gin)) == before


def test_marking_and_unmarking_not_alcohol_is_kept(gin):  # noqa: F811
    gin["save"](gin["row"](), abv_fallback="", tariff_item="")
    body = {"output_id": str(gin["harbour"])}
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": True}).status_code == 200
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": True}).status_code == 200
    assert _said(gin["row"]())[0] == ["Marked as not alcohol"]
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": False}).status_code == 200
    assert _said(gin["row"]())[:2] == [["Not alcohol mark removed"], ["Marked as not alcohol"]]


def test_a_change_made_by_a_script_is_kept_too_and_says_no_person_did_it(gin, profile):  # noqa: F811
    profile_id = profile.id
    gin["db"].rollback()

    def script():
        with SessionLocal() as session:
            setup = session.get(AlcoholProductProfile, profile_id)
            session.expire(setup)  # as after a rollback: the old value must still be found
            setup.abv_percent = 45
            session.flush()
            setup.abv_percent = 46
            session.commit()

    with ThreadPoolExecutor(1) as outside_any_request:
        outside_any_request.submit(script).result()
    change = gin["row"]()["history"][0]
    assert (change["by"], change["changes"]) == (None, ["ABV fallback changed from 40% to 46%"])


def test_a_change_that_is_rolled_back_leaves_no_record_and_one_that_is_not_keeps_its_own(gin, profile):  # noqa: F811
    before = len(_events(gin))
    profile.abv_percent = 45
    gin["db"].flush()
    gin["db"].rollback()
    gin["db"].commit()
    assert len(_events(gin)) == before

    profile.abv_percent = 45
    savepoint = gin["db"].begin_nested()
    profile.pack_volume_ml = 500
    gin["db"].flush()
    savepoint.rollback()
    gin["db"].commit()
    assert [e.diff for e in _events(gin)[before:]] == [{"abv_percent": {"before": "40", "after": "45"}}]


def test_deleting_a_setup_is_kept(gin, profile):  # noqa: F811
    gin["db"].delete(profile)
    gin["db"].commit()
    assert _events(gin)[-1].diff["abv_percent"] == {"before": "40", "after": ""}


def test_a_bulk_write_that_would_skip_the_record_is_refused(gin, profile):  # noqa: F811
    db, org_id = gin["db"], gin["org"].id
    writes = (
        lambda: db.query(AlcoholProductProfile).filter_by(org_id=org_id).update({"abv_percent": 1}),
        lambda: db.execute(update(AlcoholProductProfile).values(abv_percent=1)),
        lambda: db.execute(update(AlcoholProductProfile.__table__).values(abv_percent=1)),
        lambda: db.execute(insert(AlcoholProductProfile).values(org_id=org_id, inventory_name="x", product_type="x")),
    )
    for number, write in enumerate(writes):
        with pytest.raises(SetupBulkWriteError):
            write()
            pytest.fail(f"write {number} was allowed")
        db.rollback()


TABLES = r"compliance_(?:alcohol_product_profiles|not_alcohol_products)"
MODELS = {"AlcoholProductProfile", "NotAlcoholProduct"}
RAW = re.compile(
    rf"(?:update|insert\s+into|delete\s+from|merge\s+into|truncate(?:\s+table)?)\s+(?:public\.)?\"?{TABLES}", re.I
)


def _skips_the_record(source: str) -> bool:
    """Raw SQL, a ``bulk_*`` call, ``delete(Model)`` or ``query(Model)….delete()``/``.update()``."""
    if RAW.search(source):
        return True
    if not any(model in source for model in MODELS):
        return False
    for call in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)):
        names = {n.id for arg in call.args for n in ast.walk(arg) if isinstance(n, ast.Name)}
        called = getattr(call.func, "attr", getattr(call.func, "id", ""))
        if MODELS & names and (called.startswith("bulk_") or (called in ("delete", "update") and not _loaded(call))):
            return True
        if called in ("delete", "update") and isinstance(call.func, ast.Attribute):
            chain = {n.id for n in ast.walk(call.func.value) if isinstance(n, ast.Name)}
            if MODELS & chain:
                return True
    return False


def _loaded(call: ast.Call) -> bool:
    """``session.delete(row)``: a loaded row, which is recorded."""
    return isinstance(call.func, ast.Attribute) and not any(
        isinstance(a, ast.Name) and a.id in MODELS for a in call.args
    )


def test_no_code_writes_a_setup_in_a_way_that_skips_the_record():
    """What a session can't refuse: raw SQL, SQLAlchemy's bulk_* calls and a bulk delete."""
    for bad in (
        'text("UPDATE compliance_alcohol_product_profiles SET abv_percent = 1")',
        "db.query(AlcoholProductProfile).filter_by(org_id=org_id).delete()",
        "db.execute(delete(AlcoholProductProfile))",
        "db.bulk_update_mappings(AlcoholProductProfile, rows)",
    ):
        assert _skips_the_record(bad), bad
    root = Path(__file__).resolve().parents[1]
    # The one place that takes a mark off with a bulk delete, and records it there.
    recorded = {"app/features/compliant/modules/nz_alcohol/not_alcohol.py"}
    found = set()
    for folder in ("app", "scripts", "bize_mcp"):
        for path in (root / folder).rglob("*.py"):
            name = path.relative_to(root).as_posix()
            if "/migrations/" not in name and _skips_the_record(path.read_text(encoding="utf-8")):
                found.add(name)
    assert found == recorded


def test_the_entry_being_prepared_says_what_changed_and_a_lodged_one_never_does(gin):  # noqa: F811
    gin["sell"](gin["lot"](gin["harbour"]), 10)

    def line():
        draft = gin["client"].get(ENTRY_API).get_json()["draft"]
        return next(row for row in draft["entry"]["lines"] if row["output_id"] == str(gin["harbour"]))

    gin["save"](gin["row"](), pack_volume_ml="750")
    assert line()["setup_changes"][0]["changes"] == ["Pack size changed from 700 mL to 750 mL"]
    # The entry itself holds none of it, so none of it can be lodged.
    entry = excise.draft(gin["db"], gin["org"].id, SEPT, "monthly", today=date(2026, 10, 5))
    assert "setup_changes" not in str(entry)

    period = {"period_start": "2026-09-01", "period_end": "2026-09-30", "lodged_on": "2026-10-05"}
    lodged = gin["client"].post("/api/compliant/nz-alcohol/excise/lodge", json=period)
    assert lodged.status_code == 201, lodged.get_json()
    gin["save"](gin["row"](), pack_volume_ml="500")
    after = gin["client"].get(ENTRY_API).get_json()["draft"]
    assert after["status"] == "lodged" and "setup_changes" not in str(after)
    assert after["entry"]["lines"] == entry["entry"]["lines"]


def test_the_history_is_in_no_activity_feed(gin):  # noqa: F811
    from app.features.activity_log.services.event_visibility import Viewer, visible_to

    gin["save"](gin["row"](), pack_volume_ml="750")
    everything = Viewer(sales=True, people=True, production=True, inventory=True)
    query = gin["db"].query(EntityEvent).filter(EntityEvent.org_id == gin["org"].id, EntityEvent.event_type == EVENT)
    assert query.count() and query.filter(*visible_to(everything)).count() == 0
