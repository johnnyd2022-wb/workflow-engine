"""Someone who works at every site has their role cut back in the moment between a request being let in and being
saved (S2S-SITES-STAFF-NARROWED). Nothing they were saving about a site's stock may go through.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID

import pytest
from flask import g
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.org_role import OrgRole
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from app.core.db.models.user import User, UserRole
from app.core.security.staff_site_recheck import site_tables, still_allowed
from app.core.security.staff_site_roles import lock_role_administration, replace_site_config
from app.core.security.staff_site_scope import load_staff_site_scope
from app.features.compliant.models import ComplianceProfile
from app.features.execution.evidence.evidence_storage import get_storage_root
from tests.factories import InventoryItemFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_staff_site_moves import _change_once_let_in
from tests.test_staff_site_production import (  # noqa: F401
    PNG,
    _books,
    _ids,
    _made,
    _record,
    _start,
    _upload,
    _used,
    floor,
)
from tests.test_staff_site_roles import _person, _role
from tests.test_staff_site_stock import switched_on, two_sites  # noqa: F401
from tests.test_staff_site_transfers import _receive, _send

STOCK = "/api/core/inventory"


@pytest.fixture
def everywhere(floor, db, flask_app):
    """Someone with a role for every site, and a delivery on its way from the shed to the bond store."""
    role = _role(floor.admin)
    person, email = _person(floor.admin, role["value"])
    vault = StockLocation(org_id=floor.org_id, name="Vault", site_id=floor.bond.id, inside_licensed_area=True)
    db.add(vault)
    lot = {"inventory_type": "final_product", "quantity": "9", "unit": "bottles", "supplier_batch_number": "OG-9"}
    InventoryItemFactory(org_id=floor.org_id, site_id=floor.bond.id, name="Bottled gin", **lot)  # to count
    db.commit()
    coming = _send(floor.admin, floor.mine, floor.bond)
    assert coming.status_code == 201, coming.get_json()
    yield SimpleNamespace(
        **vars(floor), role_id=UUID(role["id"]), user_id=person["id"], staff=_login(flask_app, email),
        coming=coming.get_json()["transfer"]["id"], there_step=_ids(db, floor.there)[0], vault=vault.id,
        shows={"quantity_seen": "20", "unit_seen": "kg"},  # what their page has for the lot at the bond store
    )  # fmt: skip
    db.rollback()
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))  # receipts are otherwise immutable
    of = {"o": floor.org_id}
    db.execute(
        text("UPDATE inventory_items SET supplier_batch_number=NULL, transfer_receipt_id=NULL WHERE org_id=:o"), of
    )
    for model in (
        InventoryMovement,
        InventoryWastage,
        SiteStockReceipt,
        SiteStockTransfer,
        LotHold,
        StocktakeResolution,
        StocktakeLine,
        Stocktake,
        ComplianceProfile,
        StockTransfer,
    ):
        db.query(model).filter(model.org_id == floor.org_id).delete(synchronize_session=False)
    db.commit()


# Each acts at the bond store, which is not the site they are left with.
WRITES = {
    "correct a count": lambda w: w.staff.post(f"{STOCK}/{w.theirs}/adjust", json={"new_quantity": "7", **w.shows}),
    "edit a lot": lambda w: w.staff.put(
        f"{STOCK}/{w.theirs}",
        json={"name": "Secret bond gin", "unit": w.unit, "quantity": "7", "supplier": "New Farm", **w.shows},
    ),
    "delete a lot": lambda w: w.staff.delete(f"{STOCK}/{w.theirs}"),
    "add a delivery": lambda w: w.staff.post(
        STOCK,
        json={
            "name": "Orris",
            "quantity": "5",
            "unit": "kg",
            "inventory_type": "raw_material",
            "site_id": str(w.bond.id),
        },
    ),
    "import a file": lambda w: w.staff.post(
        f"{STOCK}/csv-commit", json={"rows": [{"row_index": 2, "name": "Orris", "quantity": "2", "unit": "kg"}]}
    ),
    "hold a lot": lambda w: w.staff.post(f"{STOCK}/{w.theirs}/holds", json={"reason": "Broken seal"}),
    "send a transfer": lambda w: _send(w.staff, w.theirs, w.shed),
    "receive a transfer": lambda w: _receive(w.staff, w.coming),
    "start a batch": lambda w: _start(w.staff, w.process_id, w.bond),
    "record a step": lambda w: _record(w.staff, w.there, w.there_step, [_used(w, w.theirs)], [_made()]),
    "add a file to a batch": lambda w: _upload(w.staff, w.there),
    "move a lot": lambda w: w.staff.post(
        f"{STOCK}/{w.theirs}/move", json={"quantity": "2", "to_location_id": str(w.vault)}
    ),
    "start a stocktake": lambda w: w.staff.post("/api/core/stocktakes", json={"site_id": str(w.bond.id)}),
    "add a place": lambda w: w.staff.post(
        "/api/core/stock-locations", json={"name": "Shelf", "site_id": str(w.bond.id)}
    ),
}


def _state(db, org_id):
    """Everything these can write."""
    books = _books(db, org_id)
    counts = [
        db.execute(text(f"SELECT count(*) FROM {table} WHERE org_id=:o"), {"o": org_id}).scalar()  # noqa: S608
        for table in ("site_stock_transfers", "site_stock_receipts", "stock_locations", "lot_holds", "stocktakes")
    ]
    suppliers = set(db.query(InventoryItem.id, InventoryItem.supplier).filter_by(org_id=org_id))
    return (*books, counts, suppliers)


def _narrow(session, org_id, role_id, site_id):
    lock_role_administration(session, org_id)
    replace_site_config(session, session.get(OrgRole, role_id), "selected", frozenset([site_id]))


def _only_look(session, org_id, role_id, _site_id):
    lock_role_administration(session, org_id)
    session.get(OrgRole, role_id).permissions = ["inventory.view", "production.view"]


CHANGED = (403, {"error": "Your access changed. Reload the page and try again.", "code": "access_changed"})


@pytest.mark.parametrize("change", [_narrow, _only_look], ids=["sites", "permission"])
@pytest.mark.parametrize("what", WRITES)
def test_nothing_is_saved_once_their_role_is_cut_back(everywhere, db, switched_on, monkeypatch, what, change):
    """On another connection, straight after the request is let in: fewer sites, or the same sites but only looking."""
    w = everywhere
    before = _state(db, w.org_id)
    _change_once_let_in(monkeypatch, db, w.org_id, lambda admin: change(admin, w.org_id, w.role_id, w.shed.id))
    refused = WRITES[what](w)
    assert _state(db, w.org_id) == before
    if change is _only_look and "transfer" in what:  # these already looked at the permission again
        assert refused.status_code == 400 and "inventory.adjust" in refused.get_json()["error"]
    else:
        assert (refused.status_code, refused.get_json()) == CHANGED


@pytest.mark.parametrize("what", WRITES)
def test_each_of_them_goes_through_otherwise(everywhere, db, switched_on, what):
    """So the test above is refused for the role, not for how it asks."""
    before = _state(db, everywhere.org_id)
    done = WRITES[what](everywhere)
    assert done.status_code in (200, 201), done.get_data(as_text=True)
    assert _state(db, everywhere.org_id) != before


def test_someone_signed_out_of_the_business_mid_request_saves_nothing(everywhere, db, switched_on, monkeypatch):
    before = _state(db, everywhere.org_id)

    def leave(admin):
        admin.get(User, UUID(everywhere.user_id)).is_active = False

    _change_once_let_in(monkeypatch, db, everywhere.org_id, leave)
    refused = WRITES["correct a count"](everywhere)
    assert _state(db, everywhere.org_id) == before
    assert (refused.status_code, refused.get_json()) == CHANGED


def test_more_access_mid_request_is_no_reason_to_refuse(everywhere, db, switched_on, monkeypatch):
    def more(admin):
        role = admin.get(OrgRole, everywhere.role_id)
        role.permissions = [*role.permissions, "sales.view"]

    _change_once_let_in(monkeypatch, db, everywhere.org_id, more)
    assert WRITES["correct a count"](everywhere).status_code == 200


# ---- a built-in role, and every write in stocktakes -----------------------------------------------------------------


def _count_under_way(w, counted=True):
    """A stocktake of the bond store with every line counted, one of them 2 short."""
    started = w.admin.post("/api/core/stocktakes", json={"site_id": str(w.bond.id)})
    assert started.status_code == 201, started.get_json()
    count = started.get_json()
    lines = count["lines"]
    short = next(line for line in lines if Decimal(line["expected"]) == 9)
    for line in lines if counted else ():
        value = "7" if line is short else line["expected"]
        body = {"counted": value}
        assert w.admin.put(f"/api/core/stocktakes/{count['id']}/lines/{line['id']}", json=body).status_code == 200
    return f"/api/core/stocktakes/{count['id']}", f"/api/core/stocktakes/{count['id']}/lines/{short['id']}"


def _explain(client, line):
    return client.post(f"{line}/resolve", json={"reasons": [{"reason": "unexplained_loss", "quantity": "2"}]})


def _explained(w):
    count, line = _count_under_way(w)
    assert _explain(w.admin, line).status_code == 200
    return count, line


# Each: who may, who they become, what is there first, and the request.
STOCKTAKE_WRITES = {
    "stocktake.create_stocktake": (
        UserRole.MEMBER,
        UserRole.SALES,
        lambda w: None,
        lambda c, w, _: c.post("/api/core/stocktakes", json={"site_id": str(w.bond.id)}),
    ),
    "stocktake.count_stocktake_line": (
        UserRole.MEMBER,
        UserRole.SALES,
        lambda w: _count_under_way(w, counted=False),
        lambda c, _, made: c.put(made[1], json={"counted": "7"}),
    ),
    "stocktake.resolve_stocktake_line": (
        UserRole.MEMBER,
        UserRole.SALES,
        _count_under_way,
        lambda c, _, made: _explain(c, made[1]),
    ),
    "stocktake.complete_stocktake": (
        UserRole.MEMBER,
        UserRole.SALES,
        _explained,
        lambda c, _, made: c.post(f"{made[0]}/complete"),
    ),
    "stocktake.update_stocktake_settings": (
        UserRole.COMPLIANCE,
        UserRole.MEMBER,
        lambda w: None,
        lambda c, *_: c.put(
            "/api/core/stocktake-settings", json={"frequency": "quarterly", "bulk_tolerance_percent": "1"}
        ),
    ),
}


def test_every_write_in_stocktakes_is_tried_here(flask_app):
    """A new one has to be added above, and so be shown to check the role again."""
    rules = [rule for rule in flask_app.url_map.iter_rules() if rule.endpoint.startswith("stocktake.")]
    assert {rule.endpoint for rule in rules if rule.methods - {"GET", "HEAD", "OPTIONS"}} == set(STOCKTAKE_WRITES)


def _stocktakes(db, org_id):
    db.rollback()
    db.expire_all()
    return (
        set(db.query(Stocktake.id, Stocktake.status).filter_by(org_id=org_id)),
        set(db.query(StocktakeLine.id, StocktakeLine.counted_quantity, StocktakeLine.status).filter_by(org_id=org_id)),
        db.query(StocktakeResolution).filter_by(org_id=org_id).count(),
        set(db.query(InventoryItem.id, InventoryItem.quantity).filter_by(org_id=org_id)),
        db.query(ComplianceProfile.settings).filter_by(org_id=org_id).scalar(),
    )


@pytest.mark.parametrize("demoted", [True, False])
@pytest.mark.parametrize("what", STOCKTAKE_WRITES)
def test_a_stocktake_write_is_refused_when_a_built_in_role_is_changed(
    everywhere, db, flask_app, switched_on, monkeypatch, what, demoted
):
    """Not only roles somebody made: a Compliance person made Staff may no longer set how often to count."""
    w = everywhere
    role, becomes, prepare, write = STOCKTAKE_WRITES[what]
    db.add(ComplianceProfile(org_id=w.org_id, settings={"stocktake_frequency": "annual"}))
    db.commit()
    made = prepare(w)
    person, email = _person(w.admin, role.value)
    client = _login(flask_app, email)
    before = _stocktakes(db, w.org_id)
    db.commit()

    def demote(admin):
        admin.get(User, UUID(person["id"])).role = becomes

    if demoted:
        _change_once_let_in(monkeypatch, db, w.org_id, demote)
    answer = write(client, w, made)
    if demoted:
        assert (answer.status_code, answer.get_json()) == CHANGED
        assert _stocktakes(db, w.org_id) == before
    else:
        assert answer.status_code in (200, 201), answer.get_json()
        assert _stocktakes(db, w.org_id) != before


# ---- a file is not lost with a refused request ----------------------------------------------------------------------


def test_a_refused_deletion_keeps_the_file(everywhere, db, switched_on, monkeypatch):
    """Codex on !1054: the record came back, but its file was already gone."""
    w = everywhere
    evidence = _upload(w.admin, w.there).get_json()["id"]
    url = f"/api/core/evidence/{evidence}"
    with monkeypatch.context() as patch:
        _change_once_let_in(patch, db, w.org_id, lambda admin: _narrow(admin, w.org_id, w.role_id, w.shed.id))
        refused = w.staff.delete(url)
    assert (refused.status_code, refused.get_json()) == CHANGED
    kept = w.admin.get(f"{url}/download")
    assert (kept.status_code, kept.data) == (200, PNG)
    assert w.admin.delete(url).status_code == 200
    assert not list(get_storage_root().glob(f"*/{w.there}/*")), "and a deletion that is saved still removes it"
    assert w.admin.get(f"{url}/download").status_code == 404


# ---- taking turns ----------------------------------------------------------------------------------------------


def _waits_on(session, pid):
    waiting = text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))")
    deadline = monotonic() + 8
    while monotonic() < deadline:
        if session.scalar(waiting, {"pid": pid}):
            return True
        session.rollback()  # inside one transaction PostgreSQL keeps showing the connections it had at the first look
        sleep(0.02)
    return False


def test_a_change_already_under_way_is_waited_for(everywhere, db, switched_on):
    w = everywhere
    before = _state(db, w.org_id)
    db.commit()
    with Session(db.bind) as admin, Session(db.bind) as watcher, ThreadPoolExecutor(1) as pool:
        pid = admin.scalar(text("SELECT pg_backend_pid()"))
        _narrow(admin, w.org_id, w.role_id, w.shed.id)
        admin.flush()
        saving = pool.submit(WRITES["correct a count"], w)
        try:
            waited = _waits_on(watcher, pid)
        finally:
            admin.commit()
        refused = saving.result(timeout=15)
    assert waited
    assert (refused.status_code, refused.get_json()) == CHANGED
    assert _state(db, w.org_id) == before


def _another_role(session, org_id, role_id, _site_id):
    lock_role_administration(session, org_id)
    session.query(User).filter(User.org_id == org_id, User.custom_role_id == role_id).one().custom_role_id = None


@pytest.mark.parametrize("change", [_narrow, _only_look, _another_role], ids=["sites", "permission", "another role"])
def test_once_checked_a_change_waits_for_the_save(everywhere, db, switched_on, change):
    w = everywhere

    def cut_back():
        with Session(db.bind) as admin:
            change(admin, w.org_id, w.role_id, w.shed.id)
            admin.commit()

    with Session(db.bind) as saving, Session(db.bind) as watcher, ThreadPoolExecutor(1) as pool:
        pid = saving.scalar(text("SELECT pg_backend_pid()"))
        assert still_allowed(saving, load_staff_site_scope(saving, w.org_id, UUID(w.user_id)))
        changing = pool.submit(cut_back)
        try:
            assert _waits_on(watcher, pid)
        finally:
            saving.rollback()
        changing.result(timeout=15)


# ---- the edges -------------------------------------------------------------------------------------------------


def test_switched_off_it_asks_the_database_nothing(everywhere, db, monkeypatch):
    from app.core.security import staff_site_recheck

    monkeypatch.setattr(staff_site_recheck, "still_allowed", lambda *_: pytest.fail("checked with the switch off"))
    asked = []

    def note(_conn, _cursor, statement, *_):
        asked.append(statement)

    event.listen(Engine, "before_cursor_execute", note)
    try:
        assert WRITES["correct a count"](everywhere).status_code == 200
        with_it = list(asked)
        asked.clear()
        everywhere.shows["quantity_seen"] = "7"
        event.remove(Session, "before_commit", staff_site_recheck._before_commit)
        try:
            assert WRITES["correct a count"](everywhere).status_code == 200
        finally:
            event.listen(Session, "before_commit", staff_site_recheck._before_commit, propagate=True)
    finally:
        event.remove(Engine, "before_cursor_execute", note)
    assert with_it and [s for s in with_it if "FOR SHARE" in s] == [s for s in asked if "FOR SHARE" in s]


def test_a_second_connection_saving_first_does_not_hide_the_write(everywhere, db, switched_on):
    """Audit entries and events commit on their own connection, mid-request."""
    from app.core.security import staff_site_recheck

    w, app = everywhere, everywhere.staff.application
    with app.test_request_context("/"), Session(db.bind) as stock:
        g.staff_site_scope = load_staff_site_scope(stock, w.org_id, UUID(w.user_id))
        g.permissions_let_in = frozenset({"inventory.adjust"})
        stock.execute(text("UPDATE stock_locations SET name = name WHERE org_id=:o"), {"o": w.org_id})
        with Session(db.bind) as admin:
            _narrow(admin, w.org_id, w.role_id, w.shed.id)
            admin.commit()  # writes no stock, so it goes through
        with pytest.raises(staff_site_recheck.SiteAccessChangedError):
            stock.commit()


def test_every_table_about_a_site_or_its_stock_counts():
    """Worked out from the foreign keys. A table that leaves this list has stopped being checked."""
    tables = site_tables()
    assert {
        "sites", "stock_locations", "inventory_items", "inventory_movements", "inventory_wastage", "lot_holds",
        "executions", "execution_steps", "execution_evidence", "site_stock_transfers", "site_stock_receipts",
        "stock_transfers", "stocktakes", "stocktake_lines", "stocktake_resolutions", "recalls", "planning_batches",
        "crm_sales_fifo_allocations", "sales_returns", "tasting_allocations", "contract_dispatch_lines",
        "contract_material_receipts", "purchase_allocations", "lot_cost_entries",
    } <= tables  # fmt: skip
    assert tables.isdisjoint({"users", "org_roles", "org_role_sites", "organisations"})  # an admin edits their own role


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE inventory_items SET quantity = 1",
        'update "inventory_items" set quantity = 1',
        "DELETE FROM ONLY public.inventory_items",
        "INSERT INTO inventory_movements (id) VALUES (1)",
        "WITH gone AS (DELETE FROM lot_holds RETURNING id) SELECT id FROM gone",
    ],
)
def test_sql_written_by_hand_counts_too(sql):
    from app.core.security.staff_site_recheck import _WRITTEN

    assert not site_tables().isdisjoint(_WRITTEN.findall(sql))
