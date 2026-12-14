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
