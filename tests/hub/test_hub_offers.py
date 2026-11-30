"""HUB-OFFERS: member offers and order requests (spec AC10-AC14, A25)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.utils.time import utc_now
from tests.hub.conftest import offer_payload


def _create(c, **kw):
    resp = c.post("/api/hub/offers", json=offer_payload(**kw))
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def test_ac10_publisher_creates_an_offer_with_every_field(hub):
    c = hub.login("a_staff")
    future = (utc_now() + timedelta(days=7)).isoformat()
    offer = _create(
        c,
        product_details="Juniper forward",
        pack_size="6 x 700ml",
        regular_price="60.00",
        availability="While stocks last",
        quantity_available=24,
        eligibility="note",
        eligibility_note="Licensed retailers",
        expires_at=future,
        ordering_terms="Min 6",
        delivery_terms="Courier NZ wide",
    )
    assert offer["state"] == "live" and offer["mine"] is True
    assert offer["price"] == "45.00" and offer["regular_price"] == "60.00"
    assert offer["business"]["name"]
    seen = hub.login("b_staff").get(f"/api/hub/offers/{offer['id']}").get_json()
    assert seen["title"] == offer["title"] and seen["mine"] is False


@pytest.mark.parametrize(
    "bad",
    [
        {"order_mode": "checkout_link", "checkout_url": "http://shop.example/x"},
        {"order_mode": "checkout_link", "checkout_url": "javascript:alert(1)"},
        {"price": "-1"},
        {"kind": "free_stuff"},
        {"surprise": "field"},
        {"starts_at": "2027-01-02T00:00:00+00:00", "expires_at": "2027-01-01T00:00:00+00:00"},
        {"title": ""},
        {"currency": "BTC"},
    ],
)
def test_ac10_invalid_input_is_400(hub, bad):
    c = hub.login("a_staff")
    resp = c.post("/api/hub/offers", json=offer_payload(**bad))
    assert resp.status_code == 400, (bad, resp.get_json())


def test_ac10_checkout_link_needs_a_link(hub):
    c = hub.login("a_staff")
    assert c.post("/api/hub/offers", json=offer_payload(order_mode="checkout_link")).status_code == 400
    ok = _create(c, order_mode="checkout_link", checkout_url="https://shop.example/members")
    assert ok["checkout_url"] == "https://shop.example/members"


def test_a25_access_end_date_cannot_publish(hub):
    user = hub.add_user("a", access_expires_at=utc_now() + timedelta(days=5))
    c = hub.login(user)
    assert c.post("/api/hub/offers", json=offer_payload()).status_code == 403
    offer = _create(hub.login("a_staff"))
    assert c.patch(f"/api/hub/offers/{offer['id']}", json={"title": "x"}).status_code == 403
    assert c.put(f"/api/hub/offers/{offer['id']}/status", json={"status": "withdrawn"}).status_code == 403


def test_ac11_edit_withdraw_relist_own_only(hub):
    a = hub.login("a_staff")
    b = hub.login("b_staff")
    offer = _create(a)
    assert b.patch(f"/api/hub/offers/{offer['id']}", json={"title": "Hijack"}).status_code == 404
    assert b.put(f"/api/hub/offers/{offer['id']}/status", json={"status": "withdrawn"}).status_code == 404
    assert (
        a.patch(f"/api/hub/offers/{offer['id']}", json={"title": "Better title"}).get_json()["title"] == "Better title"
    )
    assert (
        a.put(f"/api/hub/offers/{offer['id']}/status", json={"status": "withdrawn"}).get_json()["state"] == "withdrawn"
    )
    assert offer["id"] not in {o["id"] for o in b.get("/api/hub/offers").get_json()["offers"]}
    assert b.get(f"/api/hub/offers/{offer['id']}").status_code == 404
    assert a.put(f"/api/hub/offers/{offer['id']}/status", json={"status": "live"}).get_json()["state"] == "live"
    assert offer["id"] in {o["id"] for o in b.get("/api/hub/offers").get_json()["offers"]}


def test_ac11_drafts_and_expired_offers(hub):
    a = hub.login("a_staff")
    b = hub.login("b_staff")
    draft = _create(a, publish=False)
    assert draft["state"] == "draft"
    assert b.get(f"/api/hub/offers/{draft['id']}").status_code == 404
    expired = _create(a)
    from app.features.hub.models import HubOffer

    row = hub.db.get(HubOffer, expired["id"])
    row.expires_at = utc_now() - timedelta(minutes=1)
    hub.db.commit()
    listed = {o["id"] for o in b.get("/api/hub/offers").get_json()["offers"]}
    assert expired["id"] not in listed and draft["id"] not in listed
    direct = b.get(f"/api/hub/offers/{expired['id']}")
    assert direct.status_code == 200 and direct.get_json()["state"] == "expired"
    resp = b.post(f"/api/hub/offers/{expired['id']}/order-requests", json={"quantity": 1})
    assert resp.status_code == 409


def test_ac12_browse_filters_and_paging(hub):
    a = hub.login("a_staff")
    for i in range(23):
        _create(a, title=f"Offer {i}", kind="surplus" if i % 2 else "bundle", product_name=f"Thing {i}")
    _create(a, title="Rare amaro", product_name="Amaro")
    b = hub.login("b_staff")
    biz = a.get("/api/hub/business").get_json()["id"]
    # Scoped to A's business: other orgs' offers in a shared DB must not change the counts.
    page1 = b.get(f"/api/hub/offers?business={biz}").get_json()
    assert len(page1["offers"]) == 20 and page1["next"]
    page2 = b.get(f"/api/hub/offers?business={biz}&after={page1['next']}").get_json()
    assert len(page2["offers"]) == 4 and page2["next"] is None
    assert not {o["id"] for o in page1["offers"]} & {o["id"] for o in page2["offers"]}
    times = [o["created_at"] for o in page1["offers"] + page2["offers"]]
    assert times == sorted(times, reverse=True)
    surplus = b.get(f"/api/hub/offers?kind=surplus&business={biz}").get_json()["offers"]
    assert surplus and all(o["kind"] == "surplus" for o in surplus)
    found = b.get(f"/api/hub/offers?q=amaro&business={biz}").get_json()["offers"]
    assert [o["title"] for o in found] == ["Rare amaro"]
    assert b.get("/api/hub/offers?kind=nope").status_code == 400


def test_ac12_offers_hidden_when_business_loses_entitlement(hub):
    offer = _create(hub.login("a_staff"))
    b = hub.login("b_staff")
    assert offer["id"] in {o["id"] for o in b.get("/api/hub/offers").get_json()["offers"]}
    hub.entitle("a", on=False)
    assert offer["id"] not in {o["id"] for o in b.get("/api/hub/offers").get_json()["offers"]}
    assert b.get(f"/api/hub/offers/{offer['id']}").status_code == 404


def test_ac13_order_request_notifies_producer_and_flows(hub):
    a_staff = hub.login("a_staff")
    a_admin = hub.login("a_admin")
    hub.member(a_admin)  # make sure the admin has a member row to be notified
    offer = _create(a_staff, quantity_available=10)
    b = hub.login("b_staff")
    assert b.post(f"/api/hub/offers/{offer['id']}/order-requests", json={"quantity": 11}).status_code == 400
    req = b.post(f"/api/hub/offers/{offer['id']}/order-requests", json={"quantity": 2, "message": "Ship to Wgtn"})
    assert req.status_code == 201
    req = req.get_json()
    notes = a_admin.get("/api/hub/notifications").get_json()["notifications"]
    assert any(n["kind"] == "order_request" for n in notes)
    received = a_staff.get("/api/hub/order-requests?side=received").get_json()["requests"]
    assert [r["id"] for r in received] == [req["id"]]
    assert b.get("/api/hub/order-requests?side=sent").get_json()["requests"][0]["id"] == req["id"]
    # Other parties can't touch it.
    other = hub.add_user("b")
    assert hub.login(other).get("/api/hub/order-requests?side=sent").get_json()["requests"] == []
    assert b.patch(f"/api/hub/order-requests/{req['id']}", json={"status": "accepted"}).status_code == 404
    done = a_staff.patch(f"/api/hub/order-requests/{req['id']}", json={"status": "accepted", "note": "Thanks"})
    assert done.status_code == 200 and done.get_json()["status"] == "accepted"
    assert any(n["kind"] == "order_request" for n in b.get("/api/hub/notifications").get_json()["notifications"])


def test_ac13_checkout_offers_refuse_order_requests(hub):
    offer = _create(hub.login("a_staff"), order_mode="checkout_link", checkout_url="https://shop.example/m")
    assert (
        hub.login("b_staff").post(f"/api/hub/offers/{offer['id']}/order-requests", json={"quantity": 1}).status_code
        == 409
    )


def test_ac14_offers_need_an_authenticated_member(hub):
    offer = _create(hub.login("a_staff"))
    anon = hub.client()
    assert anon.get("/api/hub/offers").status_code == 401
    assert anon.get(f"/api/hub/offers/{offer['id']}").status_code == 401
    assert hub.login("c_admin").get("/api/hub/offers").status_code == 403
    assert hub.login("a_auditor").get(f"/api/hub/offers/{offer['id']}").status_code == 403
