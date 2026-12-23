"""Keeping invoice items and product links when Xero is added (SALES-NX-MAPPING; spec
.agents/specs/sales-without-xero.md).

An organisation has its items and products in biz-e, sells, then gets Xero sales with codes and words
of their own. Both kinds of sale must take the right product's stock, a clash is said out loud and
never guessed, and nothing done to the mappings changes a sale already made. No Xero client is built.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.user import UserRole
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests import test_sales_invoice_items as items
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.product_outputs import link_product
from tests.sql_profile_helpers import count_queries
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export

db = items.db
xero_calls = items.xero_calls
shop = items.shop
store = items.store
PRODUCT = items.PRODUCT
_allocations = items._allocations
_item = items._item
_stock = items._stock
D = Decimal
MAPPINGS = "/api/crm/product-mappings"


def _xero_sale(db, org_id, quantity=1, *, code=None, words=None, status="AUTHORISED", number=None):
    """A sale as the Xero sync stores it."""
    invoice = XeroInvoice(
        org_id=org_id,
        source="xero",
        xero_tenant_id="test-tenant",
        xero_invoice_id=str(uuid4()),
        invoice_number=number or f"INV-{uuid4().hex[:6]}",
        invoice_type="ACCREC",
        status=status,
        date=sales_today(),
        currency_code="NZD",
        sub_total=D("10"),
        total=D("11.50"),
    )
    db.add(invoice)
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org_id,
            invoice_id=invoice.id,
            xero_line_item_id=str(uuid4()),
            description=words,
            item_code=code,
            quantity=D(quantity),
            unit_amount=D("10"),
            line_amount=D("10"),
        )
    )
    db.commit()
    return invoice.xero_invoice_id


def _sync(db, org_id):
    summary = SalesTraceabilityService(db).reconcile_org(org_id, source="xero")
    db.commit()
    return summary


def _second_product(db, store, name="Barrel Gin", quantity="10"):
    lot = InventoryRepository(db).create_inventory_item(
        store.org_id, name=name, quantity=quantity, unit="units", inventory_type="final_product"
    )
    output_id = link_product(db, store.org_id, name)
    db.commit()
    return lot.id, output_id


def _map(store, pattern, output_id, name=PRODUCT, status=201, **extra):
    body = {
        "biz_e_product_name": name,
        "biz_e_source_output_id": str(output_id),
        "xero_description_pattern": pattern,
        "match_type": "exact",
        **extra,
    }
    resp = store.client.post(MAPPINGS, json=body)
    assert resp.status_code == status, resp.get_json()
    return resp.get_json()


def _suggestions(store, client=None):
    resp = (client or store.client).get(f"{MAPPINGS}/suggestions")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["suggestions"]


def _unmatched(store):
    return store.client.get("/api/crm/matching").get_json()["unmatched"]


# --- suggestions ------------------------------------------------------------------------------


def test_a_xero_code_that_is_an_items_code_is_suggested_and_takes_stock_only_once_accepted(db, store):
    store.mapping.units_per_line = 6
    db.commit()
    _item(store, product={"product_mapping_id": str(store.mapping.id)})
    for words in ("Gin, case", "Gin, case (promo)"):
        _xero_sale(db, store.org_id, code=" wg700 ", words=words)
    _xero_sale(db, store.org_id, code="OTHER", words="Something else")
    _xero_sale(db, store.org_id, code="WG700", words="A draft", status="DRAFT")

    assert _suggestions(store) == [
        {
            "item_code": "WG700",
            "item_description": "Wildflower Gin 700ml bottle",
            "archived": False,
            "xero_descriptions": ["Gin, case", "Gin, case (promo)"],
            "invoice_count": 2,
            "status": "ready",
            "product_mapping_id": str(store.mapping.id),
            "product_name": PRODUCT,
            "source_output_id": str(store.mapping.biz_e_source_output_id),
            "units_per_line": 6,
        }
    ]
    assert _sync(db, store.org_id)["unmapped"] == 3, "a suggestion is never applied by itself"
    assert _stock(db, store) == [D("5"), D("20")]

    _map(store, "WG700", store.mapping.biz_e_source_output_id, units_per_line=6)
    assert _suggestions(store) == []
    assert _sync(db, store.org_id)["allocated"] == 2
    assert _stock(db, store) == [D("0"), D("13")], "two cases of six, the oldest batch first"


def test_an_archived_item_still_explains_old_sales_and_one_without_a_product_says_so(db, store):
    old = _item(store, code="OLD", product={"product_mapping_id": str(store.mapping.id)})
    assert store.client.patch(f"{items.ITEMS}/{old['id']}", json={"archived": True}).status_code == 200
    _item(store, code="LOOSE")
    _item(store, code="OFF", product={"product_mapping_id": str(store.mapping.id)})
    for code in ("OLD", "LOOSE", "OFF"):
        _xero_sale(db, store.org_id, code=code, words=f"{code} words")
    found = {s["item_code"]: (s["status"], s["archived"]) for s in _suggestions(store)}
    assert found == {"OLD": ("ready", True), "LOOSE": ("no_product", False), "OFF": ("ready", False)}

    assert store.client.put(f"{MAPPINGS}/{store.mapping.id}", json={"is_active": False}).status_code == 200
    assert {s["item_code"]: s["status"] for s in _suggestions(store)} == {
        "OLD": "product_off",
        "LOOSE": "no_product",
        "OFF": "product_off",
    }


def test_suggestions_never_cross_organisations_and_need_the_sales_permission(db, store, flask_app):  # noqa: F811
    _item(store, product={"product_mapping_id": str(store.mapping.id)})
    other = OrganisationFactory()
    db.commit()
    other_id = other.id
    try:
        _xero_sale(db, other_id, code="WG700", words="Another organisation's sale")
        assert _suggestions(store) == []
        assert _suggestions(store, user_client(db, flask_app, other)) == []
        floor = user_client(db, flask_app, store.org, role=UserRole.PRODUCTION)
        assert floor.get(f"{MAPPINGS}/suggestions").status_code == 403
        body = {"biz_e_product_name": PRODUCT, "xero_description_pattern": "WG700"}
        seller = user_client(db, flask_app, store.org, role=UserRole.SALES)
        assert seller.post(MAPPINGS, json=body).status_code == 403
    finally:
        items._drop_org(db, other_id)


# --- clashes ----------------------------------------------------------------------------------


def test_a_second_exact_rule_for_something_else_is_refused_and_the_first_keeps_working(db, store):
    _lot, barrel = _second_product(db, store)
    gin = store.mapping.biz_e_source_output_id
    _map(store, "GIN-A", gin)
    refused = _map(store, " gin-a ", barrel, name="Barrel Gin", status=409)
    assert refused["code"] == "mapping_conflict"
    assert refused["error"] == (f"“GIN-A” is already matched to {PRODUCT}. Turn that mapping off or delete it first.")
    # The same product at another pack size is a clash too, and so is one inside a single save.
    _map(store, "gin-A", gin, name="Gin by the case", units_per_line=6, status=409)
    pair = [
        {"biz_e_product_name": n, "biz_e_source_output_id": str(o), "xero_description_pattern": "NEW-1"}
        for n, o in ((PRODUCT, gin), ("Barrel Gin", barrel))
    ]
    assert store.client.post(f"{MAPPINGS}/bulk", json={"mappings": pair}).status_code == 409
    patterns = [m["xero_description_pattern"] for m in store.client.get(MAPPINGS).get_json()["product_mappings"]]
    assert sorted(patterns) == sorted([store.mapping.xero_description_pattern, "GIN-A"]), "nothing half saved"

    _xero_sale(db, store.org_id, code="GIN-A")
    assert _sync(db, store.org_id)["allocated"] == 1


def test_turning_a_rule_back_on_into_a_clash_is_refused_but_an_old_clash_can_be_edited(db, store):
    _lot, barrel = _second_product(db, store)
    first = _map(store, "GIN-A", store.mapping.biz_e_source_output_id)["product_mapping"]
    assert store.client.put(f"{MAPPINGS}/{first['id']}", json={"is_active": False}).status_code == 200
    second = _map(store, "GIN-A", barrel, name="Barrel Gin")["product_mapping"]
    assert store.client.put(f"{MAPPINGS}/{first['id']}", json={"is_active": True}).status_code == 409

    # Both on, as rules saved before this check could be.
    db.query(ProductMapping).filter(ProductMapping.org_id == store.org_id).update({"is_active": True})
    db.commit()
    assert store.client.put(f"{MAPPINGS}/{second['id']}", json={"notes": "Checked"}).status_code == 200
    _xero_sale(db, store.org_id, code="GIN-A")
    assert _sync(db, store.org_id) == {"unmapped": 1}
    (row,) = _unmatched(store)
    assert (row["reason"], row["message"]) == (
        "ambiguous",
        f"Matches {' and '.join(sorted(['Barrel Gin', PRODUCT], key=str.casefold))}. Keep one mapping for this line.",
    )


def test_a_line_whose_rule_is_off_says_so(db, store):
    rule = _map(store, "GIN-A", store.mapping.biz_e_source_output_id)["product_mapping"]
    store.client.put(f"{MAPPINGS}/{rule['id']}", json={"is_active": False})
    _xero_sale(db, store.org_id, code="GIN-A")
    _sync(db, store.org_id)
    (row,) = _unmatched(store)
    assert (row["reason"], row["message"]) == ("mapping_off", f"Its mapping to {PRODUCT} is turned off.")


# --- rules that agree, and sales already made -------------------------------------------------


def test_two_rules_for_one_product_agree_whichever_words_the_line_uses(db, store):
    """The product's own name (made with an invoice item) and its Xero code, on one Xero line."""
    gin = store.mapping.biz_e_source_output_id
    _map(store, PRODUCT, gin)
    _map(store, "WG700", gin, name="Gin (Xero code)")
    _xero_sale(db, store.org_id, 2, code="WG700", words=PRODUCT)
    assert _sync(db, store.org_id)["allocated"] == 1
    assert _stock(db, store) == [D("3"), D("20")]


def test_adding_replacing_or_turning_off_rules_leaves_past_sales_on_their_batches(db, store):
    """More of the oldest batch turns up after the sale, so re-matching it would move its stock."""
    gin = store.mapping.biz_e_source_output_id
    first = _map(store, "WG700", gin)["product_mapping"]
    item = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    draft = items._invoice(store, [{"invoice_item_id": item["id"], "quantity": 1}]).get_json()["invoice"]
    assert store.client.post(f"/api/crm/invoices/{draft['id']}/approve").status_code == 200
    _xero_sale(db, store.org_id, 6, code="WG700", words=PRODUCT)
    _sync(db, store.org_id)
    sold, stock = _allocations(db, store.org_id), [D("0"), D("18")]
    assert len(sold) == 3 and _stock(db, store) == stock
    # A recount finds nine more in the oldest batch.
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.REPOSITORY_ADD_QUANTITY):
        db.get(InventoryItem, store.lots[0].id).quantity = D("9")
        db.commit()
    stock = _stock(db, store)
    assert stock == [D("9"), D("18")]

    def unchanged(step):
        SalesTraceabilityService(db).reconcile_org(store.org_id)
        db.commit()
        assert _allocations(db, store.org_id) == sold, step
        assert _stock(db, store) == stock, step

    _map(store, PRODUCT, gin, name="Gin, by name")
    unchanged("another rule for the same product")
    assert store.client.delete(f"{MAPPINGS}/{first['id']}").status_code == 200
    unchanged("the rule it was sold under is deleted, and another one matches it")
    _map(store, "WG700", gin)
    unchanged("the rule is made again")
    assert store.client.delete(f"{MAPPINGS}/{store.mapping.id}").status_code == 409, "an invoice names it"
    assert store.client.put(f"{MAPPINGS}/{store.mapping.id}", json={"is_active": False}).status_code == 200
    unchanged("the invoice item's product is turned off")
    line = (
        db.query(XeroInvoiceLineItem)
        .filter(XeroInvoiceLineItem.invoice_item_id.isnot(None))
        .filter(XeroInvoiceLineItem.org_id == store.org_id)
        .one()
    )
    assert (line.item_code, line.product_mapping_id) == ("WG700", store.mapping.id)


def test_a_replaced_rule_costs_no_query_for_each_past_sale(db, store):
    """Past sales keep the replaced rule's id for good, so a read for each of them never stops growing."""
    _lot, barrel = _second_product(db, store, quantity="20")
    rule = _map(store, "BARREL", barrel, name="Barrel Gin")["product_mapping"]

    def sold_then_rule_replaced(sales):
        nonlocal rule
        for _ in range(sales):
            _xero_sale(db, store.org_id, code="BARREL", words="Barrel Gin")
        assert _sync(db, store.org_id)["allocated"] == sales
        with count_queries() as before:
            _sync(db, store.org_id)
        assert store.client.delete(f"{MAPPINGS}/{rule['id']}").status_code == 200
        rule = _map(store, "BARREL", barrel, name="Barrel Gin")["product_mapping"]
        with count_queries() as after:
            _sync(db, store.org_id)
        db.expire_all()
        with count_queries() as queue:
            assert SalesTraceabilityService(db)._unmatched_sales_lines(store.org_id, 100) == []
        return after.count - before.count, queue.count

    few, few_queue = sold_then_rule_replaced(2)
    many, many_queue = sold_then_rule_replaced(8)

    assert many_queue == few_queue, "the matching queue"
    assert (few, many) == (0, 0), "a sync, against one before the rule was replaced"


@pytest.mark.parametrize("route", ["edit", "replace then edit", "replace at the new size", "turn off and replace"])
def test_a_new_pack_size_leaves_past_sales_as_sold_and_applies_to_the_next(db, store, route):
    """Two bottles sold one per line; the Xero code then means a case of six, whichever way that is said."""
    gin = store.mapping.biz_e_source_output_id
    rule = _map(store, "WG700", gin)["product_mapping"]
    past = _xero_sale(db, store.org_id, 2, code="WG700")
    _sync(db, store.org_id)
    sold = _allocations(db, store.org_id)
    assert _stock(db, store) == [D("3"), D("20")]

    if route.startswith("replace"):
        assert store.client.delete(f"{MAPPINGS}/{rule['id']}").status_code == 200
    elif route.startswith("turn off"):
        assert store.client.put(f"{MAPPINGS}/{rule['id']}", json={"is_active": False}).status_code == 200
    if route == "replace then edit":
        rule = _map(store, "WG700", gin)["product_mapping"]
        _sync(db, store.org_id)
    if route.endswith("edit"):
        resp = store.client.put(f"{MAPPINGS}/{rule['id']}", json={"units_per_line": 6})
        assert resp.status_code == 200, resp.get_json()
    else:
        _map(store, "WG700", gin, name="Gin by the case", units_per_line=6)
    assert _sync(db, store.org_id) == {"already_allocated": 1}
    assert (_allocations(db, store.org_id), _stock(db, store)) == (sold, [D("3"), D("20")])
    assert _unmatched(store) == [], "the queue agrees nothing is wrong with it"

    # A sale that never took stock is matched at the size now: a case of six.
    _xero_sale(db, store.org_id, 1, code="WG700")
    _sync(db, store.org_id)
    assert _stock(db, store) == [D("0"), D("17")]

    # Xero changing the past sale's quantity makes it a new sale, at the size now (as an edit does).
    line = db.query(XeroInvoiceLineItem).join(XeroInvoice).filter(XeroInvoice.xero_invoice_id == past).one()
    line.quantity = D("1")
    db.commit()
    _sync(db, store.org_id)
    assert sum(_stock(db, store)) == D("13")


def test_a_past_sale_with_no_recorded_size_is_held_when_its_rule_is_replaced_at_another(db, store):
    """Sold before sizes were recorded: nothing says which size it was, so the owner is asked."""
    gin = store.mapping.biz_e_source_output_id
    rule = _map(store, "WG700", gin)["product_mapping"]
    _xero_sale(db, store.org_id, 2, code="WG700")
    _sync(db, store.org_id)
    db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == store.org_id).update({"units_per_line": None})
    db.commit()
    store.client.delete(f"{MAPPINGS}/{rule['id']}")
    _map(store, "WG700", gin, units_per_line=6)
    assert _sync(db, store.org_id) == {"size_unknown": 1}
    assert _stock(db, store) == [D("3"), D("20")]
    (row,) = _unmatched(store)
    assert (row["reason"], row["size_unknown"]) == ("allocation_mismatch", True)


def test_replacing_a_rule_with_another_products_uses_that_products_size(db, store):
    lot_id, barrel = _second_product(db, store)
    rule = _map(store, "GIN-A", store.mapping.biz_e_source_output_id)["product_mapping"]
    _xero_sale(db, store.org_id, 1, code="GIN-A")
    _sync(db, store.org_id)
    store.client.delete(f"{MAPPINGS}/{rule['id']}")
    _map(store, "GIN-A", barrel, name="Barrel Gin", units_per_line=6)
    _sync(db, store.org_id)
    assert _stock(db, store) == [D("5"), D("20")]
    assert D(str(db.get(InventoryItem, lot_id).quantity)) == D("4")


def test_pointing_a_rule_at_another_product_still_re_matches_its_xero_sales(db, store):
    lot_id, barrel = _second_product(db, store)
    rule = _map(store, "GIN-A", store.mapping.biz_e_source_output_id)["product_mapping"]
    _xero_sale(db, store.org_id, 2, code="GIN-A")
    _sync(db, store.org_id)
    assert _stock(db, store) == [D("3"), D("20")]
    resp = store.client.put(f"{MAPPINGS}/{rule['id']}", json={"biz_e_source_output_id": str(barrel)})
    assert resp.status_code == 200
    _sync(db, store.org_id)
    assert _stock(db, store) == [D("5"), D("20")]
    assert D(str(db.get(InventoryItem, lot_id).quantity)) == D("8")


@pytest.mark.parametrize("words", ["WG700", PRODUCT])
def test_both_kinds_of_sale_take_the_same_products_oldest_batch(db, store, xero_calls, words):
    """An item sold on a biz-e invoice and the same product sold in Xero, and a biz-e line of free
    text that happens to say the rule's words, which takes nothing."""
    _map(store, words, store.mapping.biz_e_source_output_id)
    item = _item(store, product={"product_mapping_id": str(store.mapping.id)})
    lines = [
        {"invoice_item_id": item["id"], "quantity": 3},
        {"description": words, "quantity": 4, "unit_amount": "1.00"},
    ]
    draft = items._invoice(store, lines).get_json()["invoice"]
    assert store.client.post(f"/api/crm/invoices/{draft['id']}/approve").status_code == 200
    assert _stock(db, store) == [D("2"), D("20")]
    _xero_sale(db, store.org_id, 4, code=words)
    _sync(db, store.org_id)
    assert _stock(db, store) == [D("0"), D("18")]
    assert xero_calls == []


def test_the_mapping_list_names_the_items_that_depend_on_each_rule(store):
    _item(store, product={"product_mapping_id": str(store.mapping.id)})
    gone = _item(store, code="GONE", product={"product_mapping_id": str(store.mapping.id)})
    store.client.patch(f"{items.ITEMS}/{gone['id']}", json={"archived": True})
    (row,) = store.client.get(MAPPINGS).get_json()["product_mappings"]
    assert row["invoice_item_codes"] == ["WG700"]


# --- a product turned off while a draft sells it (SALES-NX-OFF-PRODUCT-WARN) ---------------------


def _turn(store, mapping_id, on):
    resp = store.client.put(f"{MAPPINGS}/{mapping_id}", json={"is_active": on})
    assert resp.status_code == 200, resp.get_json()


def _gin_draft(store):
    gin = str(store.mapping.id)
    lines = [
        {"description": "Gin", "quantity": 1, "unit_amount": 40, "product_mapping_id": gin},
        {"description": "Gin, gift wrapped", "quantity": 1, "unit_amount": 45, "product_mapping_id": gin},
        {"description": "Freight", "quantity": 1, "unit_amount": 10},
    ]
    resp = items._invoice(store, lines)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["invoice"]


def _seen(store, invoice_id):
    return store.client.get(f"/api/crm/invoices/{invoice_id}").get_json()["invoice"]


def _approve(store, invoice, products_off):
    shown = {"updated_at": invoice["updated_at"], "gst_registered": True, "products_off": products_off}
    return store.client.post(f"/api/crm/invoices/{invoice['id']}/approve", json={"shown": shown})


def test_a_draft_names_the_products_on_it_that_are_turned_off(db, store):
    draft = _gin_draft(store)
    assert draft["products_off"] == []
    _turn(store, store.mapping.id, False)
    off = [{"product_mapping_id": str(store.mapping.id), "name": PRODUCT, "lines": 2}]
    assert _seen(store, draft["id"])["products_off"] == off
    before = _stock(db, store)
    resp = _approve(store, _seen(store, draft["id"]), [str(store.mapping.id)])
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["invoice"]["products_off"] == off
    assert resp.get_json()["matching"]["unmapped"] == 3, "two for the product that is off, one for freight"
    assert _stock(db, store) == before


@pytest.mark.parametrize("off_when_asked", [False, True])
def test_approving_is_refused_when_a_product_was_turned_on_or_off_since_it_was_shown(db, store, off_when_asked):
    draft = _gin_draft(store)
    before = _stock(db, store)
    if off_when_asked:
        _turn(store, store.mapping.id, False)
    asked = _seen(store, draft["id"])
    _turn(store, store.mapping.id, off_when_asked)
    resp = _approve(store, asked, [row["product_mapping_id"] for row in asked["products_off"]])
    assert resp.status_code == 409, resp.get_json()
    assert "nothing was approved" in resp.get_json()["error"]
    now = _seen(store, draft["id"])
    assert (now["status"], now["invoice_number"], _stock(db, store)) == ("DRAFT", None, before)
    again = _approve(store, now, [row["product_mapping_id"] for row in now["products_off"]])
    assert again.status_code == 200, again.get_json()


def test_a_sale_before_go_live_and_a_xero_sale_warn_of_no_product_off(db, store):
    from datetime import timedelta

    from app.core.db.models.organisation import Organisation
    from app.features.crm.services.mapping_rules import products_off

    draft = _gin_draft(store)
    _turn(store, store.mapping.id, False)
    org = db.get(Organisation, store.org_id)
    for days, named in ((1, 0), (0, 1)):  # sales dated before go-live take no stock, product off or not
        org.go_live_date = sales_today() + timedelta(days=days)
        db.commit()
        assert len(_seen(store, draft["id"])["products_off"]) == named, days
    xero_id = _xero_sale(db, store.org_id, words=PRODUCT)
    sale = (
        db.query(XeroInvoice).filter(XeroInvoice.org_id == store.org_id, XeroInvoice.xero_invoice_id == xero_id).one()
    )
    line = db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == sale.id).one()
    line.product_mapping_id = store.mapping.id
    db.flush()
    assert products_off(db, sale) == []
    db.rollback()


def test_another_organisations_product_is_never_named(db, store):
    from app.features.crm.services.mapping_rules import products_off

    draft = _gin_draft(store)
    _turn(store, store.mapping.id, False)
    invoice = db.query(XeroInvoice).filter(XeroInvoice.org_id == store.org_id, XeroInvoice.source == "bize").one()
    assert str(invoice.id) == draft["id"] and products_off(db, invoice)
    from types import SimpleNamespace

    elsewhere = SimpleNamespace(id=invoice.id, org_id=uuid4(), source="bize", date=invoice.date)
    assert products_off(db, elsewhere) == []
