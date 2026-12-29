"""Invoice items (spec .agents/specs/sales_without_xero.md, founder decision 5, SALES-NX-ITEMS).

Set up under Sales settings: code unique per org, description, unit price, GST yes/no, optional
product. Picked on a biz-e invoice line, an item pre-fills it and the line keeps the link. An item
on an invoice is archived, never deleted. Every request goes through the real routes and access
policy; stock moves through the real FIFO path; no Xero client is ever built.
"""

from __future__ import annotations

import importlib
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_invoice_item import SalesInvoiceItem
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today
from tests import test_sales_bize_invoices as bize
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.product_outputs import link_product
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export

# The biz-e invoice suite's fixtures and helpers: an org with no Xero, a customer, two batches of gin
# and its product, invoice details set up, a signed-in admin.
db = bize.db
xero_calls = bize.xero_calls
shop = bize.shop
PRODUCT = bize.PRODUCT
_allocations = bize._allocations
_drop_org = bize._drop_org
_stock = bize._stock

D = Decimal
ITEMS = "/api/crm/invoice-items"


def _clear_items(db, org_id):
    """Invoices (and their lines) and items go before the shared teardown deletes the products."""
    db.rollback()
    db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id).delete(synchronize_session=False)
    db.query(SalesInvoiceItem).filter(SalesInvoiceItem.org_id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def store(db, shop):
    yield shop
    _clear_items(db, shop.org_id)


def _item(store, client=None, **fields):
    body = {"code": "WG700", "description": "Wildflower Gin 700ml bottle", "unit_price": "45.00", **fields}
    resp = (client or store.client).post(ITEMS, json=body)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["item"]


def _invoice(store, lines, client=None):
    body = {"invoice_date": sales_today().isoformat(), "line_items": lines}
    return (client or store.client).post(
        f"/api/crm/customers/{store.contact.id}/invoices", json=body, headers={"Idempotency-Key": str(uuid4())}
    )


# --- the item itself ----------------------------------------------------------------------------


def test_an_item_is_created_listed_by_code_and_edited(db, store):
    created = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    assert created == {
        "id": created["id"],
        "code": "WG700",
        "description": "Wildflower Gin 700ml bottle",
        "unit_price": "45.00",
        "gst": True,
        "product_mapping_id": str(store.mapping.id),
        "product_name": PRODUCT,
        "archived": False,
        "archived_at": None,
        "invoice_count": 0,
        "updated_at": created["updated_at"],
    }
    _item(store, code="freight", description="Courier, North Island", unit_price="12.5", gst=False)
    _item(store, code="A1", description="Tasting fee", unit_price="0.0125")
    listed = store.client.get(ITEMS).get_json()["items"]
    assert [i["code"] for i in listed] == ["A1", "freight", "WG700"], "by code, case ignored"
    assert [i["unit_price"] for i in listed] == ["0.0125", "12.50", "45.00"]
    assert listed[1]["product_name"] is None and listed[1]["gst"] is False

    resp = store.client.patch(
        f"{ITEMS}/{created['id']}", json={"code": "WG700-B", "unit_price": "47.5", "gst": False, "product": None}
    )
    assert resp.status_code == 200, resp.get_json()
    item = resp.get_json()["item"]
    assert (item["code"], item["unit_price"], item["gst"], item["product_mapping_id"]) == (
        "WG700-B",
        "47.50",
        False,
        None,
    )
    events = [
        e.event_type
        for e in db.query(EntityEvent)
        .filter(EntityEvent.org_id == store.org_id, EntityEvent.entity_type == "crm_invoice_item")
        .order_by(EntityEvent.created_at)
    ]
    assert events == ["crm_invoice_item.created"] * 3 + ["crm_invoice_item.updated"]


def test_an_edit_from_an_old_page_is_refused_and_changes_nothing(db, store):
    """EDIT-FORMS-INVOICE-ITEMS: any change to the item since the page opened it stops the save, as on an invoice."""
    item = _item(store)
    url, old = f"{ITEMS}/{item['id']}", {"updated_at": item["updated_at"]}
    ari = store.client.patch(url, json={"unit_price": "50", "seen": old})
    assert ari.status_code == 200, ari.get_json()
    for body in ({"unit_price": "48"}, {"description": "Gin 700ml"}):
        refused = store.client.patch(url, json={**body, "seen": old})
        assert refused.status_code == 409
        assert refused.get_json() == {
            "error": "Someone changed this item while you had it open. Nothing was saved.",
            "code": "changed_elsewhere",
        }
    assert store.client.get(ITEMS).get_json()["items"] == [ari.get_json()["item"]]

    now = {"updated_at": ari.get_json()["item"]["updated_at"]}
    assert store.client.patch(url, json={"gst": False, "seen": {"unit_price": "50"}}).status_code == 400
    again = store.client.patch(url, json={"description": "Gin 700ml", "seen": now})
    assert again.status_code == 200 and again.get_json()["item"]["unit_price"] == "50.00", "the price is left alone"
    # Archiving it counts as a change too.
    assert store.client.patch(url, json={"archived": True}).status_code == 200
    late = store.client.patch(url, json={"gst": False, "seen": {"updated_at": again.get_json()["item"]["updated_at"]}})
    assert late.status_code == 409


def test_item_codes_are_unique_in_the_org_case_ignored_and_fields_validate(db, store):
    first = _item(store)
    for body, status, words in (
        ({"code": "wg700", "description": "x", "unit_price": 1}, 409, "already uses the code"),
        ({"code": " ", "description": "x", "unit_price": 1}, 400, "code is required"),
        ({"code": "A\tB", "description": "x", "unit_price": 1}, 400, "tabs or line breaks"),
        ({"code": "X" * 31, "description": "x", "unit_price": 1}, 400, "at most 30"),
        ({"code": "B", "description": "", "unit_price": 1}, 400, "description is required"),
        ({"code": "B", "description": "x", "unit_price": -1}, 400, "can't be negative"),
        ({"code": "B", "description": "x", "unit_price": "1.00001"}, 400, "decimal places"),
        ({"code": "B", "description": "x", "unit_price": "abc"}, 400, "must be a number"),
        ({"code": "B", "description": "x", "unit_price": 1, "gst": "yes"}, 400, "true or false"),
        ({"code": "B", "description": "x", "unit_price": 1, "product": "gin"}, 400, "object or null"),
        (
            {"code": "B", "description": "x", "unit_price": 1, "product": {"product_mapping_id": str(uuid4())}},
            400,
            "Product not found",
        ),
    ):
        resp = store.client.post(ITEMS, json=body)
        assert resp.status_code == status and words in resp.get_json()["error"], (body, resp.get_json())
    second = _item(store, code="WG1000", description="1 litre")
    resp = store.client.patch(f"{ITEMS}/{second['id']}", json={"code": "Wg700"})
    assert resp.status_code == 409
    assert store.client.patch(f"{ITEMS}/{first['id']}", json={"code": "wg700"}).status_code == 200, "own code, new case"
    assert db.query(SalesInvoiceItem).filter(SalesInvoiceItem.org_id == store.org_id).count() == 2

    # The database holds the rule itself, not only the service.
    db.add(SalesInvoiceItem(org_id=store.org_id, code="WG1000".lower(), description="x", unit_price=1))
    with pytest.raises(IntegrityError, match="uq_sales_invoice_items_org_code"):
        db.commit()
    db.rollback()


def test_a_final_product_with_no_mapping_gets_one_and_a_mapped_one_reuses_it(db, store):
    """The product picker lists final products too (spec, "Product on a line"); choosing one with no
    mapping yet makes an exact one, one unit per line; one already mapped uses that mapping."""
    output_id = link_product(db, store.org_id, PRODUCT)
    reused = _item(store, product={"source_output_id": str(output_id)})
    assert reused["product_mapping_id"] == str(store.mapping.id)

    InventoryRepository(db).create_inventory_item(
        store.org_id, name="Kawakawa Gin 500ml", quantity="4", unit="units", inventory_type="final_product"
    )
    kawakawa = link_product(db, store.org_id, "Kawakawa Gin 500ml")
    db.commit()
    made = _item(store, code="KG500", product={"source_output_id": str(kawakawa)})
    mapping = db.get(ProductMapping, UUID(made["product_mapping_id"]))
    assert (
        mapping.biz_e_source_output_id,
        mapping.biz_e_product_name,
        mapping.xero_description_pattern,
        mapping.match_type,
        mapping.units_per_line,
        mapping.is_active,
    ) == (kawakawa, "Kawakawa Gin 500ml", "Kawakawa Gin 500ml", "exact", 1, True)
    again = _item(store, code="KG500-2", product={"source_output_id": str(kawakawa)})
    assert again["product_mapping_id"] == made["product_mapping_id"], "a second item reuses it"

    resp = store.client.post(
        ITEMS, json={"code": "Z", "description": "x", "unit_price": 1, "product": {"source_output_id": str(uuid4())}}
    )
    assert resp.status_code == 400 and resp.get_json()["error"] == "Product not found"
    both = {"product_mapping_id": str(store.mapping.id), "source_output_id": str(kawakawa)}
    resp = store.client.post(ITEMS, json={"code": "Z", "description": "x", "unit_price": 1, "product": both})
    assert resp.status_code == 400 and "exactly one" in resp.get_json()["error"]

    # A product turned off can't be chosen, but an item that already has it keeps it on an edit.
    store.mapping.is_active = False
    db.commit()
    resp = store.client.post(
        ITEMS,
        json={
            "code": "Z",
            "description": "x",
            "unit_price": 1,
            "product": {"product_mapping_id": str(store.mapping.id)},
        },
    )
    assert resp.status_code == 400
    resp = store.client.patch(
        f"{ITEMS}/{reused['id']}",
        json={"description": "Renamed", "product": {"product_mapping_id": str(store.mapping.id)}},
    )
    assert resp.status_code == 200, resp.get_json()


def test_a_product_on_an_item_cannot_be_deleted(db, store):
    _item(store, product={"product_mapping_id": str(store.mapping.id)})
    resp = store.client.delete(f"/api/crm/product-mappings/{store.mapping.id}")
    assert resp.status_code == 409 and "Turn it off" in resp.get_json()["error"]
    assert db.get(ProductMapping, store.mapping.id) is not None


# --- on an invoice line ---------------------------------------------------------------------------


def test_a_line_picked_from_an_item_is_pre_filled_and_takes_the_items_product_stock(db, store):
    gin = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    freight = _item(store, code="FREIGHT", description="Courier", unit_price="12.00", gst=False)
    resp = _invoice(
        store,
        [
            {"invoice_item_id": gin["id"], "quantity": 2},
            {"invoice_item_id": freight["id"], "quantity": 1},
            {"invoice_item_id": gin["id"], "quantity": 1, "unit_amount": "40.00", "description": "Gin, staff price"},
            {"description": "Free-text line", "quantity": 1, "unit_amount": "5.00"},
        ],
    )
    assert resp.status_code == 201, resp.get_json()
    invoice = resp.get_json()["invoice"]
    got = [
        (
            line["invoice_item_id"],
            line["item_code"],
            line["description"],
            line["unit_amount"],
            line["tax_type"],
            line["product_mapping_id"],
        )
        for line in invoice["line_items"]
    ]
    assert got == [
        (gin["id"], "WG700", "Wildflower Gin 700ml bottle", 45.0, "GST15", str(store.mapping.id)),
        (freight["id"], "FREIGHT", "Courier", 12.0, "NONE", None),
        (gin["id"], "WG700", "Gin, staff price", 40.0, "GST15", str(store.mapping.id)),
        (None, None, "Free-text line", 5.0, "GST15", None),
    ]
    assert (invoice["sub_total"], invoice["total_tax"]) == (147.0, 20.25)

    # Approved, the item's product takes its stock oldest batch first, like any line with a product.
    assert store.client.post(f"/api/crm/invoices/{invoice['id']}/approve").status_code == 200
    assert _stock(db, store) == [D("2"), D("20")]
    assert len(_allocations(db, store.org_id)) == 2
    assert store.client.get(ITEMS).get_json()["items"][1]["invoice_count"] == 1

    # Changing the item afterwards never changes the invoice already written.
    store.client.patch(f"{ITEMS}/{gin['id']}", json={"unit_price": "99.00", "description": "Changed"})
    lines = store.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]["line_items"]
    assert (lines[0]["unit_amount"], lines[0]["description"]) == (45.0, "Wildflower Gin 700ml bottle")


def test_an_items_product_turned_off_is_named_on_the_line(db, store):
    gin = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    store.mapping.is_active = False
    db.commit()
    resp = _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}])
    assert resp.status_code == 400 and "product of item WG700 is turned off" in resp.get_json()["error"]


def test_an_item_on_an_invoice_is_archived_not_deleted_and_stays_on_its_lines(db, store):
    unused = _item(store, code="UNUSED")
    resp = store.client.delete(f"{ITEMS}/{unused['id']}")
    assert resp.status_code == 200 and resp.get_json() == {"deleted": True, "archived": False, "item": None}
    assert db.get(SalesInvoiceItem, UUID(unused["id"])) is None

    gin = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    invoice = _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}]).get_json()["invoice"]
    resp = store.client.delete(f"{ITEMS}/{gin['id']}")
    body = resp.get_json()
    assert resp.status_code == 200 and (body["deleted"], body["archived"], body["item"]["archived"]) == (
        False,
        True,
        True,
    )
    assert [i["code"] for i in store.client.get(ITEMS).get_json()["items"]] == []
    assert [i["code"] for i in store.client.get(f"{ITEMS}?include_archived=1").get_json()["items"]] == ["WG700"]

    # No new line can pick it...
    resp = _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}])
    assert resp.status_code == 400 and "WG700 is archived" in resp.get_json()["error"]
    line = invoice["line_items"][0]
    resp = store.client.patch(
        f"/api/crm/invoices/{invoice['id']}",
        json={"line_items": [{"invoice_item_id": gin["id"], "quantity": 1, "unit_amount": 45}]},
    )
    assert resp.status_code == 400, "a new line (no id) can't pick an archived item either"
    # ...but the line that has it keeps it through an edit.
    resp = store.client.patch(
        f"/api/crm/invoices/{invoice['id']}",
        json={"line_items": [{"id": line["id"], "invoice_item_id": gin["id"], "quantity": 2, "unit_amount": 45}]},
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["invoice"]["line_items"][0]["invoice_item_id"] == gin["id"]

    # The database refuses to delete it under the line, whatever the service does.
    with pytest.raises(IntegrityError):
        db.query(SalesInvoiceItem).filter(SalesInvoiceItem.id == UUID(gin["id"])).delete(synchronize_session=False)
        db.flush()
    db.rollback()

    # Restored, it can be picked again.
    resp = store.client.patch(f"{ITEMS}/{gin['id']}", json={"archived": False})
    assert resp.status_code == 200 and resp.get_json()["item"]["archived"] is False
    assert _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}]).status_code == 201
    assert store.client.patch(f"{ITEMS}/{gin['id']}", json={"archived": "no"}).status_code == 400


# --- tenants and permissions ----------------------------------------------------------------------


def test_another_org_cannot_see_change_or_use_this_orgs_items(db, store, flask_app):  # noqa: F811
    gin = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    other = OrganisationFactory()
    db.commit()
    try:
        stranger = user_client(db, flask_app, other)
        assert stranger.get(f"{ITEMS}?include_archived=1").get_json()["items"] == []
        assert stranger.patch(f"{ITEMS}/{gin['id']}", json={"unit_price": 1}).status_code == 404
        assert stranger.delete(f"{ITEMS}/{gin['id']}").status_code == 404
        their_contact = XeroContact(org_id=other.id, source="bize", name="Their Shop")
        db.add(their_contact)
        db.commit()
        resp = stranger.post(
            f"/api/crm/customers/{their_contact.id}/invoices",
            json={"line_items": [{"invoice_item_id": gin["id"], "quantity": 1}]},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert resp.status_code == 400 and "item not found" in resp.get_json()["error"]
        resp = stranger.post(
            ITEMS,
            json={
                "code": "X",
                "description": "x",
                "unit_price": 1,
                "product": {"product_mapping_id": str(store.mapping.id)},
            },
        )
        assert resp.status_code == 400, "nor name this org's product on its own item"
        db.expire_all()
        assert db.get(SalesInvoiceItem, UUID(gin["id"])).unit_price == D("45.0000")

        # The database refuses both cross-org links on its own.
        theirs_id = uuid4()
        db.add(XeroInvoice(id=theirs_id, org_id=other.id, source="bize", xero_invoice_id=f"bize:{theirs_id}"))
        db.flush()
        db.add(XeroInvoiceLineItem(org_id=other.id, invoice_id=theirs_id, invoice_item_id=UUID(gin["id"])))
        with pytest.raises(IntegrityError, match="fk_xero_invoice_line_org_invoice_item"):
            db.commit()
        db.rollback()
        db.add(
            SalesInvoiceItem(
                org_id=other.id, code="X", description="x", unit_price=1, product_mapping_id=store.mapping.id
            )
        )
        with pytest.raises(IntegrityError, match="fk_sales_invoice_items_org_mapping"):
            db.commit()
        db.rollback()
    finally:
        _clear_items(db, other.id)
        _drop_org(db, other.id)


def test_the_services_own_org_filters_hold_without_the_requests_tenant_filter(db, store):
    """Outside a request there is no global tenant filter: the services' own org filters are all
    that keep org B off org A's items and products."""
    from app.features.crm.services.bize_invoices import BizeInvoiceService, InvoiceError, InvoiceNotFoundError
    from app.features.crm.services.invoice_items import InvoiceItemService

    gin = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    other = OrganisationFactory()
    db.commit()
    try:
        their_contact = XeroContact(org_id=other.id, source="bize", name="Their Shop")
        db.add(their_contact)
        db.commit()
        items = InvoiceItemService(db)
        for call in (
            lambda: items.update(other.id, UUID(gin["id"]), {"unit_price": 1}, None),
            lambda: items.delete(other.id, UUID(gin["id"]), None),
        ):
            with pytest.raises(InvoiceNotFoundError):
                call()
            db.rollback()
        with pytest.raises(InvoiceError, match="Product not found"):
            items.create(
                other.id,
                {
                    "code": "X",
                    "description": "x",
                    "unit_price": 1,
                    "product": {"product_mapping_id": str(store.mapping.id)},
                },
                None,
            )
        db.rollback()
        with pytest.raises(InvoiceError, match="item not found"):
            BizeInvoiceService(db).create_draft(
                other.id, their_contact.id, {"line_items": [{"invoice_item_id": gin["id"], "quantity": 1}]}, None
            )
        db.rollback()
        db.expire_all()
        assert db.get(SalesInvoiceItem, UUID(gin["id"])).unit_price == D("45.0000")
    finally:
        _clear_items(db, other.id)
        _drop_org(db, other.id)


def test_anyone_in_sales_reads_items_and_only_sales_manage_changes_them(db, store, flask_app):  # noqa: F811
    gin = _item(store)
    body = {"code": "NEW", "description": "x", "unit_price": 1}
    for client in (
        user_client(db, flask_app, store.org, permissions=["sales.view"]),
        user_client(db, flask_app, store.org, permissions=["sales.view", "sales.record", "sales.invoice.approve"]),
        user_client(db, flask_app, store.org, role=UserRole.SALES),
    ):
        assert client.get(ITEMS).status_code == 200
        assert client.post(ITEMS, json=body).status_code == 403
        assert client.patch(f"{ITEMS}/{gin['id']}", json={"unit_price": 2}).status_code == 403
        assert client.delete(f"{ITEMS}/{gin['id']}").status_code == 403
    nobody = user_client(db, flask_app, store.org, permissions=["inventory.view"])
    assert nobody.get(ITEMS).status_code == 403
    manager = user_client(db, flask_app, store.org, permissions=["sales.view", "sales.manage"])
    assert manager.post(ITEMS, json=body).status_code == 201
    assert manager.patch(f"{ITEMS}/{gin['id']}", json={"unit_price": 2}).status_code == 200
    # A sales.record user picks items on the invoices they write.
    recorder = user_client(db, flask_app, store.org, permissions=["sales.view", "sales.record"])
    assert _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}], client=recorder).status_code == 201


def test_the_sales_settings_page_has_the_invoice_items_section(store):
    html = store.client.get("/crm/configuration").get_data(as_text=True)
    assert 'id="invoice-items"' in html and "data-ss-items" in html and "Add an item" in html


def test_create_and_edit_replay_with_an_idempotency_key(db, store):
    body = {"code": "ONCE", "description": "x", "unit_price": 1}
    headers = {"Idempotency-Key": "item-create-1"}
    first = store.client.post(ITEMS, json=body, headers=headers)
    second = store.client.post(ITEMS, json=body, headers=headers)
    assert (first.status_code, second.status_code) == (201, 201)
    assert second.headers.get("Idempotent-Replay") == "true"
    assert db.query(SalesInvoiceItem).filter(SalesInvoiceItem.org_id == store.org_id).count() == 1


# --- the migration --------------------------------------------------------------------------------


def test_migration_adds_the_table_and_line_link_and_downgrade_refuses_while_a_line_or_the_catalog_has_items(
    db, monkeypatch
):
    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_items_001")
    schema = "nxitems_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            for ddl in (
                "CREATE TABLE organisations(id uuid PRIMARY KEY)",
                "CREATE TABLE users(id uuid PRIMARY KEY)",
                "CREATE TABLE product_mappings(id uuid PRIMARY KEY, org_id uuid NOT NULL, UNIQUE(org_id, id))",
                "CREATE TABLE xero_invoice_line_items(id uuid PRIMARY KEY, org_id uuid NOT NULL, invoice_id uuid)",
            ):
                connection.execute(text(ddl))
            ids = {"org": uuid4(), "line": uuid4(), "item": uuid4()}
            connection.execute(text("INSERT INTO organisations VALUES (:org)"), ids)
            connection.execute(text("INSERT INTO xero_invoice_line_items VALUES (:line, :org, NULL)"), ids)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            assert connection.execute(text("SELECT invoice_item_id FROM xero_invoice_line_items")).scalar() is None
            connection.execute(
                text(
                    "INSERT INTO sales_invoice_items(id, org_id, code, description, unit_price, created_at, updated_at)"
                    " VALUES (:item, :org, 'WG700', 'Gin', 45, now(), now())"
                ),
                ids,
            )
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text(
                        "INSERT INTO sales_invoice_items(id, org_id, code, description, unit_price, created_at,"
                        " updated_at) VALUES (gen_random_uuid(), :org, 'wg700', 'Gin', 45, now(), now())"
                    ),
                    ids,
                )
            connection.execute(text("UPDATE xero_invoice_line_items SET invoice_item_id = :item"), ids)
            with pytest.raises(RuntimeError, match="picked from invoice items"):
                migration.downgrade()
            connection.execute(text("UPDATE xero_invoice_line_items SET invoice_item_id = NULL"))
            # No line names an item now, but the catalog is still saved settings (cross-review !846 #3):
            # an unused item, and an archived one alone, each still refuse the drop.
            with pytest.raises(RuntimeError, match="1 invoice item"), connection.begin_nested():
                migration.downgrade()
            connection.execute(text("UPDATE sales_invoice_items SET archived_at = now()"))
            with pytest.raises(RuntimeError, match="archived ones included"), connection.begin_nested():
                migration.downgrade()
            assert connection.execute(text("SELECT count(*) FROM sales_invoice_items")).scalar() == 1
            connection.execute(text("DELETE FROM sales_invoice_items"))
            migration.downgrade()
            tables = connection.execute(
                text("SELECT count(*) FROM information_schema.tables WHERE table_schema = :s AND table_name = :t"),
                {"s": schema, "t": "sales_invoice_items"},
            ).scalar()
            assert tables == 0
            assert connection.execute(text("SELECT count(*) FROM xero_invoice_line_items")).scalar() == 1
        finally:
            transaction.rollback()


def test_an_item_saved_while_the_downgrade_runs_waits_and_is_never_dropped(db, monkeypatch):
    """review-nx !846: the empty-catalog check and the DROP were separate moments, so an item
    committed between them went with the table. A second connection now saves in that gap: it has
    to wait on the downgrade's lock instead of committing a row the drop then erases."""
    from sqlalchemy.exc import OperationalError

    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_items_001")
    schema = "nxitems_" + uuid4().hex
    engine = db.get_bind()
    ids = {"org": uuid4(), "item": uuid4()}
    with engine.begin() as setup:  # committed, so the second connection can see the schema
        setup.execute(text(f'CREATE SCHEMA "{schema}"'))
        setup.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        for ddl in (
            "CREATE TABLE organisations(id uuid PRIMARY KEY)",
            "CREATE TABLE users(id uuid PRIMARY KEY)",
            "CREATE TABLE product_mappings(id uuid PRIMARY KEY, org_id uuid NOT NULL, UNIQUE(org_id, id))",
            "CREATE TABLE xero_invoice_line_items(id uuid PRIMARY KEY, org_id uuid NOT NULL, invoice_id uuid)",
        ):
            setup.execute(text(ddl))
        setup.execute(text("INSERT INTO organisations VALUES (:org)"), ids)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(setup)))
        migration.upgrade()

    seen = {}

    def save_an_item():
        with engine.connect() as other, other.begin():
            other.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            other.execute(text("SET LOCAL lock_timeout = '300ms'"))
            try:
                other.execute(
                    text(
                        "INSERT INTO sales_invoice_items(id, org_id, code, description, unit_price, created_at,"
                        " updated_at) VALUES (:item, :org, 'WG700', 'Gin', 45, now(), now())"
                    ),
                    ids,
                )
                seen["save"] = "committed"
            except OperationalError:
                seen["save"] = "waited"
                raise

    class SaveAfterTheCatalogCount:
        """The migration's connection, with a concurrent save fired right after the catalog count."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, statement, *args, **kwargs):
            result = self._conn.execute(statement, *args, **kwargs)
            if "count(*) FROM sales_invoice_items" in str(statement):
                try:
                    save_an_item()
                except OperationalError:
                    pass
            return result

        def __getattr__(self, name):
            return getattr(self._conn, name)

    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            operations = Operations(MigrationContext.configure(connection))
            monkeypatch.setattr(operations, "get_bind", lambda: SaveAfterTheCatalogCount(connection))
            monkeypatch.setattr(migration, "op", operations)
            migration.downgrade()
            transaction.commit()
        assert seen["save"] == "waited", "a save in the gap committed, and the drop then erased it"
    finally:
        with engine.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


# --- cross-review !846 (Codex, 2026-12-15) --------------------------------------------------------
# 1. A kept line still naming the item it was saved with fills its blanks from its own saved row,
#    never from the item as it is now: editing or archiving the item rewrites no invoice.
# 2. Deleting an item waits for an invoice save that picked it, so the save never hits a
#    foreign-key error and the delete archives instead.
# 3. Downgrade refuses while any item is saved (in the migration test above).


def test_an_edit_that_keeps_a_line_keeps_its_saved_price_gst_text_code_and_product(db, store):
    gin = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    invoice = _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}]).get_json()["invoice"]
    invoice = store.client.post(f"/api/crm/invoices/{invoice['id']}/approve").get_json()["invoice"]
    assert _stock(db, store) == [D("4"), D("20")]
    other = _item(store, code="OTHER", description="Other gin", unit_price="1.00")
    resp = store.client.patch(
        f"{ITEMS}/{gin['id']}",
        json={
            "code": "NEW",
            "description": "Changed",
            "unit_price": "99.00",
            "gst": False,
            "product": None,
        },
    )
    assert resp.status_code == 200, resp.get_json()
    assert store.client.patch(f"{ITEMS}/{gin['id']}", json={"archived": True}).status_code == 200

    line = invoice["line_items"][0]
    resp = store.client.patch(
        f"/api/crm/invoices/{invoice['id']}",
        json={"line_items": [{"id": line["id"], "invoice_item_id": gin["id"], "quantity": 2}]},
    )

    assert resp.status_code == 200, resp.get_json()
    saved = resp.get_json()["invoice"]["line_items"][0]
    assert (
        saved["invoice_item_id"],
        saved["item_code"],
        saved["description"],
        saved["unit_amount"],
        saved["tax_type"],
        saved["product_mapping_id"],
    ) == (gin["id"], "WG700", "Wildflower Gin 700ml bottle", 45.0, "GST15", str(store.mapping.id))
    assert _stock(db, store) == [D("3"), D("20")], "the quantity edit takes one more of the same product"

    # Switching the kept line to another item is an item change: that item fills the blanks.
    resp = store.client.patch(
        f"/api/crm/invoices/{invoice['id']}",
        json={"line_items": [{"id": line["id"], "invoice_item_id": other["id"], "quantity": 2}]},
    )
    assert resp.status_code == 200, resp.get_json()
    switched = resp.get_json()["invoice"]["line_items"][0]
    assert (switched["item_code"], switched["description"], switched["unit_amount"]) == ("OTHER", "Other gin", 1.0)


def test_linking_a_product_to_an_item_never_maps_a_saved_free_line_or_takes_its_stock(db, store):
    """Codex probe: a price-only round trip of a line picked from an unmapped item, after the item
    gains a code change and a product, keeps the line unmapped and takes no stock."""
    item = _item(store, gst=False)
    invoice = _invoice(store, [{"invoice_item_id": item["id"], "quantity": 2}]).get_json()["invoice"]
    invoice = store.client.post(f"/api/crm/invoices/{invoice['id']}/approve").get_json()["invoice"]
    before = _stock(db, store)
    resp = store.client.patch(
        f"{ITEMS}/{item['id']}",
        json={"code": "NEW", "gst": True, "product": {"product_mapping_id": str(store.mapping.id)}},
    )
    assert resp.status_code == 200, resp.get_json()

    rows = invoice["line_items"]
    assert rows[0]["product_mapping_id"] is None
    rows[0]["unit_amount"] = 20
    resp = store.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": rows})

    assert resp.status_code == 200, resp.get_json()
    line = resp.get_json()["invoice"]["line_items"][0]
    assert (line["product_mapping_id"], line["item_code"], line["tax_type"]) == (None, "WG700", "NONE")
    assert _stock(db, store) == before
    assert _allocations(db, store.org_id) == []


def test_deleting_an_item_waits_for_an_invoice_save_that_picked_it(db, store, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    from app.features.crm.services.bize_invoices import BizeInvoiceService
    from app.features.crm.services.invoice_items import InvoiceItemService

    gin = _item(store)
    db.commit()
    engine = db.get_bind()
    seen = {}
    original = BizeInvoiceService._items

    def items_then_delete(self, *args, **kwargs):
        found = original(self, *args, **kwargs)
        # A second connection deletes the item between the save's item read and its line insert.
        with Session(bind=engine) as other:
            other.execute(text("SET LOCAL lock_timeout = '300ms'"))
            try:
                InvoiceItemService(other).delete(store.org_id, UUID(gin["id"]), None)
                seen["delete"] = "deleted"
            except OperationalError:
                other.rollback()
                seen["delete"] = "waited"
        return found

    monkeypatch.setattr(BizeInvoiceService, "_items", items_then_delete)
    resp = _invoice(store, [{"invoice_item_id": gin["id"], "quantity": 1}])
    monkeypatch.undo()

    assert seen["delete"] == "waited", "the save's FOR SHARE read holds the delete off until it commits"
    assert resp.status_code == 201, resp.get_json()
    # Once the save is in, the same delete sees the line and archives the item instead.
    resp = store.client.delete(f"{ITEMS}/{gin['id']}")
    assert resp.status_code == 200 and resp.get_json()["archived"] is True
    db.expire_all()
    assert db.get(SalesInvoiceItem, UUID(gin["id"])) is not None


def test_a_code_taken_after_the_check_is_a_409_and_a_huge_price_a_400(db, store, monkeypatch):
    """Codex probes: the duplicate-code pre-check can be stale by the time the row is written."""
    from app.features.crm.services.invoice_items import InvoiceItemService

    _item(store)
    other = _item(store, code="OTHER")
    monkeypatch.setattr(InvoiceItemService, "_code_taken", lambda *a, **kw: False)
    resp = store.client.post(ITEMS, json={"code": "wg700", "unit_price": "10", "description": "Test"})
    assert resp.status_code == 409 and "wg700" in resp.get_json()["error"]
    resp = store.client.patch(f"{ITEMS}/{other['id']}", json={"code": "WG700"})
    assert resp.status_code == 409 and "WG700" in resp.get_json()["error"]
    monkeypatch.undo()

    resp = store.client.post(
        ITEMS, json={"code": "BIG", "unit_price": "100000000000000000000000000000", "description": "Test"}
    )
    assert resp.status_code == 400 and resp.get_json()["error"] == "unit_price is too large"
    assert sorted(i["code"] for i in store.client.get(ITEMS).get_json()["items"]) == ["OTHER", "WG700"]
