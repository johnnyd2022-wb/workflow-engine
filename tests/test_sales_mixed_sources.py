"""One period, both sources, every page that adds sales up (SALES-NX-REPORTS)."""

from __future__ import annotations

import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.core.db import engine
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.features.compliant.modules.nz_alcohol import excise
from app.features.costing import margins
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import sales_returns
from app.features.crm.services.sales_returns import returned_on_copies
from app.features.recalls.service import scope_for
from tests import test_sales_xero_connect as connect
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.org_purge import purge_orgs
from tests.sales_xero_helpers import ScriptedXero, remote_contact, sync
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_data_export import _download, _rows
from tests.test_sales_bize_invoices import _draft, _line
from tests.test_sales_overlaps import _approve, _credit_in_biz_e, _decide, _pairs, _remote_credit, _return_one, _stock
from tests.test_xero_void_return_concurrency import _until_blocked_or_done

db = connect.db
shop = connect.shop
xero_calls = connect.xero_calls
xero = connect.xero
sold = connect.sold
_leave_nothing = connect._leave_nothing


@pytest.fixture
def mixed(db, shop, xero, monkeypatch):
    for feature in ("compliant", "costing", "crm"):
        FeatureSubscriptionRepository(db).grant(shop.org_id, feature)
    db.commit()
    enabled = {"enabled": True, "settings": {"alcohol_product_types": ["spirits"]}}
    assert shop.client.put("/api/compliant/profile", json=enabled).status_code == 200
    old = (sales_today() - timedelta(days=5)).isoformat()
    # In biz-e: 3 (with a credit of 1), and 5 more.
    both = _approve(shop, _draft(shop, invoice_date=old)["id"])
    _credit_in_biz_e(shop, both["id"])
    _approve(shop, _draft(shop, [_line(shop, quantity=5)], invoice_date=old)["id"])
    # In the first Xero organisation: the 3 and their credit again, and 2 (with a credit of 1) to Harbour Bar.
    corner, harbour = remote_contact("Corner Store"), remote_contact("Harbour Bar", email_address="bar@example.test")
    xero.contacts += [corner, harbour]
    copy = connect._sale(xero, 3, 5, "INV-1")
    bar_sale = connect._sale(SimpleNamespace(contacts=[harbour], invoices=xero.invoices), 2, 4, "INV-2")
    xero.credit_notes += [_remote_credit(corner, copy), _remote_credit(harbour, bar_sale)]
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    line = db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id, xero_invoice_id=bar_sale.invoice_id).first()
    _return_one(db, shop, allocation_id=line.id)
    db.commit()
    # Moved to a second one, which has a copy of Harbour Bar's sale, and 4 more since.
    second = ScriptedXero(name="Second Books")
    bar = remote_contact("Harbour Bar", email_address="bar@example.test")
    second.contacts.append(bar)
    connect._sale(second, 2, 4, "INV-2")
    connect._sale(second, 4, 1, "INV-3")
    connect._move(shop, db, second, monkeypatch, counts_from=(sales_today() - timedelta(days=2)).isoformat())
    new, was = (
        db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=c.contact_id).one().id
        for c in (bar, harbour)
    )
    resp = shop.client.post(f"/api/crm/customers/{was}/xero-link", json={"xero_customer_id": str(new)})
    assert resp.status_code == 200, resp.get_json()
    return SimpleNamespace(harbour=was, corner=shop.contact.id, first=xero, second=second)


def _get(shop, path, **query):
    resp = shop.client.get(path, query_string=query)
    assert resp.status_code == 200, (path, resp.get_json())
    return resp.get_json()


def _units(rows, key="total_qty"):
    return sum(float(row[key]) for row in rows)


def _pages(db, shop, mixed):
    """What each page says for the same days: {page: (revenue ex GST, units sold)}."""
    window = {"start_date": (sales_today() - timedelta(days=5)).isoformat(), "end_date": sales_today().isoformat()}
    months = {"from": window["start_date"][:7], "to": window["end_date"][:7]}

    def ranking(entity):
        return _get(shop, "/api/crm/analytics/rankings", entity=entity, **window)

    overview = _get(shop, "/api/crm/overview")
    customers, products, both = (ranking(e) for e in ("customers", "products", "customers_by_product"))
    stores = _get(shop, "/api/crm/analytics/product-sales-by-store", **window)
    contacts = [_get(shop, f"/api/crm/customers/{c}/analytics", **window) for c in (mixed.corner, mixed.harbour)]
    margin_rows = _get(shop, "/api/core/costing/margins", **months)["rows"]
    lines = [line for row in margin_rows for line in row["lines"]]
    excise = [
        row
        for month in sorted(set(months.values()))
        for row in _get(shop, "/api/crm/excise", month=month)["report"]["rows"]
    ]
    recalled = {}
    for lot in shop.lots:
        for customer in scope_for(db, shop.org_id, lot.id)[1]:
            for invoice in customer["invoices"]:
                recalled.setdefault(customer["customer_name"], set()).add(invoice)
            recalled["units"] = recalled.get("units", 0) + float(customer["quantity"])
    pages = {
        "overview": (
            overview["product_sales_summary"]["total_revenue"],
            overview["product_sales_summary"]["total_qty"],
        ),
        "overview months": (sum(float(m["total"]) for m in overview["monthly_trend"]), None),
        "overview customers": (_units(overview["top_customers"], "total"), None),
        "overview products": (_units(overview["top_products"], "total_revenue"), _units(overview["top_products"])),
        "monthly sales": (
            sum(float(m["total"]) for m in _get(shop, "/api/crm/analytics/monthly-sales")["monthly_sales"]),
            None,
        ),
        "customers": (_units(customers["rankings"], "total"), None),
        "products": (_units(products["rankings"], "total_revenue"), _units(products["rankings"])),
        "customers by product": (_units(both["rankings"], "total_revenue"), _units(both["rankings"])),
        "by store": (_units(stores["customers"], "line_revenue"), _units(stores["customers"], "total_units")),
        "customer pages": (
            sum(c["total_revenue"] for c in contacts),
            sum(_units(c["top_products"]) for c in contacts),
        ),
        # Margins list the credits as lines of their own, and take their units off too.
        "margins": (
            _units(margin_rows, "revenue"),
            sum(float(line["units"]) for line in lines if not line.get("credit_note")),
        ),
        "excise": (None, _units(excise, "units")),
        "recall": (None, recalled.pop("units")),
    }
    return pages, recalled


REVENUE, UNITS = 120.0, 14.0  # 30 + 50 + 20 + 40, less a credit of 10 on each side; 3 + 5 + 2 + 4


def _agree(pages, revenue=REVENUE, units=UNITS):
    wrong = {
        page: (money, sold)
        for page, (money, sold) in pages.items()
        if (money is not None and round(money, 2) != revenue) or (sold is not None and sold != units)
    }
    assert wrong == {}


def test_every_page_gives_the_same_totals(db, shop, mixed):
    pages, recalled = _pages(db, shop, mixed)
    _agree(pages)
    assert recalled == {"Corner Store": {"BZ-0001", "BZ-0002"}, "Harbour Bar": {"INV-2", "INV-3"}}
    assert _stock(db, shop) == 12, "25, less 14, and 1 back"
    overview = _get(shop, "/api/crm/overview")
    # 23 left on BZ-0001 after its credit, then 57.50, 23 and 46.
    assert (overview["outstanding_receivables"], overview["outstanding_invoice_count"]) == (149.5, 4)
    assert overview["authorised_customer_count"] == 2
    pending = _get(shop, "/api/crm/returns/pending")["items"]
    assert sorted(i["contact"] for i in pending) == ["Corner Store", "Harbour Bar"], "a held credit asks for nothing"
    removed = excise._removals(db, shop.org_id, sales_today() - timedelta(days=5), sales_today() + timedelta(days=1))
    assert sum(r.quantity for r in removed if r.kind == "sale") == 14


def test_syncing_again_and_matching_again_change_no_total(db, shop, mixed):
    for full in (True, False):
        sync(db, shop.org_id, full=full)
        assert shop.client.post("/api/crm/matching/run").status_code == 200
        _agree(_pages(db, shop, mixed)[0])
        assert _stock(db, shop) == 12


def test_a_decision_changes_every_page_alike(db, shop, mixed):
    pairs = {p["kind"]: p["id"] for p in _pairs(shop)["items"]}
    assert _decide(shop, pairs["invoice"], True).status_code == 200
    assert _decide(shop, pairs["credit_note"], True).status_code == 200
    _agree(_pages(db, shop, mixed)[0])
    assert _stock(db, shop) == 12
    # Two sales after all: another 30 and 3 units, and a credit of 10.
    assert _decide(shop, pairs["credit_note"], False).status_code == 200
    assert _decide(shop, pairs["invoice"], False).status_code == 200
    # INV-1 took no stock while it was held and has a unit credited, so it waits to be told whether that went out.
    (waiting,) = [r for r in _get(shop, "/api/crm/matching")["unmatched"] if r["reason"] == "credited"]
    assert (waiting["invoice_number"], waiting["quantity"], waiting["credited"]) == ("INV-1", "3", "1")
    assert _stock(db, shop) == 12
    answer = {"invoice_id": waiting["invoice_id"], "line_key": waiting["line_key"], "went_out": True}
    assert shop.client.post("/api/crm/matching/credited", json=answer).status_code == 200
    third = db.query(XeroInvoice).filter_by(org_id=shop.org_id, invoice_number="INV-1").one().contact_id
    pages, _recalled = _pages(db, shop, mixed)
    own = _get(shop, f"/api/crm/customers/{third}/analytics")  # the Xero customer nobody has linked yet
    money, sold = pages["customer pages"]
    pages["customer pages"] = (money + own["total_revenue"], sold + _units(own["top_products"]))
    _agree(pages, REVENUE + 20, UNITS + 3)
    assert _stock(db, shop) == 9


def test_the_records_download_says_which_sales_not_to_add_up(db, shop, mixed):
    zf = _download(shop.client)
    rows = _rows(zf, "tables/xero_invoices.csv")
    assert len(rows) == 6, "a held sale stays in the records"
    assert {r["invoice_number"] for r in rows if r["overlap"]} == {"INV-1", "INV-2"}
    counted = sum(float(r["total"]) for r in rows if not r["overlap"])
    credits = sum(float(r["total"]) for r in _rows(zf, "tables/xero_credit_notes.csv") if not r["overlap"])
    assert round(counted - credits, 2) == 138, "120 and GST, as on the pages"
    assert "A row with anything in 'overlap' is kept but not counted" in zf.read("README.txt").decode()


def test_another_organisation_sees_none_of_it(db, shop, mixed):
    other = OrganisationFactory()
    db.commit()
    other_id = other.id
    try:
        for feature in ("compliant", "costing", "crm"):
            FeatureSubscriptionRepository(db).grant(other_id, feature)
        db.commit()
        client = user_client(db, shop.app, other)
        them = SimpleNamespace(client=client)
        overview = _get(them, "/api/crm/overview")
        assert overview["product_sales_summary"] == {"total_qty": 0.0, "total_revenue": 0.0, "invoiced_inc_gst": 0.0}
        assert (overview["outstanding_receivables"], overview["authorised_customer_count"]) == (0, 0)
        assert _get(them, "/api/crm/analytics/monthly-sales")["monthly_sales"] == []
        assert _get(them, "/api/core/costing/margins")["rows"] == []
        assert _get(them, "/api/crm/returns/pending")["items"] == []
        theirs = _get(them, f"/api/crm/customers/{mixed.harbour}/analytics")
        assert (theirs["total_revenue"], theirs["total_invoices"], theirs["top_products"]) == (0, 0, [])
        assert scope_for(db, other_id, shop.lots[0].id)[1] == []
        # Their credits don't reach across either: no copy, so nothing is covered.
        assert returned_on_copies(db, other_id) == {}
    finally:
        db.rollback()
        purge_orgs(db, [other_id])
        db.commit()


# --- one credit in both systems, one bottle back -------------------------------------------------


BACK = {"condition": "resaleable", "quantity": "1", "received_on": sales_today().isoformat()}


def _back(shop, line_id, **over):
    return shop.client.post("/api/crm/returns", json={**BACK, "credit_note_line_id": str(line_id), **over})


def _credit_lines(db, shop):
    """{"xero": line id, "bize": line id} of the two credits."""
    db.expire_all()
    rows = db.query(XeroCreditNoteLine.id, XeroCreditNote.source).join(
        XeroCreditNote, XeroCreditNote.id == XeroCreditNoteLine.credit_note_id
    )
    return {source: line_id for line_id, source in rows.filter(XeroCreditNote.org_id == shop.org_id)}


@pytest.fixture
def credited(db, shop, xero, sold):
    """3 sold in biz-e and again in Xero, where one of them was credited."""
    corner = remote_contact("Corner Store")
    xero.contacts.append(corner)
    xero.credit_notes.append(_remote_credit(corner, connect._sale(xero, 3, 0, "INV-1")))
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _stock(db, shop) == 22
    return sold


@pytest.mark.parametrize("first", ["xero", "bize"])
def test_goods_back_on_one_copy_of_a_credit_are_not_put_back_again(db, shop, credited, first):
    """The Xero credit's bottle came back. The same credit, then written in biz-e, isn't a second bottle."""
    if first == "xero":
        assert _back(shop, _credit_lines(db, shop)["xero"]).status_code == 201
        _credit_in_biz_e(shop, credited["id"])
    else:
        _credit_in_biz_e(shop, credited["id"])
        assert _back(shop, _credit_lines(db, shop)["bize"]).status_code == 201
    lines = _credit_lines(db, shop)
    second = lines["bize" if first == "xero" else "xero"]
    assert _get(shop, "/api/crm/returns/pending")["items"] == []
    refused = _back(shop, second)
    other = "Xero" if first == "xero" else "biz-e"
    assert (refused.status_code, refused.get_json()["error"]) == (
        400,
        f"1 already came back on the matching {other} credit, so no more can be returned here. If they are two "
        "separate credits, say so in Sales in both Xero and biz-e, then record this return.",
    )
    assert _stock(db, shop) == 23
    today = sales_today()
    (credit,) = margins._credits(db, shop.org_id, today, today + timedelta(days=1))
    assert (credit["units"], credit["returned_units"]) == (1, 1), "its cost comes off the margin too"

    # Two credits after all: the other one's bottle is still to come.
    pair = next(p for p in _pairs(shop)["items"] if p["kind"] == "credit_note")
    assert _decide(shop, pair["id"], False).status_code == 200
    (item,) = _get(shop, "/api/crm/returns/pending")["items"]
    assert (item["line_id"], item["returned"]) == (str(second), "0")
    assert _back(shop, second).status_code == 201
    assert _stock(db, shop) == 24


@pytest.fixture
def written_off(db, shop, credited):
    """``credited``, clearing the write-off a destroyed return leaves, which the shop's own purge doesn't expect."""
    from app.core.db.models.inventory_movement import InventoryMovement
    from app.core.db.models.inventory_wastage import InventoryWastage
    from app.features.crm.models.sales_return import SalesReturn

    yield credited
    db.rollback()
    for model in (SalesReturn, InventoryMovement, InventoryWastage):
        db.query(model).filter(model.org_id == shop.org_id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize("first", ["xero", "bize"])
def test_a_bottle_destroyed_on_one_copy_of_a_credit_keeps_its_cost(db, shop, written_off, first):
    """Whichever copy the return was recorded on, the credit that counts knows the bottle is gone."""
    if first == "xero":
        assert _back(shop, _credit_lines(db, shop)["xero"], condition="destroyed").status_code == 201
        _credit_in_biz_e(shop, written_off["id"])
    else:
        _credit_in_biz_e(shop, written_off["id"])
        assert _back(shop, _credit_lines(db, shop)["bize"], condition="destroyed").status_code == 201
    assert _get(shop, "/api/crm/returns/pending")["items"] == [], "it is answered on both copies"
    today = sales_today()
    (credit,) = margins._credits(db, shop.org_id, today, today + timedelta(days=1))
    assert (credit["units"], credit["returned_units"], credit["destroyed_units"]) == (1, 0, 1)


def test_both_copies_returned_at_once_put_one_bottle_back(db, shop, credited):
    _credit_in_biz_e(shop, credited["id"])
    lines = _credit_lines(db, shop)
    db.rollback()
    result = {}

    def other_copy():
        with shop.app.app_context():
            result["resp"] = _back(shop, lines["bize"])

    worker = threading.Thread(target=other_copy)
    with Session(engine) as session:
        sales_returns.record_return(
            session,
            shop.org_id,
            None,
            condition="resaleable",
            quantity="1",
            received_on=sales_today(),
            credit_note_line_id=lines["xero"],
        )
        worker.start()
        _until_blocked_or_done(worker)
        session.commit()
    worker.join(15)
    assert not worker.is_alive() and result["resp"].status_code == 400, result
    assert _stock(db, shop) == 23
