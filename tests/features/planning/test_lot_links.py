"""DR-P4. A reviewed planning classification does not rewrite inventory lineage or title."""

from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.core.security.tenant_scope import unscoped
from app.features.planning import lot_links, stock
from app.features.planning.request_payloads import PlanningLotInput
from tests.features.planning import test_demand_sources as sources

base_demand_world = sources.base_demand_world
demand_world = sources.demand_world
demand_clients = sources.demand_clients
flask_app = sources.flask_app
TODAY = sources.TODAY


def test_review_keeps_site_hold_owner_and_readiness_rules(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    main, cellar = sources._two_sites(db, org_id)
    ready = TODAY + timedelta(days=2)
    instant = datetime.combine(ready, time(12)).astimezone().isoformat()
    lots = []
    for extra in [{"ready_date_actual": instant}, {"on_hold": True}, {}]:
        lot = sources._stock(db, org_id, output_id, 10, site_id=cellar.id, extra_data=extra)
        lot.source_output_id = None
        lots.append(lot)
    lots[-1].expiry_date = TODAY - timedelta(days=1)
    db.flush()
    assert lot_links.review(db, org_id, main)["lots"] == []
    assert len(lot_links.review(db, org_id, cellar)["lots"]) == 3
    for lot in lots:
        data = PlanningLotInput(site_id=main.id, expected_output_id=None, source_output_id=output_id)
        assert not lot_links.set_link(db, org_id, lot.id, data)
        data.site_id = cellar.id
        assert lot_links.set_link(db, org_id, lot.id, data)

    def supply(site, owner=None):
        return stock.on_hand(db, org_id, output_id, "bottles", site, owner, today=TODAY)[0]

    assert not supply(main)
    assert not supply(cellar, uuid4())
    (resting,) = supply(cellar)
    assert resting.quantity == 10
    assert resting.ready_date == ready
    # An authoritative inventory classification supersedes this planning-only link.
    lots[0].source_output_id = uuid4()
    db.flush()
    assert not supply(cellar)
    stale = next(row for row in lot_links.review(db, org_id, cellar)["lots"] if row["id"] == str(lots[0].id))
    assert stale["unlink_only"]
    assert lot_links.set_link(
        db, org_id, lots[0].id, PlanningLotInput(site_id=cellar.id, expected_output_id=output_id, source_output_id=None)
    )


def test_lot_review_scope_and_validation(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    data = PlanningLotInput(expected_output_id=None, source_output_id=output_id)
    lot = sources._stock(db, org_id, output_id, 12)
    assert not lot_links.set_link(db, org_id, lot.id, data)
    lot.source_output_id = None
    lot.unit = "kg"
    db.flush()
    with pytest.raises(ValueError, match="compatible"):
        lot_links.set_link(db, org_id, lot.id, data)
    lot.extra_data = {"library_stock": True}
    db.flush()
    assert not lot_links.set_link(db, org_id, lot.id, data)


def test_explicit_org_scope_without_automatic_tenant_filter(db, demand_world):
    # Repository predicates must protect both reads and writes even in background sessions.
    own, output, _ = sources._setup(db, demand_world)
    other, foreign_output, _ = sources._setup(db, demand_world, 1)
    with unscoped():
        lot = sources._stock(db, own, output, 4)
        lot.source_output_id = None
        db.flush()
        foreign = PlanningLotInput(source_output_id=foreign_output, expected_output_id=None)
        assert lot_links.review(db, other, None)["lots"] == []
        assert not lot_links.set_link(db, other, lot.id, foreign)
        with pytest.raises(ValueError, match="this business"):
            lot_links.set_link(db, own, lot.id, foreign)
        assert lot_links.set_link(db, own, lot.id, PlanningLotInput(source_output_id=output, expected_output_id=None))
        assert not stock.on_hand(db, other, output, "bottles", None, None, today=TODAY)[0]
        assert not lot_links.set_link(
            db, other, lot.id, PlanningLotInput(expected_output_id=output, source_output_id=None)
        )


@pytest.mark.parametrize("depleted", [False, True])
def test_review_and_revoke_via_api(db, demand_clients, depleted):
    client, org, output = demand_clients[0]
    other, _, foreign = demand_clients[1]
    auditor = demand_clients[2][0]
    lot = InventoryItem(org_id=org, name="Old gin", inventory_type="final_product", quantity=5, unit="bottles")
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.OPENING_BALANCE):
        db.add(lot)
        db.flush()
    lot_id = lot.id
    db.commit()
    try:
        path = "/api/core/planner/lot-links"
        link = f"{path}/{lot_id}"
        body = {"source_output_id": str(output), "expected_output_id": None}
        assert other.get(path).get_json()["lots"] == []
        assert other.post(link, json=body).status_code == 404
        assert auditor.post(link, json=body).status_code == 403
        assert client.post(link, json={**body, "source_output_id": str(foreign)}).status_code == 400
        assert client.post(link, json={**body, "org_id": str(org)}).status_code == 400
        review = client.get(path).get_json()
        assert review["lots"][0]["source_output_id"] is None
        assert review["outputs"][0]["id"] == str(output)
        assert client.post(link, json=body).status_code == 200
        assert client.post(link, json=body).status_code == 409
        assert client.get(path).get_json()["lots"][0]["source_output_id"] == str(output)
        if depleted:
            with allow_inventory_quantity_write(InventoryQuantityWriteReason.REPOSITORY_UPDATE):
                db.get(InventoryItem, lot_id).quantity = 0
                db.flush()
            db.commit()
            assert client.get(path).get_json()["lots"][0]["unlink_only"]
            assert client.post(link, json={**body, "expected_output_id": str(output)}).status_code == 404
        assert client.post(link, json={"source_output_id": None, "expected_output_id": str(output)}).status_code == 200
        lots = client.get(path).get_json()["lots"]
        if depleted:
            assert lots == []
            assert client.post(link, json=body).status_code == 404
        else:
            assert lots[0]["source_output_id"] is None
        audits = db.query(AuditLog).filter_by(org_id=org, entity_id=lot_id, action="planning_lot_link_changed").all()
        assert len(audits) == 2 and all(row.user_id for row in audits)
    finally:
        db.rollback()
        db.query(InventoryItem).filter_by(org_id=org, id=lot_id).delete()
        db.commit()
