"""Asking "did you claim this duty back?" over the API, and paid bottles moving between two licensed sites
(EXCISE-RETURNED-DUTY-PAID)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from uuid import uuid4

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.user import User
from app.features.compliant.models.excise_credit_answer import ExciseCreditAnswer
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.services import sales_returns
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401
from tests.test_excise import world  # noqa: F401
from tests.test_excise_per_cca import AUG, _dispatch_for_home_consumption, two_ccas  # noqa: F401

SEPTEMBER, TODAY = date(2026, 9, 1), date(2026, 12, 20)
URL = "/api/compliant/nz-alcohol/excise/credits"


def _draft(world, start, **licence):
    return excise.draft(world["db"], world["org"].id, start, "monthly", today=TODAY, **licence)


def _lodge(world, start, **licence):
    excise.lodge(world["db"], world["org"].id, start, "monthly", start, None, None, today=TODAY, **licence)
    world["db"].commit()


def _send_back(world, invoice, units, day):
    db, org = world["db"], world["org"]
    sale = db.query(SalesFifoAllocation).filter_by(org_id=org.id, xero_invoice_id=invoice.xero_invoice_id).one()
    ret = sales_returns.record_return(
        db, org.id, None, condition="resaleable", quantity=units, received_on=day, allocation_id=sale.id
    )
    db.commit()
    return ret


@pytest.fixture
def tidy(world):
    yield
    db, org = world["db"], world["org"]
    db.rollback()
    for model in (ExciseCreditAnswer, SalesReturn):
        db.query(model).filter_by(org_id=org.id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def returned(world, tidy):
    """August is lodged with 12 bottles sold. Two came back in September, and three were sold after that."""
    gin = world["lot"]("GIN", 50)
    sale = world["sell"](gin, "12", date(2026, 8, 10), "INV-AUG")
    _lodge(world, AUG)
    ret = _send_back(world, sale, "2", date(2026, 9, 4))
    world["sell"](gin, "3", date(2026, 9, 20), "INV-SEP")
    return {**world, "record": f"return:{ret.id}"}


def test_the_answer_changes_the_entry_and_is_audited(returned):
    client = returned["client"]

    def read():
        return client.get("/api/compliant/nz-alcohol/excise?period=2026-09-01").get_json()["draft"]

    before = read()
    assert before["returns"][0]["duty"] == "paid" and before["total_lal"] == "0.308"  # 1 of the 3
    assert before["duty_paid"][0]["quantity"] == "2"
    answer = client.post(URL, json={"record": returned["record"], "claimed": True})
    assert (answer.status_code, answer.get_json()) == (201, {"record": returned["record"], "claimed": True})
    after = read()
    assert after["returns"][0]["duty"] == "claimed" and after["duty_paid"] == [] and after["total_lal"] == "0.924"
    assert client.post(URL, json={"record": returned["record"], "claimed": False}).status_code == 201
    assert read()["total_lal"] == "0.308"
    db, org = returned["db"], returned["org"]
    assert db.query(AuditLog).filter_by(org_id=org.id, entity="excise_credit_answer").count() == 2


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"claimed": True}, 400),
        ({"record": "", "claimed": True}, 400),
        ({"record": "return:x", "claimed": "yes"}, 400),
        ({"record": "return:nothing", "claimed": True}, 409),
        ({"record": "cut:2026-08-01:x:y:0", "claimed": True}, 409),
    ],
)
def test_an_answer_must_be_about_a_credit_that_exists(returned, body, status):
    assert returned["client"].post(URL, json=body).status_code == status
    assert returned["db"].query(ExciseCreditAnswer).filter_by(org_id=returned["org"].id).count() == 0


def test_another_business_cannot_answer_for_this_one(returned, flask_app):
    db = returned["db"]
    other, client = _admin_client(db, flask_app)
    assert client.post(URL, json={"record": returned["record"], "claimed": True}).status_code == 409
    assert (
        db.query(ExciseCreditAnswer).filter(ExciseCreditAnswer.org_id.in_([other.id, returned["org"].id])).count() == 0
    )


def test_paid_bottles_sent_to_another_licensed_site_are_paid_there_too(two_ccas, tidy):
    """Two bottles return to the bond store, then six go to the distillery under its own licence and are sold."""
    from app.features.compliant.platform.stock_movements import evaluate_stock_movement
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.site_transfers import service

    db, org, lma, oss = (two_ccas[k] for k in ("db", "org", "lma", "oss"))
    for licence in (lma, oss):
        _lodge(two_ccas, AUG, licence_id=licence.id)
    sale = db.query(XeroInvoice).filter_by(org_id=org.id, invoice_number="INV-BOND").one()
    _send_back(two_ccas, sale, "2", date(2026, 9, 2))
    transfer = _dispatch_for_home_consumption(
        two_ccas, to_shop=False, authority="further_manufacture", destination_activity="manufacturing"
    )
    actor = db.query(User).filter(User.org_id == org.id).first()
    service.receive(
        db,
        org.id,
        actor.id,
        transfer.id,
        str(uuid4()),
        {"quantity": "6", "occurred_on": "2026-08-21"},
        evaluate_stock_movement,
    )
    db.commit()
    arrived = (
        db.query(InventoryItem)
        .filter(InventoryItem.org_id == org.id, InventoryItem.transfer_receipt_id.isnot(None))
        .one()
    )
    two_ccas["sell"](arrived, "6", date(2026, 9, 10), "INV-THERE")
    there = _draft(two_ccas, SEPTEMBER, licence_id=lma.id)
    assert [(r["reference"], r["quantity"]) for r in there["duty_paid"]] == [("INV-THERE", "2")]
    assert [line["units"] for line in there["lines"]] == ["4"]
    here = _draft(two_ccas, SEPTEMBER, licence_id=oss.id)
    assert [r["duty"] for r in here["returns"]] == ["paid"] and here["lines"] == []
