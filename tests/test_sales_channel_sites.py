"""Which site a sale ships from: its Xero tracking option linked to a site (plan 7.1f, S2S-SITES-PER-SITE)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.security.tenant_scope import unscoped
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_channel_site import SalesChannelSite
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import ship_from
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.crm.services.xero_sync_service import _tracking_entry
from tests.factories import InventoryItemFactory
from tests.product_outputs import link_product
from tests.sale_alerts import sale_alerts
from tests.test_site_operations import released  # noqa: F401
from tests.test_sites import flask_app, world  # noqa: F401

GIN = "House Gin"
DOOR, ONLINE, SOUTH = "opt-door", "opt-online", "opt-south"
URL = "/api/crm/channel-sites"


@pytest.fixture
def shop(released, db):
    """Ten gins at the main site and ten at the bond store, and a way to sell some through a Xero tracking option."""
    org, admin, _other, neighbour, default, additional = released
    main, bond = UUID(default["id"]), UUID(additional["id"])
    with unscoped():
        for site_id in (main, bond):
            InventoryItemFactory(
                org_id=org.id, name=GIN, quantity="10", unit="bottles", inventory_type="final_product", site_id=site_id
            )
        db.add(
            ProductMapping(
                org_id=org.id,
                biz_e_product_name=GIN,
                biz_e_source_output_id=link_product(db, org.id, GIN),
                xero_description_pattern=GIN,
                match_type="exact",
            )
        )
        db.commit()

        def sell(*options, quantity="4", tracking=None):
            ref = f"inv-{uuid4().hex[:8]}"
            invoice = XeroInvoice(
                org_id=org.id,
                xero_invoice_id=ref,
                xero_tenant_id="tenant",
                invoice_type="ACCREC",
                status="AUTHORISED",
                date=date(2026, 9, 1),
            )
            db.add(invoice)
            db.flush()
            entries = [{"name": "Channel", "option": o, "category_id": "cat", "option_id": o} for o in options]
            db.add(
                XeroInvoiceLineItem(
                    org_id=org.id,
                    invoice_id=invoice.id,
                    xero_line_item_id=f"{ref}-1",
                    description=GIN,
                    quantity=Decimal(quantity),
                    tracking=tracking if tracking is not None else (entries or None),
                )
            )
            db.commit()
            return ref

        def link(option, site_id):
            db.add(
                SalesChannelSite(
                    org_id=org.id,
                    tracking_option_id=option,
                    category_name="Channel",
                    option_name=option,
                    site_id=site_id,
                )
            )
            db.commit()

        def match():
            summary = SalesTraceabilityService(db).reconcile_org(org.id)
            db.commit()
            db.expire_all()
            return summary

        def left():
            rows = db.query(InventoryItem.site_id, InventoryItem.quantity).filter(InventoryItem.org_id == org.id)
            stock = dict(rows.all())
            return int(stock[main]), int(stock[bond])

        def waiting():
            return SalesTraceabilityService(db).review_queue(org.id)["unmatched"]

        yield SimpleNamespace(
            org_id=org.id, admin=admin, neighbour=neighbour, main=main, bond=bond, db=db, sell=sell, link=link,
            match=match, left=left, waiting=waiting,
        )  # fmt: skip
        db.rollback()
        for model in (SalesFifoAllocation, SalesChannelSite, XeroInvoiceLineItem, XeroInvoice, ProductMapping):
            db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
        db.commit()


# ── Matching ───────────────────────────────────────────────────────────────────


def test_a_linked_channel_takes_its_own_sites_stock_and_the_rest_ask(shop):
    shop.link(DOOR, shop.bond)
    shop.link(ONLINE, shop.main)
    shop.sell(DOOR)
    shop.sell(ONLINE, quantity="1")
    shop.sell(quantity="2")
    summary = shop.match()
    assert (summary["allocated"], summary["site_to_choose"]) == (2, 1)
    assert shop.left() == (9, 6)
    assert shop.match()["already_allocated"] == 2


def test_a_linked_channel_waits_for_its_site_and_never_takes_the_main_sites_stock(shop):
    shop.link(DOOR, shop.bond)
    shop.sell(DOOR, quantity="11")
    assert shop.match()["site_to_choose"] == 1
    assert shop.left() == (10, 10)
    (line,) = shop.waiting()
    # Only both sites together cover it, so a person chooses the batches.
    assert (line["reason"], line["available"]) == ("choose_site", "20")
    assert "suggested_site_id" not in line
    shop.sell(DOOR, quantity="21")
    assert shop.match()["insufficient_stock"] == 1
    short = shop.waiting()[-1]
    assert (short["reason"], short["available"], short["site_name"]) == ("no_stock", "10", "Bond store")


def test_changing_a_link_leaves_stock_already_taken_where_it_was(shop):
    shop.link(DOOR, shop.bond)
    shop.sell(DOOR)
    shop.match()
    shop.db.query(SalesChannelSite).filter_by(org_id=shop.org_id).delete()
    shop.db.commit()
    assert shop.match()["already_allocated"] == 1
    assert shop.left() == (10, 6)


@pytest.mark.parametrize(
    ("used", "why"),
    [
        ([{"name": "Channel", "option": "Cellar door"}], "Sync with Xero"),  # stored before the ids were
        ([{"option_id": DOOR, "name": "Channel"}, {"option_id": SOUTH, "name": "Region"}], "different sites"),
    ],
)
def test_a_sale_whose_site_is_unclear_waits_and_says_why(shop, used, why):
    shop.link(DOOR, shop.bond)
    shop.link(SOUTH, shop.main)
    ref = shop.sell(tracking=used)
    assert shop.match()["site_unclear"] == 1
    assert shop.left() == (10, 10)
    (line,) = shop.waiting()
    assert line["reason"] == "site_unclear" and why in line["message"]
    with pytest.raises(ship_from.ShipFromError, match=why):
        SalesTraceabilityService(shop.db).lot_candidates(
            shop.org_id, UUID(line["source_output_id"]), invoice_id=ref, line_key=f"{ref}-1"
        )


def test_old_sales_without_ids_are_asked_about_like_any_other_until_something_is_linked(shop):
    shop.sell(tracking=[{"name": "Channel", "option": "Cellar door"}])
    assert shop.match()["site_to_choose"] == 1
    shop.link(DOOR, shop.bond)
    assert shop.match()["site_unclear"] == 1
    assert shop.left() == (10, 10)


def test_a_site_no_longer_in_use_holds_its_sales(shop):
    shop.link(DOOR, shop.bond)
    shop.db.query(Site).filter_by(id=shop.bond).update({"is_active": False})
    shop.db.commit()
    shop.sell(DOOR)
    assert shop.match()["site_unclear"] == 1
    assert "isn't in use" in shop.waiting()[0]["message"]
    assert shop.left() == (10, 10)


def test_choosing_a_batch_by_hand_offers_and_takes_the_channels_site(shop):
    shop.db.add(SalesTraceabilityConfig(org_id=shop.org_id, matching_strategy="manual"))
    shop.db.commit()
    shop.link(DOOR, shop.bond)
    ref = shop.sell(DOOR)
    service = SalesTraceabilityService(shop.db)
    (line,) = service.review_queue(shop.org_id)["to_assign"]
    where = {"invoice_id": ref, "line_key": line["line_key"]}
    (batch,) = service.lot_candidates(shop.org_id, UUID(line["source_output_id"]), **where)
    service.assign_line(shop.org_id, *where.values(), [{**batch, "quantity": "4"}])
    shop.db.commit()
    shop.db.expire_all()
    assert shop.left() == (10, 6)


def test_the_sync_keeps_xeros_ids_for_the_option():
    used = SimpleNamespace(name="Channel", option="Cellar door", tracking_category_id="c1", tracking_option_id="o1")
    assert _tracking_entry(used) == {
        "name": "Channel", "option": "Cellar door", "category_id": "c1", "option_id": "o1"
    }  # fmt: skip
    assert _tracking_entry(SimpleNamespace(name="Channel", option="Trade")) == {"name": "Channel", "option": "Trade"}


# ── Setting the links ──────────────────────────────────────────────────────────


def _put(client, *pairs):
    return client.put(URL, json={"channels": [{"option_id": o, "site_id": s and str(s)} for o, s in pairs]})


def test_an_option_on_a_sale_can_be_linked_and_unlinked(shop):
    shop.sell(DOOR)
    shop.sell(tracking=[{"name": "Channel", "option": "Old, no id"}])
    shown = shop.admin.get(URL).get_json()
    assert shown["enabled"] is True and len(shown["sites"]) == 2
    assert shown["channels"] == [{"option_id": DOOR, "category": "Channel", "option": DOOR, "site_id": None}]

    saved = _put(shop.admin, (DOOR, shop.bond))
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["channels"][0]["site_id"] == str(shop.bond)
    assert shop.match()["allocated"] == 1  # the sale with no id waits, as a link now exists
    assert shop.left() == (10, 6)
    log = shop.db.query(AuditLog).filter_by(org_id=shop.org_id, action="sales_channel_sites_changed").one()
    assert log.meta_data["changes"][0]["to_site_id"] == str(shop.bond)

    assert _put(shop.admin, (DOOR, None)).get_json()["channels"][0]["site_id"] is None


def test_notifications_follow_a_saved_link(shop):
    """Saving a link moves no stock and writes no event, but changes why a waiting sale waits."""
    shop.db.get(Organisation, shop.org_id).go_live_date = date(2026, 8, 1)
    shop.db.commit()
    shop.sell(DOOR, SOUTH)  # two channels on one line, and both sites hold the gin
    ((_title, before),) = sale_alerts(shop.admin)
    assert before == "More than one site has stock. Choose which site it ships from."

    assert _put(shop.admin, (DOOR, shop.main), (SOUTH, shop.bond)).status_code == 200
    ((_title, after),) = sale_alerts(shop.admin)
    assert after == "Site needed. Check which site its sales channel ships from."


def test_a_link_shows_the_name_xero_uses_now(shop):
    shop.link(DOOR, shop.bond)
    shop.sell(tracking=[{"name": "Channel", "option": "Tasting room", "option_id": DOOR}])
    (channel,) = shop.admin.get(URL).get_json()["channels"]
    assert (channel["option"], channel["site_id"]) == ("Tasting room", str(shop.bond))


def test_bad_links_are_refused_and_nothing_is_saved(shop):
    shop.sell(DOOR)
    shop.sell(ONLINE)
    for pairs in (
        [(DOOR, shop.bond), ("never-seen", shop.bond)],
        [(DOOR, shop.bond), (ONLINE, uuid4())],
    ):
        assert _put(shop.admin, *pairs).status_code == 400
    assert shop.admin.put(URL, json={"channels": []}).status_code == 400
    assert shop.db.query(SalesChannelSite).filter_by(org_id=shop.org_id).count() == 0


def test_another_business_never_sees_or_links_these(shop):
    from tests.test_sites import _enable

    shop.sell(DOOR)
    _enable(shop.neighbour)
    assert shop.neighbour.get(URL).get_json()["channels"] == []
    assert _put(shop.neighbour, (DOOR, shop.bond)).status_code == 400


def test_with_one_site_there_is_nothing_to_link(world):
    _org, admin, _other, _neighbour = world
    assert admin.get(URL).get_json() == {"enabled": False, "sites": [], "channels": []}
    assert _put(admin, (DOOR, None)).status_code == 400
    assert "ship-from" not in admin.get("/crm/configuration").text
