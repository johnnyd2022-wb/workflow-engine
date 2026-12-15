"""Only the producer chooses which stock signals are public to members."""

import ast
from pathlib import Path

from app.core.db.models.step import Step
from app.core.db.repositories.product_image_repo import ProductImageRepository
from tests.costing_helpers import lot
from tests.hub.conftest import offer_payload
from tests.product_outputs import declare_output


def test_link_and_public_projection(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    db, org = hub.db, hub.orgs["a"].id
    output = declare_output(db, org, "Bottles")
    process = db.query(Step).filter_by(org_id=org).one().process_id
    ProductImageRepository(db).save(org, process, b"photo")
    stock = lot(db, org, "Private lot", 17, "bottles", inventory_type="final_product", source_output_id=output)
    db.commit()
    assert a.get("/api/hub/offer-products").get_json()["products"][0]["id"] == str(output)
    assert b.get("/api/hub/offer-products").get_json()["products"] == []
    body = offer_payload(product_output_id=str(output), product_name="Bottles", quantity_available=999)
    assert b.post("/api/hub/offers", json=body).status_code == 400
    response = a.post("/api/hub/offers", json=body)
    assert response.status_code == 201, response.get_json()
    path = "/api/hub/offers/" + response.get_json()["id"]
    shown = b.get(path).get_json()
    assert shown["availability"] == "In stock"
    assert shown["quantity_available"] is None
    assert all(x not in str(shown) for x in (str(output), str(process), str(stock.id), "Private lot", "cost"))
    assert b.get(shown["image_url"]).data == b"photo"
    assert a.patch(path, json={"stock_visibility": "hidden"}).status_code == 200
    assert b.get(path).get_json()["availability"] is None
    assert a.patch(path, json={"stock_visibility": "exact"}).status_code == 200
    assert b.get(path).get_json()["quantity_available"] == 17
    assert b.post(path + "/order-requests", json={"quantity": 18}).status_code == 400
    stock = db.get(type(stock), stock.id)
    stock.extra_data = {"on_hold": True}
    db.commit()
    assert b.get(path).get_json()["state"] == "sold_out"
    assert b.post(path + "/order-requests", json={"quantity": 1}).status_code == 409
    assert a.patch(path, json={"empty_action": "pause"}).status_code == 200
    assert b.get(path).get_json()["state"] == "paused"
    a.put(path + "/status", json={"status": "withdrawn"})
    assert b.get(path + "/image").status_code == 404


def test_core_does_not_import_hub():
    for path in Path("app/core").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                # Shared metadata registration predates the bridge. Allow only those two imports.
                if (
                    str(path) in {"app/core/db/models/__init__.py", "app/core/db/migrations/env.py"}
                    and node.module == "app.features.hub"
                    and [a.name for a in node.names] == ["models"]
                ):
                    continue
                assert not (node.module or "").startswith("app.features.hub"), path
                if node.module == "app.features":
                    assert "hub" not in {a.name for a in node.names}, path
            if isinstance(node, ast.Import):
                assert not any(a.name.startswith("app.features.hub") for a in node.names), path


def test_publisher_without_inventory_access(hub, monkeypatch):
    from app.features.hub.services.membership import Viewer

    a = hub.login("a_staff")
    output = declare_output(hub.db, hub.orgs["a"].id, "Bottles")
    hub.db.commit()
    body = offer_payload(product_output_id=str(output), product_name="Bottles", stock_visibility="hidden")
    path = "/api/hub/offers/" + a.post("/api/hub/offers", json=body).get_json()["id"]
    can = Viewer.can
    monkeypatch.setattr(
        Viewer, "can", lambda self, permission: permission != "inventory.view" and can(self, permission)
    )
    assert a.get("/api/hub/offer-products").get_json()["products"] == []
    assert a.post("/api/hub/offers", json=body).status_code == 403
    assert a.patch(path, json={"title": "New title"}).status_code == 200
    assert a.patch(path, json={"stock_visibility": "exact"}).status_code == 403


def test_usable_stock_at_nz_midnight(hub, monkeypatch):
    from datetime import UTC, date, datetime, timedelta

    import pytest
    import sqlalchemy as sa

    from app.features.contract_manufacturing.models.orders import ContractCustomer
    from app.features.hub import core_bridge

    db, org = hub.db, hub.orgs["a"].id
    a, b = hub.login("a_staff"), hub.login("b_staff")
    output = declare_output(db, org, "Bottles")
    now = datetime(2026, 1, 1, 11, tzinfo=UTC)
    monkeypatch.setattr(core_bridge, "utc_now", lambda: now)

    def bottles(name):
        return lot(db, org, name, 17, "bottles", inventory_type="final_product", source_output_id=output)

    customer = ContractCustomer(org_id=org, name="Client")
    db.add(customer)
    db.flush()
    # Customer-owned lots must be raw materials (ck_inventory_customer_raw).
    probe = bottles("Producer stock")
    table = probe.__table__
    with (
        pytest.raises(sa.exc.InternalError, match="Recorded stock title and receipt proof are immutable") as error,
        db.begin_nested(),
    ):
        db.execute(
            table.update().where(table.c.org_id == org, table.c.id == probe.id).values(contract_customer_id=customer.id)
        )
    assert error.value.orig.pgcode == "P0001"
    probe.extra_data = {"library_stock": True}
    bottles("Expired").expiry_date = date(2026, 1, 1)
    future = bottles("Not ready").id
    usable = bottles("Available")
    usable.expiry_date = date(2026, 1, 2)
    usable_id = usable.id
    db.commit()

    def dates(db, org_id, lots):
        return {r.id: (now + timedelta(days=1) if r.id == future else None, True) for r in lots}

    monkeypatch.setattr(core_bridge, "_ready_dates", dates)
    monkeypatch.setattr(core_bridge, "_pending_inputs", lambda *_: {str(usable_id): [(3, "bottles")]})
    body = offer_payload(product_output_id=str(output), product_name="Bottles", stock_visibility="exact")
    path = "/api/hub/offers/" + a.post("/api/hub/offers", json=body).get_json()["id"]
    assert b.get(path).get_json()["quantity_available"] == 14
