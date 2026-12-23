"""Regressions from the !845 cross-review (Codex, 2026-12-15): each test is the reviewer's repro.

1. A void or a stock-changing edit never puts back stock a customer return already put back.
2. Manual batch assignment only takes stock for an active sale, under the org's sync lock.
3. A Biz-E line with no product is revenue only: never matched to stock or a product by its text.
4. An Idempotency-Key replays only for the same invoice (or customer) it was first used on.
5. An org that disconnected Xero issues invoices in Biz-E.
7. A line or invoice too large to store is a 400 that names it, not a database error.
Then the re-review (1b, 2b) at the end of the file.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import bize_invoices, sales_returns
from tests import test_sales_bize_invoices as invoices
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _allocations, _draft, _line, _stock

D = Decimal
db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls


def _approve(shop, invoice_id, **headers):
    resp = shop.client.post(f"/api/crm/invoices/{invoice_id}/approve", headers=headers or None)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["invoice"]


def _return_one(db, shop, invoice):
    """A customer brings one unit of the invoice's first line back, resaleable, into its own batch."""
    allocation = (
        db.query(SalesFifoAllocation)
        .filter(
            SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"]
        )
        .order_by(SalesFifoAllocation.created_at.asc())
        .first()
    )
    sales_returns.record_return(
        db,
        shop.org_id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=date.today(),
        allocation_id=allocation.id,
    )
    db.commit()


# --- 1. returns -----------------------------------------------------------------------------------


def test_voiding_a_sale_with_a_customer_return_is_refused_and_puts_nothing_back_twice(db, shop):
    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=3)])["id"])
    assert _stock(db, shop) == [D("2"), D("20")]
    _return_one(db, shop, invoice)
    assert _stock(db, shop) == [D("3"), D("20")]
    allocations = _allocations(db, shop.org_id)

    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/void")

    assert resp.status_code == 409, resp.get_json()
    assert "return" in resp.get_json()["error"]
    assert _stock(db, shop) == [D("3"), D("20")], "the returned unit is back once, not twice"
    assert _allocations(db, shop.org_id) == allocations, "the return keeps the sale line it came from"
    db.expire_all()
    assert db.get(XeroInvoice, UUID(invoice["id"])).status == "AUTHORISED"


def test_an_edit_cannot_rematch_a_line_with_a_customer_return_but_other_lines_still_change(db, shop):
    invoice = _approve(
        shop, _draft(shop, lines=[_line(shop, quantity=3), _line(shop, quantity=1, description="Gift")])["id"]
    )
    assert _stock(db, shop) == [D("1"), D("20")]
    _return_one(db, shop, invoice)
    assert _stock(db, shop) == [D("2"), D("20")]
    returned, other = invoice["line_items"]

    def patch(lines):
        return shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": lines})

    keep_returned = {"id": returned["id"], **_line(shop, quantity=3)}
    for lines in (
        [{"id": returned["id"], **_line(shop, quantity=2)}, {"id": other["id"], **_line(shop, quantity=1)}],
        [{"id": other["id"], **_line(shop, quantity=1)}],  # removing it
    ):
        resp = patch(lines)
        assert resp.status_code == 409, resp.get_json()
        assert _stock(db, shop) == [D("2"), D("20")], "nothing put back on top of the return"
    resp = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"invoice_date": "2020-01-01"})
    assert resp.status_code == 409, "a new date can re-match every line"

    resp = patch([keep_returned, {"id": other["id"], **_line(shop, quantity=2)}])
    assert resp.status_code == 200, resp.get_json()
    assert _stock(db, shop) == [D("1"), D("20")], "the line without a return took one more"


# --- 2. manual assignment -------------------------------------------------------------------------


def _assign(shop, invoice, lot, quantity=3):
    return shop.client.post(
        "/api/crm/matching/assign",
        json={
            "invoice_id": invoice["xero_invoice_id"],
            "line_key": f"bize:{invoice['line_items'][0]['id']}",
            "picks": [{"inventory_item_id": str(lot.id), "quantity": quantity}],
        },
    )


def test_a_draft_cannot_be_assigned_batches_so_deleting_it_leaves_no_stock_behind(db, shop):
    draft = _draft(shop, lines=[_line(shop, quantity=3)])

    resp = _assign(shop, draft, shop.lots[0])

    assert resp.status_code == 400, resp.get_json()
    assert _stock(db, shop) == [D("5"), D("20")]
    assert shop.client.delete(f"/api/crm/invoices/{draft['id']}").status_code == 200
    assert _allocations(db, shop.org_id) == []
    assert _stock(db, shop) == [D("5"), D("20")]


def test_a_voided_invoice_cannot_be_assigned_batches(db, shop):
    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=3)])["id"])
    assert shop.client.post(f"/api/crm/invoices/{invoice['id']}/void").status_code == 200
    assert _stock(db, shop) == [D("5"), D("20")]

    resp = _assign(shop, invoice, shop.lots[1])

    assert resp.status_code == 400, resp.get_json()
    assert _stock(db, shop) == [D("5"), D("20")]
    assert _allocations(db, shop.org_id) == []


def test_assigning_batches_waits_for_the_orgs_sync_lock(db, shop, monkeypatch):
    from app.features.xero_sync.services.org_lock import _LOCK_NAMESPACE, org_lock_key

    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=3)])["id"])
    before = (_stock(db, shop), _allocations(db, shop.org_id))
    monkeypatch.setattr(bize_invoices, "SYNC_LOCK_WAIT_MS", 200)
    params = {"ns": _LOCK_NAMESPACE, "key": org_lock_key(shop.org_id)}
    with db.get_bind().connect() as sync:
        assert sync.execute(text("SELECT pg_try_advisory_lock(:ns, :key)"), params).scalar()
        try:
            resp = _assign(shop, invoice, shop.lots[1])
        finally:
            sync.execute(text("SELECT pg_advisory_unlock(:ns, :key)"), params)
            sync.commit()
    assert resp.status_code == 409, resp.get_json()
    assert (_stock(db, shop), _allocations(db, shop.org_id)) == before

    resp = _assign(shop, invoice, shop.lots[1])
    assert resp.status_code == 200, resp.get_json()
    assert _stock(db, shop) == [D("5"), D("17")], "the earlier FIFO match is put back, batch 2 taken"


# --- 3. free-text lines ---------------------------------------------------------------------------


def test_a_free_text_biz_e_line_never_takes_stock_or_counts_as_a_product(db, shop):
    from app.features.crm.services.crm_service import CRMService
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    text_line = {"description": shop.mapping.xero_description_pattern, "quantity": 3, "unit_amount": "10.00"}
    invoice = _approve(shop, _draft(shop, lines=[text_line])["id"])

    assert _stock(db, shop) == [D("5"), D("20")], "a line with no product is revenue only"
    assert _allocations(db, shop.org_id) == []
    SalesTraceabilityService(db).reconcile_org(shop.org_id)  # a person's "re-run matching"
    db.commit()
    assert _stock(db, shop) == [D("5"), D("20")]
    resp = _assign(shop, invoice, shop.lots[0])
    assert resp.status_code == 400, "no batch can be picked for a line with no product"
    assert _stock(db, shop) == [D("5"), D("20")]

    ranked, unmapped, _count = CRMService(db)._top_mapped_products(shop.org_id, limit=None)
    assert ranked == []
    assert [row["description"] for row in unmapped] == [shop.mapping.xero_description_pattern]
    by_store = CRMService(db).product_sales_by_store(shop.org_id, date(2000, 1, 1), date(2100, 1, 1))
    assert by_store["unmapped_line_revenue"] == 30.0


# --- 4. idempotency -------------------------------------------------------------------------------


def test_an_idempotency_key_replays_only_for_the_invoice_it_was_used_on(db, shop):
    first = _draft(shop, lines=[_line(shop, quantity=1)])
    second = _draft(shop, lines=[_line(shop, quantity=1)])
    key = {"Idempotency-Key": f"approve-{uuid4()}"}

    approved = _approve(shop, first["id"], **key)
    replay = shop.client.post(f"/api/crm/invoices/{first['id']}/approve", headers=key)
    assert replay.status_code == 200 and replay.headers.get("Idempotent-Replay") == "true"
    assert replay.get_json()["invoice"]["id"] == approved["id"]

    reused = shop.client.post(f"/api/crm/invoices/{second['id']}/approve", headers=key)
    assert reused.status_code == 409, reused.get_json()
    assert reused.headers.get("Idempotent-Replay") is None
    db.expire_all()
    assert db.get(XeroInvoice, UUID(second["id"])).status == "DRAFT"
    assert _approve(shop, second["id"], **{"Idempotency-Key": f"approve-{uuid4()}"})["invoice_number"] == "BZ-0002"


def test_an_idempotency_key_on_create_is_bound_to_the_customer(db, shop):
    from app.features.crm.models.xero_contact import XeroContact

    other = XeroContact(org_id=shop.org_id, source="bize", name="Other Store")
    db.add(other)
    db.commit()
    body = {"invoice_date": date.today().isoformat(), "line_items": [_line(shop, quantity=1)]}
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    first = shop.client.post(f"/api/crm/customers/{shop.contact.id}/invoices", json=body, headers=key)
    assert first.status_code == 201
    reused = shop.client.post(f"/api/crm/customers/{other.id}/invoices", json=body, headers=key)
    assert reused.status_code == 409, reused.get_json()
    assert db.query(XeroInvoice).filter(XeroInvoice.contact_id == other.id).count() == 0


# --- 5. a disconnected Xero -----------------------------------------------------------------------


def test_an_org_that_disconnected_xero_issues_invoices_in_biz_e(db, shop, xero_calls):
    tenant = XeroTenant(org_id=shop.org_id, xero_tenant_id=str(uuid4()), xero_tenant_name="Old", is_connected=True)
    db.add(tenant)
    db.commit()
    assert not bize_invoices.issues_in_bize(db, shop.org_id), "connected: today's Xero-draft flow"

    tenant.is_connected = False
    db.commit()
    assert bize_invoices.issues_in_bize(db, shop.org_id)
    invoice = _draft(shop, lines=[_line(shop, quantity=1)])
    assert invoice["source"] == "bize"
    assert xero_calls == []


# --- 7. sizes -------------------------------------------------------------------------------------


def test_a_line_or_invoice_too_large_to_store_is_a_400_naming_it(db, shop):
    url = f"/api/crm/customers/{shop.contact.id}/invoices"
    huge = _line(shop, quantity=1_000_000_000, unit_amount="1000000000")
    resp = shop.client.post(url, json={"line_items": [huge]}, headers={"Idempotency-Key": str(uuid4())})
    assert resp.status_code == 400, resp.get_json()
    assert "line_items[0]" in resp.get_json()["error"]

    big = _line(shop, quantity=800, unit_amount="1000000000")  # 9.2e11 with GST: fits, 200 of them do not
    resp = shop.client.post(url, json={"line_items": [big] * 200}, headers={"Idempotency-Key": str(uuid4())})
    assert resp.status_code == 400, resp.get_json()
    assert "total" in resp.get_json()["error"]
    assert db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).count() == 0


# --- re-review !845 (review-845b, 2026-12-16) ----------------------------------------------------
# 1b. The return guard holds at the reversal boundary itself, so batch reassignment, a return that
#     commits after an action's own check, and a person's "re-run matching" can't put the returned
#     units back a second time.
# 2b. A receipt saved before keys were bound to their record still replays for an identical retry.


def test_reassigning_a_returned_line_to_another_batch_is_refused_and_void_stays_refused(db, shop):
    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=3)])["id"])
    _return_one(db, shop, invoice)
    assert _stock(db, shop) == [D("3"), D("20")]
    allocations = _allocations(db, shop.org_id)

    resp = _assign(shop, invoice, shop.lots[1])

    assert resp.status_code == 409, resp.get_json()
    assert "return" in resp.get_json()["error"]
    assert _stock(db, shop) == [D("3"), D("20")], "the batch the return names keeps its sale"
    assert _allocations(db, shop.org_id) == allocations
    assert shop.client.post(f"/api/crm/invoices/{invoice['id']}/void").status_code == 409
    assert _stock(db, shop) == [D("3"), D("20")]


def test_a_return_that_lands_after_the_voids_own_check_still_stops_the_void(db, shop, monkeypatch):
    """The two-connection race: the return commits after void's up-front look. The reversal itself
    looks again (under the allocation row lock record_return also takes) and refuses."""
    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=3)])["id"])
    _return_one(db, shop, invoice)
    monkeypatch.setattr(bize_invoices.BizeInvoiceService, "_returned_keys", lambda self, invoice: set())

    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/void")

    assert resp.status_code == 409, resp.get_json()
    assert _stock(db, shop) == [D("3"), D("20")]
    db.expire_all()
    assert db.get(XeroInvoice, UUID(invoice["id"])).status == "AUTHORISED", "rolled back whole"


def test_void_waits_for_a_return_being_recorded_and_then_refuses(db, shop):
    """record_return holds the allocation row while it writes; void must wait for it, then see it."""
    import threading

    from sqlalchemy.orm import Session

    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=3)])["id"])
    allocation_id = (
        db.query(SalesFifoAllocation.id)
        .filter(
            SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"]
        )
        .scalar()
    )
    other = Session(bind=db.get_bind())
    result = {}
    try:
        sales_returns.record_return(
            other,
            shop.org_id,
            None,
            condition="resaleable",
            quantity="1",
            received_on=date.today(),
            allocation_id=allocation_id,
        )  # not committed yet: the row lock is held

        def void():
            with shop.app.app_context():
                result["resp"] = shop.client.post(f"/api/crm/invoices/{invoice['id']}/void")

        worker = threading.Thread(target=void)
        worker.start()
        worker.join(1.0)
        assert worker.is_alive(), "void must wait on the allocation row the return holds"
        other.commit()
        worker.join(15)
    finally:
        other.close()
    assert result["resp"].status_code == 409, result["resp"].get_json()
    assert _stock(db, shop) == [D("3"), D("20")], "returned once, not twice"


def test_rerun_matching_keeps_a_returned_line_and_still_rematches_the_other_line(db, shop):
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=1), _line(shop, quantity=1)])["id"])
    assert _stock(db, shop) == [D("3"), D("20")]
    _return_one(db, shop, invoice)  # against the first line
    assert _stock(db, shop) == [D("4"), D("20")]
    returned_key = f"bize:{invoice['line_items'][0]['id']}"
    returned_before = [a for a in _allocations(db, shop.org_id) if a[1] == returned_key]
    db.expire_all()
    # Each line now needs 2 units: neither earlier match fits. (A new pack size leaves past sales alone.)
    for line in db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == UUID(invoice["id"])):
        line.quantity = 2
    db.commit()

    summary = SalesTraceabilityService(db).reconcile_org(shop.org_id)
    db.commit()

    assert summary.get("kept_for_return") == 1, summary
    assert [a for a in _allocations(db, shop.org_id) if a[1] == returned_key] == returned_before
    assert _stock(db, shop) == [D("3"), D("20")], "the other line gave 1 back and took 2; the returned one stood"


def test_rerun_matching_after_a_later_go_live_keeps_a_returned_sale_and_finishes(db, shop):
    from app.core.db.models.organisation import Organisation
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=2)])["id"])
    _return_one(db, shop, invoice)
    assert _stock(db, shop) == [D("4"), D("20")]
    allocations = _allocations(db, shop.org_id)
    db.get(Organisation, shop.org_id).go_live_date = date(2100, 1, 1)  # every sale is now "before go-live"
    db.commit()

    summary = SalesTraceabilityService(db).reconcile_org(shop.org_id)
    db.commit()

    assert summary.get("kept_for_return") == 1, summary
    assert _stock(db, shop) == [D("4"), D("20")], "not put back on top of the return"
    assert _allocations(db, shop.org_id) == allocations


def test_a_body_only_receipt_never_replays_on_an_invoice_route(db, shop):
    """Invoice routes shipped with target-bound receipts, so a body-only one there can't be a
    pre-deploy receipt: it is never trusted, for the same invoice or another. (The pre-deploy
    replay path is pinned on a real deployed route in test_costing_overheads.)"""
    import hashlib

    from app.core.backend.idempotency import LEGACY_BODY_ONLY_SCOPES
    from app.core.db.models.api_idempotency_key import ApiIdempotencyKey

    assert not {s for s in LEGACY_BODY_ONLY_SCOPES if s.startswith("crm_invoice")}
    first = _draft(shop, lines=[_line(shop, quantity=1)])
    second = _draft(shop, lines=[_line(shop, quantity=1)])
    key = {"Idempotency-Key": f"approve-{uuid4()}"}
    _approve(shop, first["id"], **key)
    # The approve's receipt: each draft's create left its own (the create route requires a key).
    receipt = (
        db.query(ApiIdempotencyKey)
        .filter(ApiIdempotencyKey.org_id == shop.org_id, ApiIdempotencyKey.key.like("crm_invoice_approve:%"))
        .one()
    )
    receipt.payload_hash = hashlib.sha256(b"").hexdigest()
    db.commit()

    for invoice in (first, second):
        resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve", headers=key)
        assert resp.status_code == 409, resp.get_json()
    db.expire_all()
    assert db.get(XeroInvoice, UUID(second["id"])).status == "DRAFT"


def test_every_legacy_scope_names_a_deployed_route_that_takes_a_record():
    """The legacy list may only name scopes that exist and act on a record; a typo would silently
    drop a deployed route's retries back to 409."""
    from app.core.backend.idempotency import LEGACY_BODY_ONLY_SCOPES

    source = "\n".join(
        open(path).read() for path in ("app/features/costing/routes.py", "app/features/compliant/routes/api_routes.py")
    )
    for scope in LEGACY_BODY_ONLY_SCOPES:
        if scope.startswith("costing_purchase_") and scope.split("_", 2)[2] in (
            "not-stock",
            "skip",
            "reopen",
            "review",
            "freight",
        ):
            assert f'"{scope.split("_", 2)[2]}"' in source, scope
            continue
        assert f'idempotent_write("{scope}")' in source, scope


# --- Codex probes on !845 (wb doc SALES-NX-SPEC invoice_probes, 2026-12-16) ----------------------
# 7b. A number too long for Decimal's 28-digit context is a 400, not an InvalidOperation 500.
# 8.  A price-only round trip of a saved line that leaves `gst` out keeps the GST it was saved with.


def test_a_number_with_more_digits_than_decimal_holds_is_a_400(db, shop):
    url = f"/api/crm/customers/{shop.contact.id}/invoices"
    for field in ("unit_amount", "quantity"):
        line = _line(shop, **{field: "100000000000000000000000000000"})
        resp = shop.client.post(url, json={"line_items": [line]}, headers={"Idempotency-Key": str(uuid4())})
        assert resp.status_code == 400, (field, resp.status_code)
        assert f"line_items[0].{field} is too large" == resp.get_json()["error"]
    assert db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).count() == 0


def test_a_price_only_round_trip_keeps_a_no_gst_line_free_of_gst(db, shop):
    invoice = _approve(shop, _draft(shop, lines=[_line(shop, gst=False)])["id"])
    assert invoice["total_tax"] == 0
    rows = invoice["line_items"]
    assert "gst" not in rows[0]
    rows[0]["unit_amount"] = 20

    resp = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": rows})

    assert resp.status_code == 200, resp.get_json()
    saved = resp.get_json()["invoice"]
    assert saved["line_items"][0]["tax_type"] == bize_invoices.NO_GST
    assert saved["total_tax"] == 0
    assert saved["sub_total"] == 60.0
    # A new line that leaves gst out still adds GST (the create default is unchanged).
    rows = saved["line_items"] + [_line(shop, quantity=1, unit_amount="10.00")]
    resp = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json={"line_items": rows})
    assert resp.status_code == 200, resp.get_json()
    taxes = [line["tax_type"] for line in resp.get_json()["invoice"]["line_items"]]
    assert taxes == [bize_invoices.NO_GST, bize_invoices.GST]


def test_the_screen_lists_lines_in_the_order_entered_however_the_database_stores_them(db, shop):
    """Editing a line rewrites its row, so an unsorted read could show the lines in another order than the
    printed invoice and stock matching, which both sort them."""
    lines = [_line(shop, quantity=1, unit_amount=f"{n}.00") for n in (10, 20, 30)]
    invoice = _draft(shop, lines=lines)
    # The first line's row is now the newest one in the table, its place on the invoice unchanged.
    first = db.get(XeroInvoiceLineItem, UUID(invoice["line_items"][0]["id"]))
    for description in ("x" * 500, "y" * 500):
        first.description = description
        db.commit()

    page = shop.client.get(f"/api/crm/invoices/{invoice['id']}").get_json()["invoice"]
    assert [line["unit_amount"] for line in page["line_items"]] == [10, 20, 30]


# --- lock order (wb SALES-NX-LOCK-ORDER) ----------------------------------------------------------


@pytest.mark.parametrize("redated", [False, True], ids=["two-lines-changed", "new-date-before-go-live"])
def test_an_edit_cannot_deadlock_with_a_return_on_a_later_line(db, shop, redated):
    """A return holds one line's sale line and then needs its batch. An edit that moved another line's
    batch before waiting for that sale line would hold what the return needs: a deadlock."""
    import threading

    from sqlalchemy.orm import Session

    from app.core.db.models.organisation import Organisation

    today = sales_today()
    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=1), _line(shop, quantity=1)])["id"])
    allocations = (
        db.query(SalesFifoAllocation.xero_line_key, SalesFifoAllocation.id)
        .filter(
            SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.xero_invoice_id == invoice["xero_invoice_id"]
        )
        .order_by(SalesFifoAllocation.xero_line_key)
        .all()
    )
    # Lines are undone in key order, so the return is on the one undone last.
    (first_key, _), (last_key, returned_id) = allocations
    lines = [
        _line(shop, quantity=1 if redated and f"bize:{row['id']}" == last_key else 2, id=row["id"])
        for row in invoice["line_items"]
    ]
    body = {"line_items": lines}
    if redated:
        # Only the first line changes; the new date is before go-live, which undoes the other one too.
        db.get(Organisation, shop.org_id).go_live_date = today
        db.commit()
        body["invoice_date"] = (today - timedelta(days=1)).isoformat()

    other = Session(bind=db.get_bind())
    result = {}

    def edit():
        with shop.app.app_context():
            result["resp"] = shop.client.patch(f"/api/crm/invoices/{invoice['id']}", json=body)

    worker = threading.Thread(target=edit)
    try:
        other.query(SalesFifoAllocation.id).filter(
            SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.id == returned_id
        ).with_for_update().one()
        worker.start()
        worker.join(1.5)
        assert worker.is_alive(), "the edit must wait for the sale line the return holds"
        other.execute(text("SET LOCAL lock_timeout = '3s'"))
        sales_returns.record_return(
            other,
            shop.org_id,
            None,
            condition="resaleable",
            quantity="1",
            received_on=date.today(),
            allocation_id=returned_id,
        )
        other.commit()
    finally:
        other.rollback()
        other.close()
        worker.join(15)
    assert result["resp"].status_code == 409, result["resp"].get_json()
    assert "return" in result["resp"].get_json()["error"]
    # Two sold, one came back; the refused edit moved nothing.
    assert _stock(db, shop) == [D("4"), D("20")]


def test_an_edit_refuses_a_sale_line_it_did_not_lock(db, shop, monkeypatch):
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    invoice = _approve(shop, _draft(shop, lines=[_line(shop, quantity=1)])["id"])
    before = _allocations(db, shop.org_id)
    monkeypatch.setattr(SalesTraceabilityService, "lock_invoice_lines", lambda self, org_id, lines: set())
    resp = shop.client.patch(
        f"/api/crm/invoices/{invoice['id']}",
        json={"line_items": [_line(shop, quantity=2, id=invoice["line_items"][0]["id"])]},
    )
    assert resp.status_code == 409 and "Try again" in resp.get_json()["error"], resp.get_json()
    assert _allocations(db, shop.org_id) == before
    assert _stock(db, shop) == [D("4"), D("20")]


# --- suggested price (wb SALES-LAST-PRICE-TIE) ----------------------------------------------------


def test_the_suggested_price_is_the_first_line_when_one_invoice_has_a_product_at_two_prices(db, shop):
    lines = [_line(shop, quantity=1, unit_amount=price, description="Gin") for price in ("10.00", "20.00", "30.00")]
    invoice = _draft(shop, lines=lines)
    url = f"/api/crm/customers/{shop.contact.id}/line-item-pricing?description=Gin"
    # Whichever line the invoice lists first is the answer, wherever the table stores it.
    for row, price in zip(invoice["line_items"], (10.0, 20.0, 30.0), strict=True):
        line = db.get(XeroInvoiceLineItem, UUID(row["id"]))
        entered = line.created_at
        line.created_at = entered - timedelta(days=1)
        db.commit()
        assert shop.client.get(url).get_json()["line_item_pricing"]["unit_amount"] == price
        line.created_at = entered
        db.commit()
