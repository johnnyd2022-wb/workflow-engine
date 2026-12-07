"""AC: `GET/POST /api/compliant/alcohol-products` -- list ordered by inventory_name (the label),
create validates product_type/output_id/abv_percent, a second profile for one workflow output
returns 409 not a raw 500 (.agents/specs/compliant-platform.md, "Alcohol product profiles";
.agents/specs/nameid-excise.md: a profile is its workflow output, by id).
"""

from __future__ import annotations

import uuid

import pytest

from tests.e2e.conftest import csrf_headers

pytestmark = pytest.mark.e2e


def test_create_and_list_alcohol_products_happy_path(admin_page, create_alcohol_product):
    run_id = uuid.uuid4().hex[:8]
    zeta_name = f"Zeta Gin {run_id}"
    alpha_name = f"Alpha Gin {run_id}"
    create_alcohol_product(admin_page, zeta_name, product_type="spirits", abv_percent="40")
    create_alcohol_product(admin_page, alpha_name, product_type="spirits", abv_percent="37.5")

    response = admin_page.request.get("/api/compliant/alcohol-products")
    assert response.status == 200, response.text()
    products = response.json()["products"]
    names = [p["inventory_name"] for p in products if p["inventory_name"] in (zeta_name, alpha_name)]
    # AC: ordered by inventory_name -- Alpha must sort before Zeta regardless of
    # creation order (Zeta was created first above).
    assert names == [alpha_name, zeta_name]


def test_create_alcohol_product_duplicate_output_returns_409_not_500(
    admin_page, create_alcohol_product, declare_output
):
    name = f"House Gin {uuid.uuid4().hex[:8]}"
    output_id = declare_output(admin_page, name)
    create_alcohol_product(admin_page, name, product_type="spirits", abv_percent="40", output_id=output_id)

    response = admin_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(admin_page),
        data={"output_id": output_id, "product_type": "spirits", "abv_percent": "40"},
    )
    assert response.status == 409, f"expected 409 on a second profile, got {response.status}: {response.text()}"
    assert "already has" in response.json()["error"]


def test_same_named_outputs_each_get_their_own_profile(admin_page, create_alcohol_product, declare_output):
    """NAMEID-EXCISE: two workflows making one name are two products; the second's label says which."""
    name = f"Twin Gin {uuid.uuid4().hex[:8]}"
    for workflow, abv in (("Harbour", "40"), ("Island", "47")):
        output_id = declare_output(admin_page, name, workflow=f"{workflow} {name}")
        create_alcohol_product(admin_page, name, abv_percent=abv, output_id=output_id)
    products = admin_page.request.get("/api/compliant/alcohol-products").json()["products"]
    labels = sorted(p["inventory_name"] for p in products if name in p["inventory_name"])
    assert labels == sorted([name, f"Island {name} – {name}"])
    assert len({p["output_id"] for p in products if name in p["inventory_name"]}) == 2


def test_create_alcohol_product_requires_admin(member_page):
    response = member_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(member_page),
        data={"output_id": str(uuid.uuid4()), "product_type": "spirits", "abv_percent": "40"},
    )
    assert response.status == 403, f"expected a MEMBER to be rejected, got {response.status}"


def test_create_alcohol_product_rejects_unknown_product_type(admin_page):
    response = admin_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(admin_page),
        data={"output_id": str(uuid.uuid4()), "product_type": "moonshine", "abv_percent": "40"},
    )
    assert response.status == 400
    assert "type" in response.json()["error"]


@pytest.mark.parametrize("abv_percent", ["0", "-5", "100.01", "not-a-number", "nan", "-nan", "Infinity"])
def test_create_alcohol_product_rejects_invalid_abv(admin_page, abv_percent):
    """AC (security-audit F1): a non-finite Decimal (NaN/Infinity) must 400 cleanly, not
    crash with an unhandled decimal.InvalidOperation on the `<`/`<=` comparison."""
    response = admin_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(admin_page),
        data={"output_id": str(uuid.uuid4()), "product_type": "spirits", "abv_percent": abv_percent},
    )
    assert response.status == 400, f"abv_percent={abv_percent!r} should be rejected, got {response.status}"


def test_create_alcohol_product_rejects_a_name_without_an_output(admin_page):
    """A typed name never makes a profile: the workflow output's id is required (NAMEID-EXCISE)."""
    response = admin_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(admin_page),
        data={"inventory_name": "House Gin", "product_type": "spirits", "abv_percent": "40"},
    )
    assert response.status == 400
    assert "output_id" in response.json()["error"]
    unknown = admin_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(admin_page),
        data={"output_id": str(uuid.uuid4()), "product_type": "spirits", "abv_percent": "40"},
    )
    assert unknown.status == 400


def test_create_alcohol_product_rejects_overlong_customs_product_code(admin_page):
    """AC (security-audit F2): customs_product_code is String(100); an overlong value must
    400 before insert, not raise an uncaught sqlalchemy.exc.DataError (not an IntegrityError
    subclass, so it fell through the existing except block)."""
    response = admin_page.request.post(
        "/api/compliant/alcohol-products",
        headers=csrf_headers(admin_page),
        data={
            "output_id": str(uuid.uuid4()),
            "product_type": "spirits",
            "abv_percent": "40",
            "customs_product_code": "X" * 101,
        },
    )
    assert response.status == 400
    assert "customs_product_code" in response.json()["error"]
