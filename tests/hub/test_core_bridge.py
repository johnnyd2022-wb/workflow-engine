"""Only the producer chooses which stock signals are public to members."""

import ast
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.step import Step
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.product_image_repo import ProductImageRepository
from app.core.security.tenant_scope import tenant_scope
from app.core.services.lot_holds import place_hold, release_hold
from app.features.contract_manufacturing.models.orders import ContractCustomer
from app.features.hub import core_bridge
from app.features.hub.services.membership import Viewer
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
    assert a.patch(path, json={"product_output_id": None}).status_code == 200
    assert a.patch(path, json={"product_output_id": str(output)}).status_code == 403


def test_usable_stock_at_nz_midnight(hub, monkeypatch):
    db, org = hub.db, hub.orgs["a"].id
    a, b = hub.login("a_staff"), hub.login("b_staff")
    output = declare_output(db, org, "Bottles")
    now = datetime(2026, 1, 1, 11, tzinfo=UTC)
    monkeypatch.setattr(core_bridge, "utc_now", lambda: now)

    def bottles(name):
        return lot(db, org, name, 17, "bottles", inventory_type="final_product", source_output_id=output)

    bottles("Expired").expiry_date = date(2026, 1, 1)
    bottles("Not ready").extra_data = {"ready_date_actual": (now + timedelta(hours=1)).isoformat()}
    usable = bottles("Available")
    usable.expiry_date = date(2026, 1, 2)
    bottles("Library stock").extra_data = {"library_stock": True}
    process_id = db.query(Step.process_id).filter_by(org_id=org).scalar()
    execution = ExecutionRepository(db).create_execution(org, process_id, commit=False)
    pending = db.query(ExecutionStep).filter_by(org_id=org, execution_id=execution.id).one()
    pending.actual_inputs = [{"inventory_item_id": str(usable.id), "quantity": "3", "unit": "bottles"}]
    db.commit()
    body = offer_payload(product_output_id=str(output), product_name="Bottles", stock_visibility="exact")
    path = "/api/hub/offers/" + a.post("/api/hub/offers", json=body).get_json()["id"]

    now -= timedelta(seconds=1)
    assert b.get(path).get_json()["quantity_available"] == 31
    now += timedelta(seconds=1)
    assert b.get(path).get_json()["quantity_available"] == 14
    now += timedelta(hours=1)
    assert b.get(path).get_json()["quantity_available"] == 31


def test_stock_query_excludes_customer_owned_lots(hub):
    db, org = hub.db, hub.orgs["a"].id
    output = declare_output(db, org, "Bottles")
    customer = ContractCustomer(org_id=org, name="Client")
    db.add(customer)
    producer_stock = lot(
        db, org, "Producer stock", 17, "bottles", inventory_type="final_product", source_output_id=output
    )
    customer_stock = lot(
        db, org, "Customer stock", 30, "bottles", inventory_type="final_product", source_output_id=output
    )
    db.commit()

    # The persistent table enforces raw-only customer stock. Use a transaction-local
    # copy to exercise the adapter's independent ownership filter on a finished lot.
    with Session(db.get_bind()) as stock_db, tenant_scope(org):
        stock_db.execute(
            text(
                "CREATE TEMP TABLE inventory_items ON COMMIT DROP AS "
                "SELECT * FROM public.inventory_items WHERE org_id = :org AND id IN (:producer, :customer)"
            ),
            {"org": org, "producer": producer_stock.id, "customer": customer_stock.id},
        )
        stock_db.execute(
            text("UPDATE pg_temp.inventory_items SET contract_customer_id = :owner WHERE id = :lot"),
            {"owner": customer.id, "lot": customer_stock.id},
        )
        products = core_bridge._products(stock_db, org)
        assert core_bridge._available(stock_db, org, products)[output] == 17


def test_formal_lot_hold_removes_stock_until_released(hub):
    db, org = hub.db, hub.orgs["a"].id
    a, b = hub.login("a_staff"), hub.login("b_staff")
    output = declare_output(db, org, "Bottles")
    stock = lot(db, org, "Held lot", 17, "bottles", inventory_type="final_product", source_output_id=output)
    db.commit()
    body = offer_payload(product_output_id=str(output), product_name="Bottles", stock_visibility="exact")
    path = "/api/hub/offers/" + a.post("/api/hub/offers", json=body).get_json()["id"]
    assert b.get(path).get_json()["quantity_available"] == 17

    with tenant_scope(org):
        (hold,) = place_hold(db, org, stock.id, "Failed ABV retest", None)
        db.commit()
    assert not (db.get(type(stock), stock.id).extra_data or {}).get("on_hold")
    assert b.get(path).get_json()["state"] == "sold_out"
    assert b.post(path + "/order-requests", json={"quantity": 1}).status_code == 409

    with tenant_scope(org):
        release_hold(db, org, hold.id, "Retested and passed", None)
        db.commit()
    shown = b.get(path).get_json()
    assert shown["state"] != "sold_out"
    assert shown["quantity_available"] == 17
