"""Which site a sale ships from (INVOICE-SHIPS-FROM): one site has the stock, take it from there and ask
nothing; several do, a person says which before any stock moves; one-site businesses see no change."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.security.tenant_scope import unscoped
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.credited_sale_answer import CreditedSaleAnswer
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_channel_site import SalesChannelSite
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests.costing_helpers import user_client
from tests.factories import InventoryItemFactory, grant_multi_site
from tests.product_outputs import link_product, output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import GIN as EXCISE_GIN
from tests.test_excise import world as excise_world  # noqa: F401
from tests.test_excise_per_cca import AUG, TODAY, _references, two_ccas  # noqa: F401
from tests.test_sales_bize_invoices import (
    PRODUCT,
    _draft,
    _line,
    xero_calls,  # noqa: F401
)
from tests.test_sales_bize_invoices import db as bize_db  # noqa: F401
from tests.test_sales_bize_invoices import shop as bize_shop  # noqa: F401
from tests.test_sales_channel_sites import DOOR, GIN, shop  # noqa: F401
from tests.test_site_operations import released  # noqa: F401
from tests.test_sites import world as sites_world  # noqa: F401

URL = "/api/crm/matching/sites"


def _hold(shop, main, bond):
    """Set what each site holds."""
    for site_id, held in ((shop.main, main), (shop.bond, bond)):
        shop.db.query(InventoryItem).filter_by(org_id=shop.org_id, site_id=site_id).delete()
        with unscoped():
            InventoryItemFactory(
                org_id=shop.org_id, name=GIN, quantity=str(held), unit="bottles", inventory_type="final_product",
                site_id=site_id, source_output_id=link_product(shop.db, shop.org_id, GIN),
            )  # fmt: skip
    shop.db.commit()


def _match(shop):
    """What matching did. The fixture's sales are older than its stock, which matching also counts (presold)."""
    return {key: count for key, count in shop.match().items() if key != "presold"}


def _answer(client, ref, site_id, key=None):
    return client.post(
        URL, json={"invoice_id": ref, "lines": [{"line_key": key or f"{ref}-1", "site_id": str(site_id)}]}
    )


# ── Xero sales ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("main", "bond", "after"), [(0, 10, (0, 6)), (10, 0, (6, 0))])
def test_stock_in_one_site_only_is_taken_from_there_without_asking(shop, main, bond, after):
    _hold(shop, main, bond)
    shop.sell()
    assert _match(shop) == {"allocated": 1}
    assert shop.left() == after
    assert shop.waiting() == []


def test_stock_in_several_sites_asks_before_any_moves_and_takes_the_answer(shop):
    ref = shop.sell()
    assert _match(shop) == {"site_to_choose": 1}
    assert shop.left() == (10, 10)
    (line,) = shop.waiting()
    assert line["reason"] == "choose_site" and line["suggested_site_id"] == str(shop.main)
    assert [(s["id"], s["available"], s["enough"]) for s in line["sites"]] == [
        (str(shop.main), "10", True), (str(shop.bond), "10", True),
    ]  # fmt: skip
    answer = _answer(shop.admin, ref, shop.bond)
    assert answer.status_code == 200, answer.get_json()
    shop.db.expire_all()
    assert shop.left() == (10, 6) and shop.waiting() == []
    assert _match(shop) == {"already_allocated": 1}, "asked once"
    assert _answer(shop.admin, ref, shop.main).status_code == 409, "somebody answered already"
    log = shop.db.query(AuditLog).filter_by(org_id=shop.org_id, action="sale_sites_confirmed").one()
    assert log.meta_data["sites"] == {f"{ref}-1": str(shop.bond)}


def test_a_waiting_sale_holds_up_no_other_sale_in_the_sync(shop):
    shop.link(DOOR, shop.bond)
    shop.sell()
    shop.sell(DOOR)
    assert _match(shop) == {"site_to_choose": 1, "allocated": 1}
    assert shop.left() == (10, 6)


def test_a_linked_site_that_is_short_asks_and_suggests_the_one_that_has_enough(shop):
    shop.link(DOOR, shop.bond)
    _hold(shop, 10, 3)
    ref = shop.sell(DOOR)
    assert _match(shop) == {"site_to_choose": 1}
    (line,) = shop.waiting()
    assert line["suggested_site_id"] == str(shop.main)
    refused = _answer(shop.admin, ref, shop.bond)
    assert refused.status_code == 400 and "enough stock" in refused.get_json()["error"]
    assert shop.left() == (10, 3)
    assert _answer(shop.admin, ref, shop.main).status_code == 200
    shop.db.expire_all()
    assert shop.left() == (6, 3)


def test_when_only_both_sites_together_have_enough_a_person_splits_the_batches(shop):
    _hold(shop, 3, 2)
    ref = shop.sell()
    assert _match(shop) == {"site_to_choose": 1}
    where = {"invoice_id": ref, "line_key": f"{ref}-1"}
    batches = SalesTraceabilityService(shop.db).lot_candidates(
        shop.org_id, UUID(shop.waiting()[0]["source_output_id"]), **where
    )
    assert [(b["available"], b["site_name"]) for b in batches] == [("3", "Main site"), ("2", "Bond store")]
    picks = [{"inventory_item_id": b["inventory_item_id"], "quantity": q} for b, q in zip(batches, "31", strict=True)]
    saved = shop.admin.post("/api/crm/matching/assign", json={**where, "picks": picks})
    assert saved.status_code == 200, saved.get_json()
    shop.db.expire_all()
    assert shop.left() == (0, 1)


def test_no_site_or_all_of_them_too_short_waits_for_stock_and_asks_nothing(shop):
    _hold(shop, 1, 2)
    shop.sell()
    assert _match(shop) == {"insufficient_stock": 1}
    (line,) = shop.waiting()
    assert (line["reason"], line["available"]) == ("no_stock", "3") and "site_name" not in line
    _hold(shop, 0, 0)
    assert _match(shop) == {"insufficient_stock": 1}
    assert (shop.waiting()[0]["reason"], shop.waiting()[0]["available"]) == ("no_stock", "0")


def test_stock_on_hold_is_not_offered(shop):
    """What can't ship is never asked about: matching skips it already."""
    lot = shop.db.query(InventoryItem).filter_by(org_id=shop.org_id, site_id=shop.bond).one()
    hold = LotHold(org_id=shop.org_id, inventory_item_id=lot.id, reason="Waiting for a lab result")
    shop.db.add(hold)
    shop.db.commit()
    try:
        shop.sell()
        assert _match(shop) == {"allocated": 1}
        assert shop.left() == (6, 10)
    finally:
        shop.db.rollback()
        shop.db.query(LotHold).filter_by(org_id=shop.org_id).delete()
        shop.db.commit()


def test_a_changed_sale_stays_at_the_site_it_shipped_from_and_asks_when_that_runs_short(shop):
    ref = shop.sell()
    shop.match()
    _answer(shop.admin, ref, shop.bond)
    line = shop.db.query(XeroInvoiceLineItem).filter_by(org_id=shop.org_id).one()
    line.quantity = Decimal("9")  # more than the six left there, but not more than it has with its own four back
    shop.db.commit()
    assert _match(shop) == {"allocated": 1}
    assert shop.left() == (10, 1)
    line.quantity = Decimal("12")
    shop.db.commit()
    assert _match(shop) == {"site_to_choose": 1}
    assert shop.left() == (10, 1), "it keeps what it has until somebody says"
    (waiting,) = shop.waiting()
    assert waiting["reason"] == "choose_site" and [s["available"] for s in waiting["sites"]] == ["10", "10"]


def test_a_credited_sale_is_asked_whether_it_went_out_first_then_from_where(shop):
    ref = shop.sell()
    note = XeroCreditNote(
        org_id=shop.org_id, xero_credit_note_id=f"cn-{ref}", xero_tenant_id="t", status="AUTHORISED",
        date=date(2026, 9, 2), total=Decimal(1), allocated_invoice_ids=[ref],
    )  # fmt: skip
    shop.db.add(note)
    shop.db.flush()
    mapping = shop.db.query(ProductMapping).filter_by(org_id=shop.org_id).one()
    shop.db.add(
        XeroCreditNoteLine(
            org_id=shop.org_id, credit_note_id=note.id, line_key="c1", quantity=Decimal(1), units_per_line=1,
            product_mapping_id=mapping.id,
        )
    )  # fmt: skip
    shop.db.commit()
    try:
        assert _match(shop) == {"credited_unanswered": 1}
        assert _answer(shop.admin, ref, shop.bond).status_code == 400
        body = {"invoice_id": ref, "line_key": f"{ref}-1", "went_out": False}
        said = shop.admin.post("/api/crm/matching/credited", json=body)
        assert said.get_json()["summary"] == {"site_to_choose": 1}
        assert _answer(shop.admin, ref, shop.bond).status_code == 200
        shop.db.expire_all()
        assert shop.left() == (10, 7), "three of the four went out"
    finally:
        shop.db.rollback()
        for model in (CreditedSaleAnswer, XeroCreditNoteLine, XeroCreditNote):
            shop.db.query(model).filter_by(org_id=shop.org_id).delete()
        shop.db.commit()


def test_a_void_puts_the_stock_back_where_it_came_from(shop):
    ref = shop.sell()
    shop.match()
    _answer(shop.admin, ref, shop.bond)
    shop.db.query(XeroInvoice).filter_by(org_id=shop.org_id).update({"status": "VOIDED"})
    shop.db.commit()
    assert _match(shop) == {"reversed": 1}
    assert shop.left() == (10, 10) and shop.waiting() == []


def test_with_manual_matching_choosing_a_batch_says_the_site(shop):
    shop.db.add(SalesTraceabilityConfig(org_id=shop.org_id, matching_strategy="manual"))
    shop.db.commit()
    ref = shop.sell()
    shop.match()
    (line,) = shop.waiting()
    assert line["reason"] == "awaiting_assignment" and "sites" not in line
    refused = _answer(shop.admin, ref, shop.bond)
    assert refused.status_code == 400 and "choose the batches" in refused.get_json()["error"]


@pytest.mark.parametrize("off", ["the switch", "the plan"])
def test_without_several_sites_nothing_is_asked(shop, off, monkeypatch):
    if off == "the switch":
        shop.db.query(Organisation).filter_by(id=shop.org_id).update({"multiple_sites_enabled": False})
    else:
        monkeypatch.setattr("app.features.crm.services.ship_from.sites_on", lambda *a: False)
    shop.db.commit()
    shop.sell()
    assert _match(shop) == {"allocated": 1}


# ── Who may answer, and with what ──────────────────────────────────────────────


def test_only_someone_who_can_adjust_stock_in_this_business_answers(shop, flask_app):
    ref = shop.sell()
    shop.match()
    assert _answer(shop.neighbour, ref, shop.bond).status_code == 400
    org = shop.db.get(Organisation, shop.org_id)
    assert (
        _answer(
            user_client(shop.db, flask_app, org, permissions=["sales.view", "sales.record"]), ref, shop.bond
        ).status_code
        == 403
    )
    with unscoped():
        foreign = shop.db.query(Site.id).filter(Site.org_id != shop.org_id).first()
    for site_id in (uuid4(), *(foreign or ())):
        refused = _answer(shop.admin, ref, site_id)
        assert refused.status_code == 400 and "in use" in refused.get_json()["error"]
    assert _answer(shop.admin, ref, shop.bond, key="other-line").status_code == 400
    shop.db.expire_all()
    assert shop.left() == (10, 10)


# ── Invoices made in biz-e ─────────────────────────────────────────────────────


@pytest.fixture
def two_sites(bize_shop, bize_db):
    """The biz-e shop with its first batch (5) at the main site and its second (20) at a bond store."""
    db, org = bize_db, bize_shop.org
    grant_multi_site(db, org.id)
    assert bize_shop.client.put("/api/core/sites/settings", json={"enabled": True}).status_code == 200
    with unscoped():
        main = db.query(Site).filter_by(org_id=org.id, is_default=True).one()
        bond = Site(org_id=org.id, name="Bond store", kind="storage")
        db.add(bond)
        db.flush()
        db.query(InventoryItem).filter_by(org_id=org.id).delete()
        db.commit()
        repo = InventoryRepository(db)
        lots = [
            repo.create_inventory_item(
                org.id, name=PRODUCT, quantity=qty, unit="units", inventory_type="final_product", site_id=site.id,
                source_output_id=bize_shop.mapping.biz_e_source_output_id,
            ).id
            for site, qty in ((main, "5"), (bond, "20"))
        ]  # fmt: skip
        db.commit()

    def left():
        db.expire_all()
        return tuple(int(db.get(InventoryItem, lot).quantity) for lot in lots)

    yield SimpleNamespace(shop=bize_shop, db=db, main=str(main.id), bond=str(bond.id), left=left)


def _approve(shop, invoice, **body):
    response = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve", json=body)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_a_biz_e_draft_says_what_to_ask_and_approving_takes_the_answer(two_sites):
    shop = two_sites.shop
    invoice = _draft(shop, lines=[_line(shop, quantity=3), _line(shop, quantity=7)])
    three, seven = shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]["sites_to_choose"]
    assert (three["units"], three["suggested_site_id"]) == ("3", two_sites.main)
    assert (seven["units"], seven["suggested_site_id"]) == ("7", two_sites.bond), "the main site has only five"
    chosen = {three["line_key"]: two_sites.bond, seven["line_key"]: two_sites.bond}
    done = _approve(shop, invoice, ship_from=chosen)
    assert done["matching"] == {"allocated": 2} and done["invoice"]["sites_to_choose"] == []
    assert two_sites.left() == (5, 10)


def test_a_biz_e_line_left_unanswered_waits_and_the_invoice_is_still_approved(two_sites):
    shop = two_sites.shop
    done = _approve(shop, _draft(shop))
    assert done["matching"] == {"site_to_choose": 1} and done["invoice"]["status"] == "AUTHORISED"
    assert two_sites.left() == (5, 20)
    (line,) = SalesTraceabilityService(two_sites.db).review_queue(shop.org_id)["unmatched"]
    assert line["reason"] == "choose_site"


def test_a_bad_site_answer_approves_nothing(two_sites):
    shop = two_sites.shop
    url = f"/api/crm/invoices/{_draft(shop)['id']}"
    for bad in ([], {"x": "not-a-site"}):
        assert shop.client.post(f"{url}/approve", json={"ship_from": bad}).status_code == 400
    assert shop.client.get(url).get_json()["invoice"]["status"] == "DRAFT"


def test_editing_an_approved_biz_e_invoice_stays_at_its_site(two_sites):
    shop = two_sites.shop
    invoice = _draft(shop)
    (ask,) = shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]["sites_to_choose"]
    line = _approve(shop, invoice, ship_from={ask["line_key"]: two_sites.bond})["invoice"]["line_items"][0]
    assert two_sites.left() == (5, 17)
    body = {"line_items": [_line(shop, quantity=4, id=line["id"])]}
    edited = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json=body)
    assert edited.status_code == 200 and edited.get_json()["matching"] == {"allocated": 1}, edited.get_json()
    assert two_sites.left() == (5, 16)


def test_a_one_site_business_is_asked_nothing(bize_shop):
    invoice = _draft(bize_shop)
    assert invoice["sites_to_choose"] == []
    assert _approve(bize_shop, invoice)["matching"] == {"allocated": 1}


# ── Excise ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def world(request):
    """``two_ccas`` builds on the excise tests' world; ``released`` on the sites tests'."""
    wants_excise = "two_ccas" in request.fixturenames
    return request.getfixturevalue("excise_world" if wants_excise else "sites_world")


def test_the_sale_is_on_the_entry_of_the_licence_the_stock_left(two_ccas):
    db, org = two_ccas["db"], two_ccas["org"]
    bond = db.query(Site).filter_by(org_id=org.id, name="Bond store").one()
    output = output_for(db, org.id, EXCISE_GIN)
    db.add(
        ProductMapping(
            org_id=org.id, biz_e_product_name=EXCISE_GIN, biz_e_source_output_id=output,
            xero_description_pattern="Gin", match_type="exact",
        )
    )  # fmt: skip
    invoice = XeroInvoice(
        org_id=org.id, xero_invoice_id="asked", xero_tenant_id="t", invoice_type="ACCREC", status="AUTHORISED",
        invoice_number="INV-ASKED", date=date(2026, 8, 20),
    )  # fmt: skip
    db.add(invoice)
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org.id, invoice_id=invoice.id, xero_line_item_id="l1", description="Gin", quantity=Decimal(4)
        )
    )
    db.commit()
    try:
        service = SalesTraceabilityService(db)

        def entries():
            return [
                _references(excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=two_ccas[licence].id))
                for licence in ("lma", "oss")
            ]

        assert service._reconcile_invoice(org.id, invoice) == {"site_to_choose": 1}
        assert not any("INV-ASKED" in entry for entry in entries())
        service.confirm_sites(org.id, "asked", {"l1": bond.id})
        db.commit()
        main_entry, bond_entry = entries()
        assert "INV-ASKED" in bond_entry and "INV-ASKED" not in main_entry
    finally:
        db.rollback()
        for model in (SalesFifoAllocation, SalesChannelSite, ProductMapping):
            db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
        db.commit()
