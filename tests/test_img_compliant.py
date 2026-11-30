"""IMG-COMPLIANT: Core product photos in the NZ Alcohol Compliance module.

Spec: .agents/specs/img_compliant.md. Compliance reads photos through Core only; nothing is
copied into Compliance tables, and another organisation's photo never resolves.
"""

import json
import random
import re
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from flask import g
from PIL import Image
from pypdf import PdfReader

from app.core.db.models.inventory_item import InventoryType
from app.core.db.models.organisation import Organisation
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.repositories.inventory_repo import InventoryRepository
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
IMAGE_URL = re.compile(r"^/api/core/processes/([0-9a-f-]{36})/product-image\?v=[0-9a-f-]{36}$")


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
    """A one-step workflow whose final output is ``output``; returns its id."""
    response = client.post("/api/core/processes", json={"name": name})
    assert response.status_code == 201, response.get_json()
    pid = response.get_json()["id"]
    step = client.post(
        f"/api/core/processes/{pid}/steps",
        json={"step_number": 1, "name": "Bottle", "outputs": [{"name": output, "quantity": 1, "unit": "bottles"}]},
    )
    assert step.status_code == 201, step.get_json()
    if photo is not None:
        upload = client.put(
            f"/api/core/processes/{pid}/product-image", data={"file": (BytesIO(photo), "photo.jpg", "image/jpeg")}
        )
        assert upload.status_code == 200, upload.get_json()
    return pid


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


def _sell_september(db, org, name=GIN):
    """One September sale of a gin lot, set up for excise (700 mL, 42%, a rate)."""
    lot = InventoryRepository(db).create_inventory_item(
        org_id=org.id,
        name=name,
        quantity="50",
        unit="bottles",
        inventory_type=InventoryType.FINAL_PRODUCT.value,
        supplier_batch_number="HG-01",
        extra_data={"abv_percent": "42"},
    )
    invoice = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number="INV-0901",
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
            quantity=Decimal("12"),
            unit="bottles",
        )
    )
    db.add(
        AlcoholProductProfile(
            org_id=org.id,
            inventory_name=name,
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            customs_product_code="2208.50.00",
        )
    )
    db.add(
        ExciseRate(
            org_id=org.id, tariff_item="2208.50.00", rate_per_lal=Decimal("64.10"), effective_from=date(2026, 7, 1)
        )
    )
    db.commit()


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


# --- AC1: Customs settings products -------------------------------------------------------------


def test_ac1_products_api_gives_the_workflow_photo_or_null(orgs):
    client = orgs["client_a"]
    gin_pid = _workflow(client, "Harbour Gin", GIN, _photo())
    _workflow(client, "Harbour Vodka", VODKA)

    rows = {row["name"]: row for row in client.get(PRODUCTS_API).get_json()["products"]}

    match = IMAGE_URL.match(rows[GIN]["product_image_url"])
    assert match and match.group(1) == gin_pid
    assert rows[VODKA]["product_image_url"] is None
    photo = client.get(rows[GIN]["product_image_url"])
    assert photo.status_code == 200 and photo.mimetype == "image/webp"


# --- AC2 / AC11: excise lines, returns and transfers; lodged snapshots stay clean ---------------


def test_ac2_ac11_excise_lines_carry_the_photo_but_a_lodged_snapshot_never_stores_it(orgs):
    db, org, client = orgs["db"], orgs["a"], orgs["client_a"]
    _workflow(client, "Harbour Gin", GIN, _photo())
    _sell_september(db, org)

    draft = client.get(SEPTEMBER).get_json()["draft"]
    (line,) = draft["lines"]
    assert line["product"] == GIN and IMAGE_URL.match(line["product_image_url"])
    # Entry lines are per tariff item, not per product: they get no photo.
    assert all("product_image_url" not in entry_line for entry_line in draft["entry"]["lines"])

    lodged = client.post(
        "/api/compliant/nz-alcohol/excise/lodge", json={"period_start": "2026-09-01", "lodged_on": "2026-10-15"}
    )
    assert lodged.status_code == 201, lodged.get_json()
    assert IMAGE_URL.match(lodged.get_json()["draft"]["lines"][0]["product_image_url"])

    db.expire_all()
    record = db.query(ExciseLodgement).filter(ExciseLodgement.org_id == org.id).one()
    assert "product_image_url" not in json.dumps(record.snapshot)

    again = client.get(SEPTEMBER).get_json()["draft"]
    assert again["status"] == "lodged"
    assert IMAGE_URL.match(again["lines"][0]["product_image_url"])
    db.expire_all()
    record = db.query(ExciseLodgement).filter(ExciseLodgement.org_id == org.id).one()
    assert "product_image_url" not in json.dumps(record.snapshot)


def test_ac2_returns_and_transfers_resolve_by_product_name_without_touching_the_input(orgs, flask_app):  # noqa: F811
    from app.features.compliant.routes.api_routes import _with_product_images

    org, client = orgs["a"], orgs["client_a"]
    _workflow(client, "Harbour Gin", GIN, _photo())
    stored = {
        "lines": [],
        "returns": [{"product": GIN.upper(), "quantity": "2", "unit": "bottles"}],
        "cca_transfers": [{"product": VODKA, "quantity": "6", "unit": "bottles"}],
    }
    with flask_app.test_request_context():
        g.org_id, g.current_org_id = str(org.id), org.id
        shown = _with_product_images(stored)

    assert IMAGE_URL.match(shown["returns"][0]["product_image_url"])  # names match case-insensitively
    assert shown["cca_transfers"][0]["product_image_url"] is None
    assert "product_image_url" not in stored["returns"][0]  # the stored rows are copied, not changed


# --- AC3 / AC4: the NP3 pack --------------------------------------------------------------------


def test_ac3_np3_json_lists_each_product_with_its_photo_or_null(orgs):
    client = orgs["client_a"]
    gin_pid = _workflow(client, "Harbour Gin", GIN, _photo())
    _workflow(client, "Harbour Vodka", VODKA)

    response = client.get("/api/compliant/np3-audit")
    assert response.status_code == 200, response.get_json()
    products = {p["name"]: p for p in response.get_json()["products"]}

    assert set(products) == {GIN, VODKA}
    assert products[GIN]["workflow"] == "Harbour Gin"
    assert IMAGE_URL.match(products[GIN]["product_image_url"]).group(1) == gin_pid
    assert products[VODKA]["product_image_url"] is None


def test_ac4_np3_pdf_embeds_a_small_jpeg_with_a_photo_and_a_placeholder_without(orgs):
    client = orgs["client_a"]
    _workflow(client, "Harbour Vodka", VODKA)

    without = client.get("/api/compliant/np3-audit?format=pdf")
    assert without.status_code == 200 and without.mimetype == "application/pdf"
    assert "Finished products" in _pdf_text(without.data)
    assert "No photo" in _pdf_text(without.data)
    assert _pdf_images(without.data) == []

    _workflow(client, "Harbour Gin", GIN, _photo())
    with_photo = client.get("/api/compliant/np3-audit?format=pdf")
    assert with_photo.status_code == 200
    ((width, height, codec),) = _pdf_images(with_photo.data)
    assert max(width, height) <= product_images.PDF_IMAGE_SIDE
    assert "/DCTDecode" in codec  # JPEG (ReportLab adds an ASCII85 wrapper), not Core's stored WebP
    text = _pdf_text(with_photo.data)
    assert GIN in text and VODKA in text and "No photo" in text  # vodka keeps its placeholder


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


# --- AC5: another organisation's photo never appears --------------------------------------------


def test_ac5_another_orgs_photo_with_the_same_product_name_never_appears(orgs):
    db, client_a, client_b = orgs["db"], orgs["client_a"], orgs["client_b"]
    # B makes a product with exactly A's product name, and has a photo for it. A has none.
    b_pid = _workflow(client_b, "Harbour Gin", GIN, _photo("blue"))
    _workflow(client_a, "Harbour Gin", GIN)
    _sell_september(db, orgs["a"])
    b_url = client_b.get(PRODUCTS_API).get_json()["products"][0]["product_image_url"]
    assert IMAGE_URL.match(b_url).group(1) == b_pid

    (product,) = client_a.get(PRODUCTS_API).get_json()["products"]
    assert product["product_image_url"] is None
    (line,) = client_a.get(SEPTEMBER).get_json()["draft"]["lines"]
    assert line["product_image_url"] is None
    (pack_product,) = client_a.get("/api/compliant/np3-audit").get_json()["products"]
    assert pack_product["product_image_url"] is None
    pdf = client_a.get("/api/compliant/np3-audit?format=pdf")
    assert pdf.status_code == 200 and _pdf_images(pdf.data) == []
    assert client_a.get(urlsplit(b_url).path).status_code == 404
    assert client_a.get(b_url).status_code == 404


def test_ac5_resolver_is_keyed_on_the_callers_org(orgs, flask_app):  # noqa: F811
    db, a, b = orgs["db"], orgs["a"], orgs["b"]
    _workflow(orgs["client_b"], "Harbour Gin", GIN, _photo("blue"))
    b_products = product_images.final_products(db, b.id)
    with flask_app.test_request_context():
        # Even handed B's own workflow list, a lookup for A finds no photo.
        assert product_images.image_urls_by_name(db, a.id, b_products) == {}
        assert product_images.pdf_images(db, a.id, [{**b_products[0], "product_image_url": "x"}]) == {}
        assert set(product_images.image_urls_by_name(db, b.id, b_products)) == {GIN.casefold()}


# --- AC7: exports stay small --------------------------------------------------------------------


def test_ac7_three_photos_add_less_than_150_kb_to_the_np3_pdf(orgs, capsys):
    client = orgs["client_a"]
    pids = [
        _workflow(client, f"Harbour {n}", f"Harbour {n} 700 mL", _photo(noise=True, seed=seed))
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
