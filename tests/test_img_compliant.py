"""IMG-COMPLIANT: Core product photos in the NZ Alcohol Compliance module.

Spec: .agents/specs/img_compliant.md. Identity is always a key, never a name: a workflow's photo is
found by its id, a stock lot's through its recorded batch, and a Customs product through the
workflow id it is linked to. Colliding names are disambiguated for display, never resolved by
picking one. Compliance reads photos through Core only, and another organisation's never resolves.
"""

import json
import random
import re
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from flask import g
from PIL import Image
from pypdf import PdfReader

from app.core.db.migrations.versions.alcohol_product_workflow_001 import backfill_profiles
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.features.compliant import product_images
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401 -- fixture re-export

GIN = "Harbour Gin 700 mL"
VODKA = "Harbour Vodka 700 mL"
PRODUCTS_API = "/api/compliant/nz-alcohol/excise/products"
SEPTEMBER = "/api/compliant/nz-alcohol/excise?period=2026-09-01"
WORKFLOW_URL = re.compile(r"^/api/core/processes/([0-9a-f-]{36})/product-image\?v=[0-9a-f-]{36}$")
LOT_URL = re.compile(r"^/api/core/inventory/([0-9a-f-]{36})/product-image\?v=[0-9a-f-]{36}$")
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def _photo(color="red", *, noise=False, seed=7, size=(1600, 1200)):
    """A JPEG upload. ``noise`` makes it incompressible, the worst case for PDF size."""
    if noise:
        rng = random.Random(seed)
        image = Image.frombytes("RGB", size, bytes(rng.getrandbits(8) for _ in range(size[0] * size[1] * 3)))
    else:
        image = Image.new("RGB", size, color)
    out = BytesIO()
    image.save(out, "JPEG", quality=92)
    return out.getvalue()


def _workflow(client, name, output, photo=None):
    """A one-step workflow whose final output is ``output``; returns (process id, step id)."""
    response = client.post("/api/core/processes", json={"name": name})
    assert response.status_code == 201, response.get_json()
    pid = response.get_json()["id"]
    step = client.post(
        f"/api/core/processes/{pid}/steps",
        # The designer gives every output an id (process-modal-spa-payloads.js): the product's identity.
        json={
            "step_number": 1,
            "name": "Bottle",
            "outputs": [{"id": str(uuid4()), "name": output, "quantity": 1, "unit": "bottles"}],
        },
    )
    assert step.status_code == 201, step.get_json()
    if photo is not None:
        upload = client.put(
            f"/api/core/processes/{pid}/product-image", data={"file": (BytesIO(photo), "photo.jpg", "image/jpeg")}
        )
        assert upload.status_code == 200, upload.get_json()
    return pid, step.get_json()["id"]


def _batch(client, db, pid, output, quantity=50):
    """Run the workflow once; its final step makes a lot. Returns the lot (linked by its batch)."""
    made = client.post("/api/core/executions", json={"process_id": pid})
    assert made.status_code == 201, made.get_json()
    eid = made.get_json()["id"]
    step_id = client.get(f"/api/core/executions/{eid}").get_json()["execution_steps"][0]["id"]
    done = client.post(
        f"/api/core/executions/{eid}/steps/{step_id}/complete",
        json={"actual_inputs": [], "actual_outputs": [{"name": output, "quantity": quantity, "unit": "bottles"}]},
    )
    assert done.status_code == 200, done.get_json()
    db.expire_all()
    return db.query(InventoryItem).filter(InventoryItem.source_execution_id == UUID(eid)).one()


def _output_id(db, org, pid):
    """The one final output of workflow ``pid``: a Customs product's identity (NAMEID-EXCISE)."""
    from app.core.db.models.step import Step

    (outputs,) = db.query(Step.outputs).filter(Step.org_id == org.id, Step.process_id == UUID(str(pid))).one()
    (output,) = outputs
    return UUID(output["id"])


def _excise_setup(db, org, pid, name=GIN, *, rate=True):
    """The Customs profile of workflow ``pid``'s product, linked by its output id, and the rate."""
    db.add(
        AlcoholProductProfile(
            org_id=org.id,
            inventory_name=name,
            output_id=_output_id(db, org, pid),
            process_id=UUID(str(pid)),
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            abv_percent=Decimal("42"),
            customs_product_code="2208.50.00",
        )
    )
    if rate:
        db.add(
            ExciseRate(
                org_id=org.id, tariff_item="2208.50.00", rate_per_lal=Decimal("64.10"), effective_from=date(2026, 7, 1)
            )
        )
    db.commit()


def _sell(db, org, lot, quantity="12", number="INV-0901"):
    invoice = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number=number,
        date=date(2026, 9, 10),
    )
    db.add(invoice)
    db.flush()
    db.add(
        SalesFifoAllocation(
            org_id=org.id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="l1",
            inventory_item_id=lot.id,
            product_name=lot.name,
            quantity=Decimal(quantity),
            unit="bottles",
        )
    )
    db.commit()


def _org_world(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    response = client.put(
        "/api/compliant/profile", json={"enabled": True, "settings": {"alcohol_product_types": ["spirits"]}}
    )
    assert response.status_code == 200, response.get_json()
    return org, client


def _teardown(db, org_id):
    db.rollback()
    for model in (ExciseLodgement, ExciseRate, AlcoholProductProfile, SalesFifoAllocation, XeroInvoice, StockTransfer):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()
    clear_org_synthetic_data(db, org_id)
    db.query(StockLocation).filter(StockLocation.org_id == org_id).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def orgs(db, flask_app):  # noqa: F811
    """Org A (the viewer) and org B (another business making a product with the same name)."""
    a, client_a = _org_world(db, flask_app)
    b, client_b = _org_world(db, flask_app)
    yield {"a": a, "client_a": client_a, "b": b, "client_b": client_b, "db": db}
    _teardown(db, a.id)
    _teardown(db, b.id)


def _pdf_images(pdf_bytes):
    """(width, height, filter) of every image XObject in the PDF."""
    found = []
    for page in PdfReader(BytesIO(pdf_bytes)).pages:
        xobjects = (page.get("/Resources") or {}).get("/XObject") or {}
        for ref in xobjects.values():
            obj = ref.get_object()
            if obj.get("/Subtype") == "/Image":
                found.append((int(obj["/Width"]), int(obj["/Height"]), str(obj.get("/Filter"))))
    return found


def _pdf_text(pdf_bytes):
    return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf_bytes)).pages)


def _rows(client):
    return client.get(PRODUCTS_API).get_json()["products"]


def _same_photo(client, url, pid):
    """The bytes behind ``url`` are workflow ``pid``'s photo."""
    return client.get(url).data == client.get(f"/api/core/processes/{pid}/product-image").data


# --- AC1: Customs products link to their workflow by id ------------------------------------------


def test_ac1_products_api_gives_the_linked_workflows_photo_or_null(orgs):
    client = orgs["client_a"]
    gin_pid, _ = _workflow(client, "Harbour Gin", GIN, _photo())
    _workflow(client, "Harbour Vodka", VODKA)

    rows = {row["name"]: row for row in _rows(client)}

    assert rows[GIN]["process_id"] == gin_pid
    assert WORKFLOW_URL.match(rows[GIN]["product_image_url"]).group(1) == gin_pid
    assert rows[VODKA]["product_image_url"] is None
    photo = client.get(rows[GIN]["product_image_url"])
    assert photo.status_code == 200 and photo.mimetype == "image/webp"


def test_ac12_identically_named_outputs_are_two_products_each_with_its_own_workflows_photo(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    harbour, _ = _workflow(client, "Harbour Gin", GIN, _photo("red"))
    island, _ = _workflow(client, "Island Gin", GIN, _photo("blue"))

    # Two workflows make "Harbour Gin 700 mL": two products (NAMEID-EXCISE), labelled, never merged.
    rows = {row["name"]: row for row in _rows(client)}
    assert set(rows) == {f"Harbour Gin – {GIN}", f"Island Gin – {GIN}"}
    assert rows[f"Island Gin – {GIN}"]["process_id"] == island and rows[f"Harbour Gin – {GIN}"]["process_id"] == harbour
    assert all(not row["configured"] and row["workflows"] == [] for row in rows.values())

    island_output = rows[f"Island Gin – {GIN}"]["output_id"]
    assert island_output == str(_output_id(db, org, island))
    saved = client.put(PRODUCTS_API, json={"output_id": island_output, "pack_volume_ml": "700"})
    assert saved.status_code == 200, saved.get_json()
    row = next(r for r in saved.get_json()["products"] if r["output_id"] == island_output)
    assert row["configured"] and row["pack_volume_ml"] == "700" and row["process_id"] == island
    assert WORKFLOW_URL.match(row["product_image_url"]).group(1) == island
    assert _same_photo(client, row["product_image_url"], island)
    other = next(r for r in saved.get_json()["products"] if r["output_id"] != island_output)
    assert not other["configured"]


def test_ac12_a_product_cannot_be_linked_to_another_orgs_workflow(orgs):
    b_pid, _ = _workflow(orgs["client_b"], "Harbour Gin", GIN, _photo("blue"))
    _workflow(orgs["client_a"], "Harbour Gin", GIN)

    refused = orgs["client_a"].put(PRODUCTS_API, json={"name": GIN, "process_id": b_pid})
    assert refused.status_code == 400
    b_output = str(_output_id(orgs["db"], orgs["b"], b_pid))
    refused = orgs["client_a"].put(PRODUCTS_API, json={"name": GIN, "output_id": b_output})

    assert refused.status_code == 400
    (row,) = _rows(orgs["client_a"])
    assert row["product_image_url"] is None


def test_ac13_renaming_the_workflow_or_its_output_keeps_the_same_photo(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    pid, step_id = _workflow(client, "Harbour Gin", GIN, _photo())
    _excise_setup(db, org, pid)
    lot = _batch(client, db, pid, GIN)
    _sell(db, org, lot)
    linked = client.put(
        PRODUCTS_API, json={"name": GIN, "process_id": pid, "pack_volume_ml": "700", "abv_fallback": "42"}
    )
    assert linked.status_code == 200, linked.get_json()

    assert client.put(f"/api/core/processes/{pid}", json={"name": "Harbour Gin (2027 recipe)"}).status_code == 200
    renamed = client.put(
        f"/api/core/processes/{pid}/steps/{step_id}",
        # A rename in the designer keeps the output's id.
        json={
            "outputs": [
                {
                    "id": str(_output_id(db, org, pid)),
                    "name": "Harbour Gin Reserve 700 mL",
                    "quantity": 1,
                    "unit": "bottles",
                }
            ]
        },
    )
    assert renamed.status_code == 200, renamed.get_json()

    (row,) = _rows(client)
    assert row["process_id"] == pid
    assert row["configured"] and row["pack_volume_ml"] == "700"
    assert row["name"] == "Harbour Gin Reserve 700 mL"
    assert _same_photo(client, row["product_image_url"], pid)
    (product,) = client.get("/api/compliant/np3-audit").get_json()["products"]
    assert product["name"] == "Harbour Gin Reserve 700 mL" and _same_photo(client, product["product_image_url"], pid)
    (line,) = client.get(SEPTEMBER).get_json()["draft"]["lines"]
    assert _same_photo(client, line["product_image_url"], pid)

    replacement, _ = _workflow(client, "New recipe", GIN, _photo("blue"))
    rows = {row["name"]: row for row in _rows(client)}
    assert not rows[GIN]["configured"]
    assert _same_photo(client, rows[GIN]["product_image_url"], replacement)
    assert rows[row["name"]]["profile_id"] == row["profile_id"]
    saved = client.put(
        PRODUCTS_API,
        json={
            "name": row["name"],
            "profile_id": row["profile_id"],
            "process_id": pid,
            "pack_volume_ml": "710",
            "seen": {"pack_volume_ml": row["pack_volume_ml"]},
        },
    )
    assert saved.status_code == 200
    assert next(p for p in _rows(client) if p["profile_id"] == row["profile_id"])["pack_volume_ml"] == "710"


def test_workflow_choice_accepts_only_a_producer_and_is_audited(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    gin, _ = _workflow(client, "Gin workflow", GIN, _photo())
    vodka, _ = _workflow(client, "Vodka workflow", VODKA, _photo("blue"))
    # Not one of this org's workflow outputs: refused. A name alone never creates a profile.
    assert client.put(PRODUCTS_API, json={"name": GIN, "output_id": str(uuid4())}).status_code == 400
    assert client.put(PRODUCTS_API, json={"name": GIN, "pack_volume_ml": "700"}).status_code == 400
    saved = client.put(PRODUCTS_API, json={"name": GIN, "process_id": gin})
    assert saved.status_code == 200
    profile_id = UUID(saved.get_json()["saved_profile_id"])
    assert (
        client.put(PRODUCTS_API, json={"name": GIN, "profile_id": str(profile_id), "process_id": vodka}).status_code
        == 400
    )
    event = db.query(AuditLog).filter_by(org_id=org.id, entity_id=profile_id).one()
    assert event.meta_data["process_id"] == gin


def test_backfill_casefolds_like_the_choices_api(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    _workflow(client, "Traditional", "Straße", _photo())
    _workflow(client, "Modern", "STRASSE", _photo("blue"))
    profile = AlcoholProductProfile(org_id=org.id, inventory_name="Straße", product_type="spirits")
    db.add(profile)
    db.commit()
    backfill_profiles(db.connection(), org.id)
    db.commit()
    db.refresh(profile)
    assert profile.process_id is None
    (row,) = [r for r in _rows(client) if r["profile_id"] == str(profile.id)]
    # Unlinked (NAMEID-EXCISE): it asks for its "Workflow – Output" and shows no photo.
    assert row["needs_output"] and row["product_image_url"] is None and len(row["workflows"]) == 2


def test_ac14_backfill_links_only_unambiguous_legacy_profiles(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    vodka_pid, _ = _workflow(client, "Harbour Vodka", VODKA, _photo())
    _workflow(client, "Harbour Gin", GIN, _photo("red"))
    _workflow(client, "Island Gin", GIN, _photo("blue"))
    for name in (GIN, VODKA, "Harbour Rum 700 mL"):
        db.add(AlcoholProductProfile(org_id=org.id, inventory_name=name.upper(), product_type="spirits"))
    db.commit()

    backfill_profiles(db.connection(), org.id)
    db.commit()

    linked = {
        p.inventory_name: p.process_id
        for p in db.query(AlcoholProductProfile).filter(AlcoholProductProfile.org_id == org.id)
    }
    assert linked == {GIN.upper(): None, VODKA.upper(): UUID(vodka_pid), "HARBOUR RUM 700 ML": None}
    rows = {row["name"]: row for row in _rows(client)}
    assert rows[GIN.upper()]["product_image_url"] is None  # ambiguous: the placeholder, not a guess
    assert rows[GIN.upper()]["needs_output"] and len(rows[GIN.upper()]["workflows"]) == 2
    # The linked one is its output's row (labelled by the output), with its workflow's photo.
    assert rows[VODKA]["inventory_name"] == VODKA.upper()
    assert _same_photo(client, rows[VODKA]["product_image_url"], vodka_pid)


# --- AC2 / AC11: excise follows each lot's batch; lodged snapshots hold no URL -------------------


def test_ac2_ac11_excise_photos_follow_each_lot_and_a_lodged_snapshot_never_stores_one(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    harbour, _ = _workflow(client, "Harbour Gin", GIN, _photo("red"))
    island, _ = _workflow(client, "Island Gin", GIN, _photo("blue"))
    _excise_setup(db, org, harbour)
    _excise_setup(db, org, island, name=f"Island Gin – {GIN}", rate=False)
    harbour_lot, island_lot = _batch(client, db, harbour, GIN), _batch(client, db, island, GIN)
    _sell(db, org, harbour_lot, number="INV-H")
    _sell(db, org, island_lot, number="INV-I")

    # Two products with one name are two lines (NAMEID-EXCISE), each with its own workflow's photo.
    lines = client.get(SEPTEMBER).get_json()["draft"]["lines"]
    assert {line["product"] for line in lines} == {f"Harbour Gin – {GIN}", f"Island Gin – {GIN}"}
    by_product = {line["product"]: line for line in lines}
    assert _same_photo(client, by_product[f"Harbour Gin – {GIN}"]["product_image_url"], harbour)
    assert _same_photo(client, by_product[f"Island Gin – {GIN}"]["product_image_url"], island)
    by_lot = {r["item_id"]: r["product_image_url"] for line in lines for r in line["removals"]}
    assert LOT_URL.match(by_lot[str(harbour_lot.id)]) and _same_photo(client, by_lot[str(harbour_lot.id)], harbour)
    assert LOT_URL.match(by_lot[str(island_lot.id)]) and _same_photo(client, by_lot[str(island_lot.id)], island)

    lodged = client.post(
        "/api/compliant/nz-alcohol/excise/lodge",
        json={"period_start": "2026-09-01", "period_end": "2026-09-30", "lodged_on": "2026-10-15"},
    )
    assert lodged.status_code == 201, lodged.get_json()
    db.expire_all()
    record = db.query(ExciseLodgement).filter(ExciseLodgement.org_id == org.id).one()
    assert "product_image_url" not in json.dumps(record.snapshot)
    assert {r["item_id"] for line in record.snapshot["lines"] for r in line["removals"]} == {
        str(harbour_lot.id),
        str(island_lot.id),
    }

    again = client.get(SEPTEMBER).get_json()["draft"]
    assert again["status"] == "lodged"
    assert {r["item_id"]: r["product_image_url"] for line in again["lines"] for r in line["removals"]} == by_lot
    db.expire_all()
    record = db.query(ExciseLodgement).filter(ExciseLodgement.org_id == org.id).one()
    assert "product_image_url" not in json.dumps(record.snapshot)


def test_ac2_one_workflows_lots_share_the_lines_photo(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    pid, _ = _workflow(client, "Harbour Gin", GIN, _photo())
    _excise_setup(db, org, pid)
    for number in ("INV-1", "INV-2"):
        _sell(db, org, _batch(client, db, pid, GIN), number=number)

    (line,) = client.get(SEPTEMBER).get_json()["draft"]["lines"]

    assert len(line["removals"]) == 2
    assert _same_photo(client, line["product_image_url"], pid)


def test_ac2_returns_transfers_and_old_rows_resolve_by_lot_without_touching_the_input(orgs, flask_app):  # noqa: F811
    from app.features.compliant.routes.api_routes import _with_product_images

    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    pid, _ = _workflow(client, "Harbour Gin", GIN, _photo())
    lot = _batch(client, db, pid, GIN)
    stored = {
        # A period lodged before lot ids were kept has none: it gets the placeholder.
        "lines": [{"product": GIN, "removals": [{"kind": "sale", "quantity": "1"}]}],
        "returns": [{"product": GIN, "item_id": str(lot.id), "quantity": "2", "unit": "bottles"}],
        "cca_transfers": [{"product": GIN, "item_id": None, "quantity": "6", "unit": "bottles"}],
    }
    with flask_app.test_request_context():
        g.org_id, g.current_org_id = str(org.id), org.id
        shown = _with_product_images(stored)

    assert _same_photo(client, shown["returns"][0]["product_image_url"], pid)
    assert shown["cca_transfers"][0]["product_image_url"] is None
    assert shown["lines"][0]["product_image_url"] is None
    assert shown["lines"][0]["removals"][0]["product_image_url"] is None
    assert "product_image_url" not in stored["returns"][0]  # the stored rows are copied, not changed
    assert "product_image_url" not in stored["lines"][0]["removals"][0]


# --- AC3 / AC4: the NP3 pack --------------------------------------------------------------------


def test_ac3_np3_json_lists_each_workflow_output_with_its_own_photo(orgs):
    client = orgs["client_a"]
    harbour, _ = _workflow(client, "Harbour Gin", GIN, _photo("red"))
    island, _ = _workflow(client, "Island Gin", GIN, _photo("blue"))
    _workflow(client, "Harbour Vodka", VODKA)

    response = client.get("/api/compliant/np3-audit")
    assert response.status_code == 200, response.get_json()
    products = {p["label"]: p for p in response.get_json()["products"]}

    assert set(products) == {f"Harbour Gin – {GIN}", f"Island Gin – {GIN}", VODKA}
    assert _same_photo(client, products[f"Harbour Gin – {GIN}"]["product_image_url"], harbour)
    assert _same_photo(client, products[f"Island Gin – {GIN}"]["product_image_url"], island)
    assert products[VODKA]["product_image_url"] is None


def test_ac4_np3_pdf_embeds_each_workflows_photo_and_a_placeholder_without_showing_ids(orgs):
    client = orgs["client_a"]
    _workflow(client, "Harbour Vodka", VODKA)

    without = client.get("/api/compliant/np3-audit?format=pdf")
    assert without.status_code == 200 and without.mimetype == "application/pdf"
    assert "Finished products" in _pdf_text(without.data) and "No photo" in _pdf_text(without.data)
    assert _pdf_images(without.data) == []

    _workflow(client, "Harbour Gin", GIN, _photo("red"))
    _workflow(client, "Island Gin", GIN, _photo("blue"))
    with_photos = client.get("/api/compliant/np3-audit?format=pdf")
    assert with_photos.status_code == 200
    images = _pdf_images(with_photos.data)
    assert len(images) == 2  # one per workflow, though both outputs share a name
    for width, height, codec in images:
        assert max(width, height) <= product_images.PDF_IMAGE_SIDE
        assert "/DCTDecode" in codec  # JPEG (ReportLab adds an ASCII85 wrapper), not Core's stored WebP
    pdf_text = _pdf_text(with_photos.data)
    assert f"Harbour Gin – {GIN}" in pdf_text and f"Island Gin – {GIN}" in pdf_text and VODKA in pdf_text
    assert "No photo" in pdf_text  # vodka keeps its placeholder
    assert not UUID_TEXT.search(pdf_text)


def test_ac4_a_photo_pillow_cannot_read_becomes_the_placeholder():
    assert product_images.pdf_image(b"not an image") is None
    assert product_images.pdf_image(None) is None


def test_ac4_pdf_photo_is_flattened_and_resized():
    out = BytesIO()
    Image.new("RGBA", (720, 360), (255, 0, 0, 0)).save(out, "WEBP")
    jpeg = product_images.pdf_image(out.getvalue())
    with Image.open(BytesIO(jpeg)) as image:
        assert image.format == "JPEG" and image.size == (240, 120)
        assert image.getpixel((10, 10)) == (255, 255, 255)  # transparency flattened on white


# --- AC15: colliding labels are disambiguated, never resolved -------------------------------------


def test_ac15_colliding_labels_gain_context_only_as_needed():
    def entry(workflow, name, step="Bottle"):
        return {"workflow": workflow, "name": name, "step": step}

    entries = [
        entry("Harbour Gin", GIN),
        entry("Island Gin", GIN.upper()),  # names collide case-insensitively
        entry("Harbour Gin", VODKA, "Proof"),
        entry("Harbour Gin", VODKA, "Bottle"),  # same workflow name: the final step tells them apart
        entry("Twin", "Rum"),
        entry("Twin", "Rum"),  # nothing else differs: numbered
        entry("Solo", "Brandy"),
    ]

    assert product_images.disambiguate(entries) == [
        f"Harbour Gin – {GIN}",
        f"Island Gin – {GIN.upper()}",
        f"Harbour Gin – {VODKA} (Proof)",
        f"Harbour Gin – {VODKA} (Bottle)",
        "Twin – Rum (Bottle) · 1",
        "Twin – Rum (Bottle) · 2",
        "Brandy",
    ]


# --- AC5: another organisation's photo never appears --------------------------------------------


def test_ac5_another_orgs_photo_with_the_same_product_name_never_appears(orgs):
    db, a, client_a, client_b = orgs["db"], orgs["a"], orgs["client_a"], orgs["client_b"]
    # B makes a product with exactly A's product name and has a photo. A has none.
    b_pid, _ = _workflow(client_b, "Harbour Gin", GIN, _photo("blue"))
    b_lot = _batch(client_b, db, b_pid, GIN)
    a_pid, _ = _workflow(client_a, "Harbour Gin", GIN)
    _excise_setup(db, a, a_pid)
    _sell(db, a, _batch(client_a, db, a_pid, GIN))
    (b_row,) = _rows(client_b)
    b_url = b_row["product_image_url"]
    assert WORKFLOW_URL.match(b_url).group(1) == b_pid

    (product,) = _rows(client_a)
    assert product["product_image_url"] is None
    (line,) = client_a.get(SEPTEMBER).get_json()["draft"]["lines"]
    assert line["product_image_url"] is None and line["removals"][0]["product_image_url"] is None
    (pack_product,) = client_a.get("/api/compliant/np3-audit").get_json()["products"]
    assert pack_product["product_image_url"] is None
    pdf = client_a.get("/api/compliant/np3-audit?format=pdf")
    assert pdf.status_code == 200 and _pdf_images(pdf.data) == []
    assert client_a.get(urlsplit(b_url).path).status_code == 404
    assert client_a.get(b_url).status_code == 404
    assert client_a.get(f"/api/core/inventory/{b_lot.id}/product-image").status_code == 404


def test_ac5_resolvers_are_keyed_on_the_callers_org(orgs, flask_app):  # noqa: F811
    db, a, b = orgs["db"], orgs["a"], orgs["b"]
    b_pid, _ = _workflow(orgs["client_b"], "Harbour Gin", GIN, _photo("blue"))
    b_lot = _batch(orgs["client_b"], db, b_pid, GIN)
    with flask_app.test_request_context():
        # Even handed B's own ids, a lookup for A finds no photo.
        assert product_images.workflow_image_urls(db, a.id, [UUID(b_pid)]) == {}
        assert product_images.lot_images(db, a.id, [b_lot.id]) == {}
        assert product_images.pdf_images(db, a.id, [{"process_id": b_pid, "product_image_url": "x"}]) == {}
        assert set(product_images.workflow_image_urls(db, b.id, [UUID(b_pid)])) == {UUID(b_pid)}
        assert set(product_images.lot_images(db, b.id, [b_lot.id])) == {str(b_lot.id)}


# --- AC7: exports stay small --------------------------------------------------------------------


def test_ac7_three_photos_add_less_than_150_kb_to_the_np3_pdf(orgs, capsys):
    client = orgs["client_a"]
    pids = [
        _workflow(client, f"Harbour {n}", f"Harbour {n} 700 mL", _photo(noise=True, seed=seed))[0]
        for seed, n in enumerate(("Gin", "Vodka", "Rum"))
    ]
    after = client.get("/api/compliant/np3-audit?format=pdf").data
    assert len(_pdf_images(after)) == 3
    for pid in pids:
        assert client.delete(f"/api/core/processes/{pid}/product-image").status_code == 204
    before = client.get("/api/compliant/np3-audit?format=pdf").data
    assert _pdf_images(before) == []

    with capsys.disabled():
        print(f"\nIMG-COMPLIANT AC7: NP3 PDF without photos {len(before)} B, with 3 noise photos {len(after)} B")
    assert len(after) - len(before) < 150 * 1024


# --- AC8: the boundary ---------------------------------------------------------------------------


def test_ac8_core_product_image_code_never_imports_compliance():
    """Compliance calls Core for photos; the Core side of that never reaches back.

    Scoped to the Core modules this feature reads: ``app/core`` as a whole already has two older
    imports (Alembic's model registry and a lazy licensed-area lookup), reported in the MR.
    """
    core = Path(__file__).resolve().parents[1] / "app" / "core"
    modules = [
        "backend/go_live.py",
        "backend/product_image_routes.py",
        "db/repositories/product_image_repo.py",
        "db/models/product_image.py",
        "services/product_images.py",
    ]
    offenders = [
        name
        for name in modules
        if re.search(r"^\s*(from|import)\s+app\.features\.compliant\b", (core / name).read_text(), re.MULTILINE)
    ]
    assert offenders == []


def test_disambiguation_preserves_existing_numbered_label():
    entries = [
        {"name": "Gin", "workflow": "Bottling"},
        {"name": "Gin", "workflow": "Bottling"},
        {"name": "Bottling – Gin · 1", "workflow": "Workshop"},
    ]
    assert product_images.disambiguate(entries) == [
        "Bottling – Gin · 2",
        "Bottling – Gin · 3",
        "Bottling – Gin · 1",
    ]
