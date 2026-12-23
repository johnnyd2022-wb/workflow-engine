"""Stock missing at a stocktake, with several sites on (S2S-SITES-WRITEOFF).

Nothing travels when stock is found missing, so there is no dispatch or receipt to record. The loss is a removal
from the licence covering the place it was counted at, once, and ordinary moves out keep needing a dispatch."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.process import ProcessCategory
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from app.core.db.models.user import User
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.features.compliant.modules.nz_alcohol import excise, premises
from app.features.compliant.platform.stock_movements import evaluate_stock_movement, prepare_stock_movement
from app.features.site_transfers import service
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_customs_premises import coverage_data, licence_data
from tests.test_excise import GIN, world  # noqa: F401
from tests.test_excise_per_cca import two_ccas  # noqa: F401

AUG, SEP, OCT = date(2026, 8, 1), date(2026, 9, 1), date(2026, 10, 1)
COUNTED = "2026-08-25"
WRITE_OFFS = ("removed_unrecorded", "unexplained_loss")


@pytest.fixture
def sites(two_ccas):
    db, org = two_ccas["db"], two_ccas["org"]
    by_name = {s.name: s for s in db.query(Site).filter(Site.org_id == org.id)}
    yield {**two_ccas, "main": by_name["Main site"], "bond": by_name["Bond store"]}
    db.rollback()
    # Receipt lots share a batch: name them apart before two_ccas clears their (test-only) receipt links.
    for lot in db.query(InventoryItem).filter(
        InventoryItem.org_id == org.id, InventoryItem.transfer_receipt_id.is_not(None)
    ):
        db.execute(text("UPDATE inventory_items SET supplier_batch_number = NULL WHERE id = :id"), {"id": lot.id})
    for model in (StocktakeResolution, StocktakeLine, Stocktake, InventoryMovement, InventoryWastage):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _count(sites, lot, short, counted_on=COUNTED):
    """Count the lot's site, find ``short`` missing from it, and return that line's address."""
    client = sites["client"]
    body = client.post("/api/core/stocktakes", json={"counted_on": counted_on, "site_id": str(lot.site_id)}).get_json()
    line = next(x for x in body["lines"] if x["item_id"] == str(lot.id))
    url = f"/api/core/stocktakes/{body['id']}/lines/{line['id']}"
    counted = client.put(url, json={"counted": str(int(line["expected"]) - short)})
    assert counted.status_code == 200, counted.get_json()
    return url


def _resolve(sites, url, *reasons):
    return sites["client"].post(url + "/resolve", json={"reasons": list(reasons)})


def _lot(sites, batch):
    return sites["db"].query(InventoryItem).filter_by(org_id=sites["org"].id, supplier_batch_number=batch).one()


def _moved_out(sites, licence, period=AUG):
    d = excise.draft(sites["db"], sites["org"].id, period, "monthly", today=date(2026, 12, 20), licence_id=licence.id)
    assert d["problems"] == []
    lines = [r for line in d["lines"] for r in line["removals"] if r["kind"] == "moved_out"]
    return [(r["quantity"], r["date"]) for r in lines], [(a["quantity"], a["date"]) for a in d["adjustments"]]


@pytest.mark.parametrize("reason", WRITE_OFFS)
@pytest.mark.parametrize(("batch", "licence", "other"), [("MAIN", "lma", "oss"), ("BOND", "oss", "lma")])
def test_missing_stock_is_on_its_own_licences_entry_once(sites, batch, licence, other, reason):
    lot = _lot(sites, batch)
    before = lot.quantity
    response = _resolve(sites, _count(sites, lot, 2), {"reason": reason, "quantity": "2"})
    assert response.status_code == 200, response.get_json()
    line = next(x for x in response.get_json()["lines"] if x["item_id"] == str(lot.id))
    (resolution,) = line["resolutions"]
    assert resolution["dutiable"] is True and resolution["system_place"] is True
    assert resolution["raise_with_customs"] is (reason == "unexplained_loss")
    assert resolution["occurred_on"] == COUNTED  # the count's date unless one is given

    db = sites["db"]
    db.expire_all()
    assert lot.quantity == before - 2
    assert _moved_out(sites, sites[licence]) == ([("2", COUNTED)], [])
    assert _moved_out(sites, sites[other]) == ([], [])
    gone = db.query(InventoryItem).filter(InventoryItem.org_id == sites["org"].id, InventoryItem.quantity == 2).one()
    assert gone.site_id == lot.site_id


def test_a_loss_at_an_unlicensed_shop_was_duty_paid_already(sites):
    url = _count(sites, _lot(sites, "SHOP"), 2)
    response = _resolve(sites, url, {"reason": "unexplained_loss", "quantity": "2"})
    assert response.status_code == 200, response.get_json()
    line = next(x for x in response.get_json()["lines"] if x["batch"] == "SHOP")
    assert line["resolutions"][0]["dutiable"] is False
    assert _moved_out(sites, sites["lma"]) == _moved_out(sites, sites["oss"]) == ([], [])


def _made_and_sent(sites, quantity, docket, lot=None):
    """Gin bottled at the main site, sent to the bond store under a Customs approval, and received there."""
    db, org = sites["db"], sites["org"]
    actor = db.query(User).filter(User.org_id == org.id).first()
    transfer, _ = service.dispatch(
        db,
        org.id,
        actor.id,
        str(uuid4()),
        {
            "source_item_id": str(lot.id),
            "destination_site_id": str(sites["bond"].id),
            "quantity": quantity,
            "carrier": "Own van",
            "consignment_reference": docket,
            "occurred_on": "2026-08-20",
            "approval": {
                "destination_activity": "storage",
                "authority": "prior_customs_approval",
                "reference": "APP-1",
                "approved_on": "2026-08-01",
                "evidence_reference": "Approval letter",
            },
        },
        evaluate_stock_movement,
        prepare_stock_movement,
    )
    receipt, _ = service.receive(
        db, org.id, actor.id, transfer.id, str(uuid4()), {"quantity": quantity}, evaluate_stock_movement
    )
    db.commit()
    return db.query(InventoryItem).filter_by(org_id=org.id, transfer_receipt_id=receipt.id).one()


@pytest.mark.parametrize("reason", WRITE_OFFS)
def test_missing_stock_that_arrived_by_transfer_is_on_the_receiving_licence(sites, reason):
    """Two deliveries of one batch are two lots at the bond store; both can be short."""
    db, org = sites["db"], sites["org"]
    process = ProcessRepository(db).create_process(
        org.id, "Bottling", category=ProcessCategory.MANUFACTURING, is_draft=False
    )
    execution = ExecutionRepository(db).create_execution(org.id, process.id, site_id=sites["main"].id)
    made = sites["repo"].create_inventory_item(
        org_id=org.id,
        name=GIN,
        quantity="40",
        unit="bottles",
        inventory_type="final_product",
        supplier_batch_number="MADE",
        extra_data={"abv_percent": "44"},
        site_id=sites["main"].id,
        source_execution_id=execution.id,
        source_output_id=output_for(db, org.id, GIN),
    )
    arrived = [_made_and_sent(sites, "12", f"MV-{n}", made) for n in (1, 2)]
    for lot in arrived:
        response = _resolve(sites, _count(sites, lot, 3), {"reason": reason, "quantity": "3"})
        assert response.status_code == 200, response.get_json()
    db.expire_all()
    assert [lot.quantity for lot in arrived] == [9, 9]
    assert _moved_out(sites, sites["oss"]) == ([("3", COUNTED)] * 2, [])
    assert _moved_out(sites, sites["lma"]) == ([], [])
    # What is gone keeps its batch and production run, and each move names the lot it was missing from.
    moves = db.query(StockTransfer).filter(StockTransfer.org_id == org.id).all()
    assert {m.from_item_id for m in moves} == {lot.id for lot in arrived}
    (gone,) = {db.get(InventoryItem, m.to_item_id) for m in moves}
    assert (gone.supplier_batch_number, gone.source_execution_id, gone.quantity) == ("MADE", execution.id, 6)


def test_a_loss_in_a_lodged_period_is_carried_once_by_its_own_licence(sites):
    db, org = sites["db"], sites["org"]

    def lodge(period, licence):
        excise.lodge(db, org.id, period, "monthly", period, None, None, today=date(2026, 12, 20), licence_id=licence.id)
        db.commit()

    for licence in (sites["lma"], sites["oss"]):
        lodge(AUG, licence)
    # Two equal losses from one lot on one day: each is its own record.
    url = _count(sites, _lot(sites, "BOND"), 4)
    loss = {"reason": "unexplained_loss", "quantity": "2"}
    assert _resolve(sites, url, loss, loss).status_code == 200
    assert _moved_out(sites, sites["oss"], SEP) == ([], [("2", COUNTED)] * 2)
    assert _moved_out(sites, sites["lma"], SEP) == ([], [])
    lodge(SEP, sites["oss"])
    assert _moved_out(sites, sites["oss"], OCT) == ([], [])


def test_a_date_under_another_licence_is_refused(sites):
    """The bond store changed licence on 10 August: what was missing on the 25th belongs to the new one."""
    db, org = sites["db"], sites["org"]
    from app.features.compliant.models.customs_premises import CustomsCoverage

    old = db.query(CustomsCoverage).filter_by(org_id=org.id, site_id=sites["bond"].id).one()
    old.valid_until = date(2026, 8, 9)
    db.flush()
    new = premises.add_licence(db, org.id, licence_data(number="CCA-3", kind="oss"))
    premises.add_coverage(db, org.id, coverage_data(new, sites["bond"], valid_from="2026-08-10"))
    db.commit()
    lot = _lot(sites, "BOND")
    url = _count(sites, lot, 2)
    loss = {"reason": "unexplained_loss", "quantity": "2"}
    for day in ("2026-08-05", "2025-12-31"):  # the old licence; before any
        refused = _resolve(sites, url, {**loss, "occurred_on": day})
        assert refused.status_code == 400 and "a different licence, or none" in refused.get_json()["error"]
    db.expire_all()
    assert lot.quantity == 50
    assert _resolve(sites, url, {**loss, "occurred_on": "2026-08-12"}).status_code == 200
    assert _moved_out(sites, new) == ([("2", "2026-08-12")], [])
    assert _moved_out(sites, sites["oss"]) == ([], [])


def test_ordinary_moves_out_still_need_a_dispatch(sites):
    """Only a stocktake's own write-off skips it: not a move, stock found elsewhere, or a write-off to a real place."""
    db, org, repo = sites["db"], sites["org"], sites["repo"]
    shop = db.query(StockLocation).filter_by(org_id=org.id, name="Cellar door shop").one()
    lot = _lot(sites, "MAIN")
    with pytest.raises(ValueError, match="requires a recorded dispatch and receipt"):
        repo.move_lot(org.id, lot.id, "2", shop.id, date(2026, 8, 20))
    for place in (shop.id, None):
        with pytest.raises(ValueError, match="stocktake's own place|already there"):
            repo.move_lot(org.id, lot.id, "2", place, date(2026, 8, 20), stocktake_writeoff=True)
    db.rollback()
    url = _count(sites, lot, 2)
    found = _resolve(sites, url, {"reason": "found_elsewhere", "quantity": "2", "location_id": str(shop.id)})
    assert found.status_code == 400 and "dispatch and receipt" in found.get_json()["error"]
    arrived = _made_and_sent(sites, "12", "MV-1", lot)
    with pytest.raises(ValueError, match="Received fragments require"):
        repo.move_lot(org.id, arrived.id, "2", None, date(2026, 8, 20))
    db.rollback()


def test_each_site_has_its_own_write_off_place_told_apart_by_site(sites):
    db, org, client = sites["db"], sites["org"], sites["client"]
    for batch in ("MAIN", "BOND"):
        for _ in range(2):  # the second one reuses the place
            url = _count(sites, _on_hand(sites, batch), 1)
            assert _resolve(sites, url, {"reason": "unexplained_loss", "quantity": "1"}).status_code == 200
    places = db.query(StockLocation).filter_by(org_id=org.id, system_kind="stocktake_loss").all()
    assert {p.site_id for p in places} == {sites["main"].id, sites["bond"].id} and len(places) == 2
    labels = [
        loc["label"] for loc in client.get("/api/core/stock-locations").get_json()["locations"] if loc["system_place"]
    ]
    assert len(set(labels)) == 2 and any("Bond store" in label for label in labels)


def _on_hand(sites, batch):
    db = sites["db"]
    return (
        db.query(InventoryItem).filter_by(org_id=sites["org"].id, supplier_batch_number=batch, location_id=None).one()
    )


# --- a count per site (S2S-SITES-PER-SITE) ---------------------------------------------------


def _start(sites, site=None, counted_on=COUNTED):
    body = {"counted_on": counted_on, **({"site_id": str(site.id)} if site else {})}
    response = sites["client"].post("/api/core/stocktakes", json=body)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def _finish(sites, body, **short):
    """Count every line (``short`` names batches that are short by so many), explain, and finish."""
    client = sites["client"]
    for line in body["lines"]:
        url = f"/api/core/stocktakes/{body['id']}/lines/{line['id']}"
        missing = short.get(line["batch"], 0)
        assert client.put(url, json={"counted": str(int(line["expected"]) - missing)}).status_code == 200
        if missing:
            loss = {"reason": "unexplained_loss", "quantity": str(missing)}
            assert _resolve(sites, url, loss).status_code == 200
    done = client.post(f"/api/core/stocktakes/{body['id']}/complete")
    assert done.status_code == 200, done.get_json()
    return done.get_json()


def _batches(body):
    return sorted(line["batch"] for line in body["lines"])


def test_two_sites_count_at_once_and_neither_touches_the_other(sites):
    client, db = sites["client"], sites["db"]
    main, bond = _start(sites), _start(sites, sites["bond"])
    assert (main["site"], _batches(main)) == ("Main site", ["MAIN", "SHOP"])  # no site given: the default one
    assert (bond["site"], _batches(bond)) == ("Bond store", ["BOND"])
    assert [p["name"] for p in main["places"]] == ["Cellar door shop"] and bond["places"] == []

    # The bond store finishes while the main site is still being counted.
    assert _finish(sites, bond, BOND=2)["status"] == "done"
    assert client.get(f"/api/core/stocktakes/{main['id']}").get_json()["status"] == "counting"
    db.expire_all()
    assert (_lot(sites, "MAIN").quantity, _on_hand(sites, "BOND").quantity) == (100, 48)
    assert client.post(f"/api/core/stocktakes/{main['id']}/complete").status_code == 409  # not counted yet
    assert _finish(sites, main)["status"] == "done"

    # A line can't be reached through the other site's count.
    url = f"/api/core/stocktakes/{main['id']}/lines/{bond['lines'][0]['id']}"
    assert client.put(url, json={"counted": "1"}).status_code == 404
    listed = client.get("/api/core/stocktakes").get_json()["stocktakes"]
    assert {(s["site"], s["status"]) for s in listed} == {("Main site", "done"), ("Bond store", "done")}


def test_a_count_never_moves_stock_to_or_from_another_site(sites):
    shop = sites["db"].query(StockLocation).filter_by(org_id=sites["org"].id, name="Cellar door shop").one()
    client = sites["client"]
    body = _start(sites, sites["bond"])
    url = f"/api/core/stocktakes/{body['id']}/lines/{body['lines'][0]['id']}"
    for counted, reason in (("48", "found_elsewhere"), ("52", "returned")):
        assert client.put(url, json={"counted": counted}).status_code == 200
        refused = _resolve(sites, url, {"reason": reason, "quantity": "2", "location_id": str(shop.id)})
        assert refused.status_code == 400 and "at another site" in refused.get_json()["error"]


def test_a_site_must_be_one_of_ours_and_active(sites):
    client, db = sites["client"], sites["db"]
    for site_id in (str(uuid4()), "nope"):
        refused = client.post("/api/core/stocktakes", json={"site_id": site_id})
        assert refused.status_code == 400, refused.get_json()
    sites["bond"].is_active = False
    db.commit()
    assert client.post("/api/core/stocktakes", json={"site_id": str(sites["bond"].id)}).status_code == 400


def _reconciled(sites, body):
    out = sites["client"].get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()
    keys = ("opening", "produced_and_in", "removed", "sent_to_sites", "losses", "expected", "counted", "explained")
    return out["since"], {p["product"]: tuple(p[k] for k in keys) for p in out["products"] if "unit" in p}


def test_each_site_reconciles_on_its_own_stock(sites):
    """Bond store: 50 counted, 12 arrive from the main site, 1 sold and 1 missing. The 12 have left the main site
    without being a removal, and nothing one site did shows at the other."""
    first = {site: _finish(sites, _start(sites, site, "2026-08-15")) for site in (sites["main"], sites["bond"])}
    assert len(first) == 2
    main_lot, bond_lot = _lot(sites, "MAIN"), _lot(sites, "BOND")
    _made_and_sent(sites, "12", "MV-1", main_lot)
    from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write

    with allow_inventory_quantity_write(InventoryQuantityWriteReason.MANUAL_API_UPDATE):
        bond_lot.quantity = 49  # the sale below, taken from stock
        sites["db"].commit()
    sites["sell"](bond_lot, "1", date(2026, 8, 22), "INV-LATER")

    main, bond = _start(sites), _start(sites, sites["bond"])
    _finish(sites, bond, BOND=1)
    since, products = _reconciled(sites, bond)
    assert since == "2026-08-15"
    #                      opening  in   removed  sent losses expected counted explained
    assert products == {GIN_LABEL: ("50", "12", "1", "0", "0", "61", "60", "-1")}
    since, products = _reconciled(sites, main)
    assert since == "2026-08-15"
    assert products == {GIN_LABEL: ("100", "0", "0", "12", "0", "88", None, "0")}


GIN_LABEL = GIN


def test_a_dispatch_that_is_already_a_removal_is_not_also_sent(sites):
    """Sent to the duty-paid shop for home consumption: a removal on the bond's entry, listed once."""
    from tests.test_excise_per_cca import _dispatch_for_home_consumption

    _dispatch_for_home_consumption(sites)
    _, products = _reconciled(sites, _start(sites, sites["bond"]))
    assert products[GIN_LABEL][2:4] == ("11", "0")  # the August sale of 5, and the 6 dispatched


def test_each_site_has_its_own_due_date_and_alert(sites):
    from app.features.compliant.modules.nz_alcohol.module import stocktake_alerts
    from app.features.inventory import stocktake

    db, org = sites["db"], sites["org"]
    _finish(sites, _start(sites, sites["main"], "2026-08-20"))
    _finish(sites, _start(sites, sites["bond"], "2026-07-01"))
    today = date(2026, 8, 25)
    plan = stocktake.schedule(db, org.id, {"stocktake_frequency": "monthly"}, today)
    assert [(s["site"], s["next_due"], s["overdue"]) for s in plan["sites"]] == [
        ("Main site", "2026-09-20", False),
        ("Bond store", "2026-08-01", True),
    ]
    # The newer count at the main site doesn't hide the overdue one.
    assert (plan["site"], plan["next_due"], plan["overdue"]) == ("Bond store", "2026-08-01", True)
    alerts = stocktake_alerts(db, org.id, {"stocktake_frequency": "monthly"}, today)
    assert [a["title"] for a in alerts] == ["Stocktake at Bond store due 1 Aug 2026"]


def test_a_count_from_before_sites_were_on_still_covers_the_site_its_stock_is_at(sites):
    from app.features.inventory import stocktake

    db, org = sites["db"], sites["org"]
    whole = _finish(sites, _start(sites, sites["main"], "2026-08-10"))
    db.get(Stocktake, UUID(whole["id"])).site_id = None
    db.commit()
    assert str(stocktake.last_completed(db, org.id, site_id=sites["main"].id).id) == whole["id"]
    assert stocktake.last_completed(db, org.id, site_id=sites["bond"].id) is None


def test_the_position_names_each_sites_places_and_reads_the_register(sites):
    places = sites["client"].get("/api/core/stock-position").get_json()["places"]
    assert [(p["name"], p["inside_licensed_area"]) for p in places] == [
        ("Main site · Main area", True),
        ("Main site · Cellar door shop", False),
        ("Bond store · Main area", True),
    ]


def test_lodged_lal_is_split_by_the_site_it_left(sites):
    db, org = sites["db"], sites["org"]
    for licence in (sites["lma"], sites["oss"]):
        excise.lodge(db, org.id, AUG, "monthly", SEP, None, None, today=date(2026, 12, 20), licence_id=licence.id)
    db.commit()
    lal = {
        name: [row["measure"] for row in excise.lodged_between(db, org.id, None, SEP, sites[name].id)]
        for name in ("main", "bond")
    }
    assert lal == {"main": ["3.08"], "bond": ["1.54"]}  # 10 and 5 bottles of 700 mL at 44%
    assert [row["measure"] for row in excise.lodged_between(db, org.id, None, SEP)] == ["4.62"]
