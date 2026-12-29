"""EXCISE-SETUP-NO-HISTORY: who changed a product's Customs setup, when, and from what to what. It was never kept, so
nobody could tell an auditor why the duty on a product moved.
"""

import ast
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.db import SessionLocal
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.features.compliant import product_setup_history as history
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseRate
from app.features.compliant.modules.nz_alcohol import excise
from app.features.compliant.product_setup_history import ACTION
from app.features.tastings.services import tasting_service
from tests.factories import UserFactory
from tests.org_purge import purge_orgs
from tests.product_outputs import declare_output
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_excise_setup_old_page import gin  # noqa: F401 -- fixture
from tests.test_nameid_excise import PRODUCTS_API, SEPT, world  # noqa: F401 -- fixture
from tests.test_tastings import payload as tasting

ENTRY_API = "/api/compliant/nz-alcohol/excise?period=2026-09-01"
MARK_API = f"{PRODUCTS_API}/not-alcohol"


def _said(row):
    return [change["changes"] for change in row["history"]]


def _kept(gin):  # noqa: F811
    gin["db"].rollback()
    return gin["db"].query(AuditLog).filter_by(org_id=gin["org"].id, action=ACTION).order_by(AuditLog.timestamp).all()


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
    last = _kept(gin)[-1]
    assert last.user_id is not None
    assert last.meta_data["diff"] == {"excise_category": {"before": "", "after": "gin"}}


def test_saving_the_same_values_records_nothing(gin):  # noqa: F811
    before = len(_kept(gin))
    assert gin["save"](gin["row"](), pack_volume_ml="700.00", abv_fallback="40.0").status_code == 200
    assert len(_kept(gin)) == before


def test_marking_and_unmarking_not_alcohol_is_kept(gin):  # noqa: F811
    gin["save"](gin["row"](), abv_fallback="", tariff_item="")
    body = {"output_id": str(gin["harbour"])}
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": True}).status_code == 200
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": True}).status_code == 200
    assert _said(gin["row"]())[0] == ["Marked as not alcohol"]
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": False}).status_code == 200
    assert _said(gin["row"]())[:2] == [["Not alcohol mark removed"], ["Marked as not alcohol"]]


def test_what_it_was_before_is_what_was_saved_not_what_this_session_last_read(gin, profile):  # noqa: F811
    """Codex on !1083: 40 was read, a colleague saved 45, then 46 is saved. That is 45 to 46, not 40 to 46."""
    assert profile.abv_percent == 40  # still loaded in this session
    with SessionLocal() as colleague:
        setup = colleague.get(AlcoholProductProfile, profile.id)
        before = history.values(setup)
        setup.abv_percent = 45
        history.record_change(colleague, setup, before)
        colleague.commit()
    page = {**gin["row"](), "abv_fallback": "45"}
    assert gin["save"](page, abv_fallback="46").status_code == 200
    assert _said(gin["row"]())[:2] == [
        ["ABV fallback changed from 45% to 46%"],
        ["ABV fallback changed from 40% to 45%"],
    ]


def test_a_record_stands_or_falls_with_its_change_through_savepoints(gin, profile):  # noqa: F811
    """Codex on !1083: a savepoint undone after the change must take only its own change's record with it."""
    db, already = gin["db"], len(_kept(gin))

    def save(strength):
        before = history.values(profile)
        profile.abv_percent = strength
        history.record_change(db, profile, before)

    save(45)
    undone = db.begin_nested()
    with db.begin_nested():
        save(50)
    undone.rollback()
    db.commit()
    assert [event.meta_data["diff"]["abv_percent"] for event in _kept(gin)[already:]] == [
        {"before": "40", "after": "45"}
    ]
    assert gin["row"]()["abv_fallback"] == "45"

    save(60)
    db.close()  # without a commit; the session is used again
    db.commit()
    assert len(_kept(gin)) == already + 1


def test_a_save_that_is_refused_records_nothing_and_a_lost_record_saves_nothing(gin, monkeypatch):  # noqa: F811
    before, page = len(_kept(gin)), gin["row"]()
    assert gin["save"]({**page, "pack_volume_ml": "1000"}, pack_volume_ml="750").status_code == 409
    assert len(_kept(gin)) == before

    def fails(*_args, **_kwargs):
        raise RuntimeError("the event could not be written")

    monkeypatch.setattr(history, "record", fails)
    monkeypatch.setitem(gin["client"].application.config, "PROPAGATE_EXCEPTIONS", False)
    monkeypatch.setitem(gin["client"].application.config, "TESTING", False)
    assert gin["save"](page, pack_volume_ml="750").status_code == 500
    gin["db"].rollback()
    assert gin["row"]()["pack_volume_ml"] == "700"


def test_the_older_create_form_records_the_kind_of_drink_too(gin):  # noqa: F811
    """Codex on !1083: it sets the kind of drink, which decides how its strength may be measured, and no category."""
    output = declare_output(gin["db"], gin["org"].id, "Porch Ale", workflow="Porch Ale")
    body = {"output_id": str(output), "product_type": "beer", "abv_percent": "5"}
    made = gin["client"].post("/api/compliant/alcohol-products", json=body)
    assert made.status_code == 201, made.get_json()
    assert _kept(gin)[-1].meta_data["diff"] == {
        "product_type": {"before": "", "after": "beer"},
        "abv_percent": {"before": "", "after": "5"},
    }
    rows = gin["client"].get(PRODUCTS_API).get_json()["products"]
    row = next(p for p in rows if p["output_id"] == str(output))
    assert _said(row) == [["Kind of drink set to Beer", "ABV fallback set to 5%"]]


# ── nothing writes a setup without recording it ──────────────────────────────

MODELS = {"AlcoholProductProfile", "NotAlcoholProduct"}
TABLES = r"compliance_(?:alcohol_product_profiles|not_alcohol_products)"
RAW = re.compile(
    rf"(?:update|insert\s+into|delete\s+from|merge\s+into|truncate(?:\s+table)?)\s+(?:public\.)?\"?{TABLES}", re.I
)
# Column names only this table has. The others are looked for in files that name the model.
OWN = {"excise_category", "pack_volume_ml", "customs_product_code"}


def _names(node) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _writes(node, columns: set[str], named: bool) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(RAW.search(node.value))
    if isinstance(node, ast.Attribute):
        return isinstance(node.ctx, ast.Store | ast.Del) and node.attr in columns
    if not isinstance(node, ast.Call):
        return False
    called = getattr(node.func, "attr", getattr(node.func, "id", ""))
    if called in MODELS:
        return True
    if called == "setattr":
        return named  # which column isn't known until it runs
    changes = called in ("insert", "update", "delete") or called.startswith("bulk_")
    return changes and bool(MODELS & _names(node))


def _any(nodes, columns: set[str]) -> bool:
    nodes = list(nodes)
    named = any(isinstance(n, ast.Name) and n.id in MODELS for n in nodes)
    return any(_writes(n, columns, named) for n in nodes)


def _records(function) -> bool:
    calls = (n.func for n in ast.walk(function) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute))
    return any(c.attr in ("record", "record_change") and "product_setup_history" in _names(c) for c in calls)


def _unrecorded(source: str) -> list[str]:
    """Functions in ``source`` that write a setup, or a "Not alcohol" mark, and don't record it."""
    named = any(model in source for model in MODELS)
    if not named and not RAW.search(source) and not any(column in source for column in OWN):
        return []
    tree, columns = ast.parse(source), set(history.RECORDED) if named else OWN
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    inside = {id(n) for f in functions for n in ast.walk(f)}
    outside = [n for n in ast.walk(tree) if id(n) not in inside]
    found = [f.name for f in functions if not _records(f) and _any(ast.walk(f), columns)]
    return found + ["the module itself"] * _any(outside, columns)


@pytest.mark.parametrize(
    "write",
    [
        "db.add(AlcoholProductProfile(org_id=org_id))",
        "profile.pack_volume_ml = 500",
        "db.query(AlcoholProductProfile).filter_by(org_id=org_id).update({'abv_percent': 1})",
        "db.query(NotAlcoholProduct).filter_by(org_id=org_id).delete()",
        "db.execute(update(AlcoholProductProfile).values(abv_percent=1))",
        "db.bulk_update_mappings(AlcoholProductProfile, rows)",
        "setattr(db.get(AlcoholProductProfile, key), column, 1)",
        "db.execute(text('UPDATE compliance_alcohol_product_profiles SET abv_percent = 1'))",
    ],
)
def test_the_check_below_sees_each_way_of_writing_a_setup(write):
    assert _unrecorded(f"def save(db):\n    {write}\n") == ["save"]
    recorded = "product_setup_history.record_change(db, profile, before)"
    assert _unrecorded(f"def save(db):\n    {write}\n    {recorded}\n") == []


def test_every_function_that_writes_a_setup_records_it():
    root = Path(__file__).resolve().parents[1]
    # These make up a business for demos and screenshots, so there is nobody to name.
    seeds = {"scripts/demo_orgs.py", "scripts/ui_shots.py"}
    found = {}
    for folder in ("app", "scripts", "bize_mcp"):
        for path in (root / folder).rglob("*.py"):
            name = path.relative_to(root).as_posix()
            if "/migrations/" not in name and name not in seeds:
                functions = _unrecorded(path.read_text(encoding="utf-8"))
                if functions:
                    found[name] = functions
    assert found == {}


@pytest.fixture
def gin_and_its_tastings(gin):  # noqa: F811
    yield gin
    db, org = gin["db"], gin["org"]
    db.rollback()
    org_id = org.id
    db.expunge(org)  # the shared fixture still reads its id
    purge_orgs(db, {org_id})  # tastings hold their stock, which that fixture would try to delete first


@pytest.mark.parametrize("carried", [False, True], ids=["this-period", "carried-from-an-earlier-one"])
def test_a_tastings_line_says_so_too_and_keeps_the_duty_it_left_with(gin_and_its_tastings, carried):
    world = gin_and_its_tastings  # noqa: F811
    db, org = world["db"], world["org"]
    rep = UserFactory(org_id=org.id, email=f"tasting-{uuid4()}@example.test", role=UserRole.ADMIN)
    lot = world["lot"](world["harbour"])
    lot.extra_data = {"opening_stock": True, "abv_percent": "40", "batch_number": "B-1"}
    db.commit()
    if carried:
        excise.lodge(db, org.id, SEPT, "monthly", date(2026, 10, 5), "NIL", rep.id, today=date(2026, 10, 5))
        db.commit()
    event = tasting_service.save_event(db, org.id, rep.id, tasting(rep, lot))
    tasting_service.dispatch(db, org.id, rep.id, event.id, {"actual_date": "2026-09-15"}, str(uuid4()))
    db.commit()

    def line():
        api = "/api/compliant/nz-alcohol/excise?period=" + ("2026-10-01" if carried else "2026-09-01")
        (row,) = world["client"].get(api).get_json()["draft"]["entry"]["lines"]
        assert bool(row.get("late")) is carried
        return row

    before = line()
    assert before["setup_changes"] == []
    assert world["save"](world["row"](), pack_volume_ml="750").status_code == 200
    after = line()
    assert [c["changes"] for c in after.pop("setup_changes")] == [["Pack size changed from 700 mL to 750 mL"]]
    before.pop("setup_changes")
    assert after == before and Decimal(after["duty"]) == Decimal("5.60")  # 2 x 700 mL at 40% x $10, as it left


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


def test_no_version_of_the_app_can_show_it_in_an_activity_feed(gin):  # noqa: F811
    """Codex on !1083: after a rollback, the version before this showed each change, and who made it, to Sales on Home.
    It shows every kind of event it doesn't know, so there must be no event at all."""

    def events():
        gin["db"].rollback()
        return gin["db"].query(EntityEvent).filter(EntityEvent.org_id == gin["org"].id).count()

    before, already = events(), len(_kept(gin))
    gin["save"](gin["row"](), pack_volume_ml="750", abv_fallback="", tariff_item="")
    body = {"output_id": str(gin["harbour"])}
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": True}).status_code == 200
    assert gin["client"].put(MARK_API, json={**body, "not_alcohol": False}).status_code == 200
    assert events() == before
    assert len(_kept(gin)) == already + 3


RATES_API = "/api/compliant/nz-alcohol/excise/rates"


def test_a_duty_rate_says_who_added_it_and_when(gin):  # noqa: F811
    """EXCISE-RATE-NO-WHO: a rate changes every entry that uses it, and only its date was kept."""
    client, db, org = gin["client"], gin["db"], gin["org"]
    older = ExciseRate(org_id=org.id, tariff_item="OLDER", rate_per_lal=50, effective_from=date(2026, 7, 1))
    db.add(older)
    db.commit()
    rate = {"tariff_item": "99.45.35A", "rate_per_lal": "64.1", "effective_from": "2026-07-01"}
    added = client.post(RATES_API, json=rate)
    assert added.status_code == 200, added.get_json()
    for answer in (added, client.get(RATES_API)):
        rows = {r["tariff_item"]: r for r in answer.get_json()["rates"]}
        assert rows["99.45.35A"]["added_by"] and rows["99.45.35A"]["added_at"]
        assert rows["OLDER"]["added_by"] is None and rows["OLDER"]["added_at"]  # from before this was kept
    last = _kept(gin)[-1]
    assert last.user_id is not None and str(last.entity_id) == rows["99.45.35A"]["id"]
    assert last.meta_data["diff"] == {"rate": {"before": "", "after": "64.1"}}

    # The same one again is refused, and leaves no record. Nor does a rate show in a product's own history.
    before = len(_kept(gin))
    assert client.post(RATES_API, json=rate).status_code == 409
    assert len(_kept(gin)) == before
    assert not any("rate" in words.lower() for change in _said(gin["row"]()) for words in change)


def test_a_duty_rate_is_not_added_without_its_record(gin, monkeypatch):  # noqa: F811
    def fails(*_args, **_kwargs):
        raise RuntimeError("the record could not be written")

    monkeypatch.setattr(history, "record", fails)
    rate = {"tariff_item": "99.45.35A", "rate_per_lal": "64.1", "effective_from": "2026-07-01"}
    monkeypatch.setitem(gin["client"].application.config, "PROPAGATE_EXCEPTIONS", False)
    monkeypatch.setitem(gin["client"].application.config, "TESTING", False)
    assert gin["client"].post(RATES_API, json=rate).status_code == 500
    gin["db"].rollback()
    assert gin["db"].query(ExciseRate).filter_by(org_id=gin["org"].id, tariff_item="99.45.35A").count() == 0
