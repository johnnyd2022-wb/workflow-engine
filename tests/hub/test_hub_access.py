"""HUB-00: who reaches Hub, and how fast they stop (spec AC1-AC4, AC2b, AC8, AC36-AC38)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.db.models.org_role import OrgRole
from app.core.db.models.organisation import OrganisationStatus
from app.core.db.models.user import UserRole
from app.core.security.access_policy import GRANTABLE, HUB_PERMISSIONS, ROLE_PERMISSIONS
from app.core.utils.time import utc_now
from app.features.hub.services.switches import PILLARS

API_SAMPLE = [
    "/api/hub/me",
    "/api/hub/feed",
    "/api/hub/offers",
    "/api/hub/members",
    "/api/hub/conversations",
    "/api/hub/groups",
    "/api/hub/events",
    "/api/hub/stories",
    "/api/hub/notifications",
]
PAGE_SAMPLE = [
    "/hub",
    "/hub/offers",
    "/hub/members",
    "/hub/messages",
    "/hub/groups",
    "/hub/events",
    "/hub/stories",
    "/hub/profile",
]


def _custom_role(hub, org, permissions, base="member"):
    role = OrgRole(
        org_id=hub.orgs[org].id, name=f"Role {len(permissions)}-{base}", base_role=base, permissions=list(permissions)
    )
    hub.db.add(role)
    hub.db.commit()
    return role


def _give_role(hub, user, role):
    user.custom_role_id = role.id
    user.role = UserRole(role.base_role)
    hub.db.commit()


def test_ac2_hub_permissions_on_every_role_but_auditor_and_grantable():
    for role, perms in ROLE_PERMISSIONS.items():
        if role == UserRole.AUDITOR:
            assert not perms & HUB_PERMISSIONS
        else:
            assert HUB_PERMISSIONS <= perms, role
    assert HUB_PERMISSIONS <= GRANTABLE


def test_ac1_member_reaches_hub_and_sees_the_tab(hub):
    c = hub.login("a_staff")
    page = c.get("/hub")
    assert page.status_code == 200
    assert b"data-hub-root" in page.data
    dash = c.get("/core/dashboard")
    assert b"data-nav-hub" in dash.data


def test_ac1_no_tab_without_hub_access(hub):
    role = _custom_role(hub, "a", ["production.view"])
    user = hub.add_user("a")
    _give_role(hub, user, role)
    assert b"data-nav-hub" not in hub.login(user).get("/core/dashboard").data


def test_ac1_no_tab_without_entitlement(hub):
    c = hub.login("c_admin")
    dash = c.get("/core/dashboard")
    assert dash.status_code == 200
    assert b"data-nav-hub" not in dash.data
    assert c.get("/api/hub/me").status_code == 403


def test_ac2_hub_only_custom_role_reaches_hub_but_not_operations(hub):
    role = _custom_role(hub, "a", ["hub.access"])
    user = hub.add_user("a")
    _give_role(hub, user, role)
    c = hub.login(user)
    for path in API_SAMPLE:
        assert c.get(path).status_code == 200, path
    for path in ("/api/core/inventory",):
        assert c.get(path).status_code == 403, path
    for path in ("/core", "/core/inventory/view", "/crm", "/compliant"):
        resp = c.get(path, headers={"Accept": "text/html"})
        assert resp.status_code == 302, path
        assert resp.headers["Location"].endswith("/core/dashboard?denied=1"), path
    # hub.access alone can't publish offers or edit the business profile
    from tests.hub.conftest import offer_payload

    assert c.post("/api/hub/offers", json=offer_payload()).status_code == 403
    assert c.patch("/api/hub/business", json={"tagline": "x"}).status_code == 403


def test_ac2b_auditor_refused_everywhere_in_hub(hub):
    c = hub.login("a_auditor")
    assert b"data-nav-hub" not in c.get("/core/dashboard").data
    for path in API_SAMPLE:
        assert c.get(path).status_code == 403, path
    for path in PAGE_SAMPLE:
        resp = c.get(path, headers={"Accept": "text/html"})
        assert resp.status_code == 302 and "/core/dashboard" in resp.headers["Location"], path


def test_ac2b_auditor_based_custom_role_with_hub_ticked_is_still_refused(hub):
    role = _custom_role(hub, "a", ["hub.access", "hub.publish", "production.view"], base="auditor")
    user = hub.add_user("a", UserRole.AUDITOR, access_expires_at=utc_now() + timedelta(days=30))
    _give_role(hub, user, role)
    c = hub.login(user)
    assert c.get("/api/hub/me").status_code == 403
    assert c.get("/hub", headers={"Accept": "text/html"}).status_code == 302


def test_ac3_signed_out_is_401(hub):
    c = hub.client()
    assert c.get("/api/hub/offers").status_code == 401
    assert c.get("/api/hub/feed").status_code == 401


def test_ac3_mcp_tokens_never_reach_hub(hub):
    from app.core.security.access_policy import token_scope_includes

    assert not token_scope_includes("hub_api.list_offers", "GET", mcp=True)
    assert not token_scope_includes("hub_api.get_feed", "GET", mcp=True)


# Where a cut-off person's Hub page goes: a session the server ended goes to sign in.
PAGE_REDIRECT = {"deactivate": "/", "access_expires": "/", "org_suspended": "/"}


def _ok(c):
    return c.get("/api/hub/feed").status_code


def _listed(hub, viewer_client, member_id):
    data = viewer_client.get("/api/hub/members").get_json()
    return member_id in {m["id"] for m in data["members"]}


@pytest.mark.parametrize(
    "how",
    [
        "deactivate",
        "role_without_hub",
        "edit_custom_role",
        "revoke_entitlement",
        "org_suspends",
        "platform_suspends",
        "access_expires",
        "moved_to_auditor",
        "hub_switched_off",
        "org_suspended",
    ],
)
def test_ac4_cut_off_is_immediate(hub, how, platform_admin):
    user = hub.add_user("a", name="Leaver")
    role = None
    if how == "edit_custom_role":
        role = _custom_role(hub, "a", ["hub.access", "hub.publish"])
        _give_role(hub, user, role)
    c = hub.login(user)
    me = hub.member(c)
    other = hub.login("b_staff")
    # The leaver posts first, so we can check their post afterwards.
    post = c.post("/api/hub/posts", json={"kind": "update", "body": "Hello from the leaver"}).get_json()
    assert _ok(c) == 200 and c.get("/hub").status_code == 200
    assert _listed(hub, other, me["id"])

    admin = hub.login("a_admin")
    if how == "deactivate":
        assert admin.delete(f"/org/users/{user.id}").status_code == 200
    elif how == "role_without_hub":
        r = _custom_role(hub, "a", ["production.view"])
        _give_role(hub, user, r)
    elif how == "edit_custom_role":
        role.permissions = ["hub.publish"]
        hub.db.commit()
    elif how == "revoke_entitlement":
        hub.entitle("a", on=False)
    elif how == "org_suspends":
        resp = admin.put(f"/api/hub/business/members/{me['id']}/suspension", json={"suspended": True})
        assert resp.status_code == 200, resp.get_json()
    elif how == "platform_suspends":
        pa = hub.login(platform_admin)
        assert pa.put(f"/api/hub/moderation/members/{me['id']}/suspension", json={"suspended": True}).status_code == 200
    elif how == "access_expires":
        user.access_expires_at = utc_now() - timedelta(minutes=1)
        hub.db.commit()
    elif how == "moved_to_auditor":
        user.role = UserRole.AUDITOR
        hub.db.commit()
    elif how == "hub_switched_off":
        hub.switch("a", "hub", False)
    elif how == "org_suspended":
        hub.orgs["a"].status = OrganisationStatus.SUSPENDED
        hub.db.commit()

    # A suspended organisation's sessions end outright (SUSPENDED-ORG-LOCKOUT), like a deactivated account's.
    expected = {"deactivate": 401, "access_expires": 401, "org_suspended": 401, "hub_switched_off": 404}.get(how, 403)
    status = _ok(c)
    assert status in (expected if isinstance(expected, tuple) else (expected,)), (how, status)
    page = c.get("/hub", headers={"Accept": "text/html"})
    expected_page = {"hub_switched_off": (404, None)}.get(how) or (
        302,
        PAGE_REDIRECT.get(how, "/core/dashboard?denied=1"),
    )
    assert (
        page.status_code,
        page.headers.get("Location") and page.headers["Location"].split("://")[-1].split("/", 1)[-1],
    ) == (
        expected_page[0],
        expected_page[1] and expected_page[1].lstrip("/"),
    ), (how, page.status_code, page.headers.get("Location"))
    # Others: gone from the directory, can't be messaged, their post reads "Former member" — all on
    # this very request, whatever route cut them off.
    if how == "revoke_entitlement" or how == "hub_switched_off" or how == "org_suspended":
        other = hub.login("b_staff")
    assert not _listed(hub, other, me["id"]), how
    assert other.post("/api/hub/conversations", json={"member_id": me["id"]}).status_code == 403, how
    feed = other.get("/api/hub/feed").get_json()["posts"]
    mine = [p for p in feed if p["id"] == post["id"]]
    assert mine and mine[0]["author"]["name"] == "Former member" and mine[0]["author"]["id"] is None, how


def test_ac4_restoring_makes_them_a_member_again(hub):
    user = hub.add_user("a")
    c = hub.login(user)
    me = hub.member(c)
    admin = hub.login("a_admin")
    assert admin.put(f"/api/hub/business/members/{me['id']}/suspension", json={"suspended": True}).status_code == 200
    assert _ok(c) == 403
    assert admin.put(f"/api/hub/business/members/{me['id']}/suspension", json={"suspended": False}).status_code == 200
    assert _ok(c) == 200
    other = hub.login("b_staff")
    assert _listed(hub, other, me["id"])


def test_ac7_org_restore_never_lifts_a_platform_suspension(hub, platform_admin):
    user = hub.add_user("a")
    c = hub.login(user)
    me = hub.member(c)
    hub.login(platform_admin).put(f"/api/hub/moderation/members/{me['id']}/suspension", json={"suspended": True})
    admin = hub.login("a_admin")
    admin.put(f"/api/hub/business/members/{me['id']}/suspension", json={"suspended": False})
    assert _ok(c) == 403


def test_ac7_member_management_is_own_org_and_needs_users_manage(hub):
    b_member = hub.member(hub.login("b_staff"))
    admin = hub.login("a_admin")
    assert (
        admin.put(f"/api/hub/business/members/{b_member['id']}/suspension", json={"suspended": True}).status_code == 404
    )
    staff = hub.login("a_staff")  # Staff has hub.manage but not users.manage
    assert staff.get("/api/hub/business/members").status_code == 403
    a_member = hub.member(hub.login("a_sales"))
    assert (
        staff.put(f"/api/hub/business/members/{a_member['id']}/suspension", json={"suspended": True}).status_code == 403
    )


def test_ac8_noindex_on_every_hub_response(hub):
    c = hub.login("a_staff")
    for path in API_SAMPLE + PAGE_SAMPLE:
        resp = c.get(path)
        assert resp.headers.get("X-Robots-Tag") == "noindex, nofollow", path
    assert b'<meta name="robots" content="noindex, nofollow">' in c.get("/hub").data
    # Refusals carry it too.
    assert hub.login("c_admin").get("/api/hub/offers").headers.get("X-Robots-Tag") == "noindex, nofollow"


# --- switches (A14, AC36-AC38) -------------------------------------------------------------------

PILLAR_ROUTES = {
    "offers": (["/api/hub/offers", "/api/hub/order-requests"], ["/hub/offers", "/hub/offers/new"]),
    "feed": (["/api/hub/feed"], []),
    "dms": (["/api/hub/conversations"], ["/hub/messages"]),
    "groups": (["/api/hub/groups"], ["/hub/groups"]),
    "events": (["/api/hub/events"], ["/hub/events"]),
    "stories": (["/api/hub/stories"], ["/hub/stories"]),
}


def test_ac36_master_switch_off_is_404_and_no_tab(hub):
    hub.switch("a", "hub", False)
    c = hub.login("a_staff")
    assert b"data-nav-hub" not in c.get("/core/dashboard").data
    for path in API_SAMPLE:
        assert c.get(path).status_code == 404, path
    for path in PAGE_SAMPLE:
        assert c.get(path).status_code == 404, path
    hub.switch("a", "hub", True)
    assert c.get("/api/hub/me").status_code == 200
    assert b"data-nav-hub" in c.get("/core/dashboard").data


@pytest.mark.parametrize("pillar", PILLARS)
@pytest.mark.parametrize("on", [True, False])
def test_ac37_each_pillar_in_both_states(hub, pillar, on):
    hub.switch("a", pillar, on)
    c = hub.login("a_staff")
    api_paths, page_paths = PILLAR_ROUTES[pillar]
    for path in api_paths:
        assert c.get(path).status_code == (200 if on else 404), (pillar, on, path)
    for path in page_paths:
        assert c.get(path).status_code == (200 if on else 404), (pillar, on, path)
    page = c.get("/hub/members").data.decode()
    nav_key = f'data-hub-nav="{pillar}"'
    assert (nav_key in page) is on
    assert c.get("/api/hub/me").get_json()["pillars"][pillar] is on


def test_ac38_platform_defaults_follow_the_ini():
    import configparser
    from pathlib import Path

    for name, expected in (("local.ini", True), ("test.ini", True), ("prod.ini", False)):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(Path("app/config") / name)
        for switch in ("hub", *PILLARS):
            key = "hub_enabled" if switch == "hub" else f"hub_{switch}_enabled"
            assert parser.getboolean("features", key) is expected, (name, key)


def test_ac38_code_default_is_off():
    from configparser import ConfigParser

    from app.utils.config_loader import Config

    # Exercise a real empty ini without binding a method on the process-wide config instance.
    empty = Config.__new__(Config)
    empty.config = ConfigParser()
    assert empty.hub_switch_default("hub") is False
    assert empty.hub_switch_default("offers") is False


def test_ac38_org_override_beats_platform_default_both_ways(hub, monkeypatch):
    from app.features.hub.services import switches

    monkeypatch.setattr(switches, "platform_default", lambda s: False)
    from app.features.hub.services import liveness

    monkeypatch.setattr(liveness, "platform_default", lambda s: False)
    c = hub.login("a_staff")
    assert c.get("/api/hub/me").status_code == 404
    for s in ("hub", *PILLARS):
        hub.switch("a", s, True)
    assert c.get("/api/hub/me").status_code == 200
    hub.switch("a", "offers", None)  # back to the platform default: off
    assert c.get("/api/hub/offers").status_code == 404


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE users SET is_active = false WHERE id = :u",
        "UPDATE users SET access_expires_at = now() - interval '1 minute' WHERE id = :u",
        "UPDATE users SET role = 'AUDITOR' WHERE id = :u",
        "UPDATE feature_subscriptions SET active = false WHERE org_id = :o AND feature_key = 'hub'",
        "UPDATE organisations SET status = 'SUSPENDED' WHERE id = :o",
    ],
)
def test_a6_liveness_is_evaluated_in_sql_without_the_hook_or_a_visit(hub, sql):
    """The leaver makes no request and the flush hook never fires (a Core UPDATE): other members
    still stop seeing and messaging them on their next request (spec A6)."""
    from sqlalchemy import text

    user = hub.add_user("a", name="Quiet leaver")
    me = hub.member(hub.login(user))
    other = hub.login("b_staff")
    assert _listed(hub, other, me["id"])
    hub.db.execute(text(sql), {"u": user.id, "o": hub.orgs["a"].id})
    hub.db.commit()
    from app.features.hub.models import HubMember

    hub.db.expire_all()
    assert hub.db.query(HubMember).filter(HubMember.id == me["id"]).one().is_active is True  # the hook never ran
    assert not _listed(hub, other, me["id"])
    assert other.post("/api/hub/conversations", json={"member_id": me["id"]}).status_code == 403
    assert other.get(f"/api/hub/members/{me['id']}").status_code == 404


def test_a6_custom_role_losing_hub_access_in_sql(hub):
    from sqlalchemy import text

    role = _custom_role(hub, "a", ["hub.access"])
    user = hub.add_user("a")
    _give_role(hub, user, role)
    me = hub.member(hub.login(user))
    other = hub.login("b_staff")
    assert _listed(hub, other, me["id"])
    hub.db.execute(text("UPDATE org_roles SET permissions = '[]'::jsonb WHERE id = :r"), {"r": role.id})
    hub.db.commit()
    assert not _listed(hub, other, me["id"])


def test_ac7b_directory_pages_and_searches_by_title_and_business(hub):
    for i in range(32):
        u = hub.add_user("b", name=f"Person{i:02d}")
        c = hub.login(u)
        c.patch("/api/hub/me", json={"job_title": "Cellar hand" if i == 7 else "Staff"})
    viewer = hub.login("a_staff")
    biz = viewer.get("/api/hub/businesses").get_json()["businesses"]
    b_name = [x for x in biz if x["id"] == hub.login("b_staff").get("/api/hub/business").get_json()["id"]][0]["name"]
    first = viewer.get(f"/api/hub/members?q={b_name}").get_json()
    # the 32 above plus Ben, B's staff member whose login made the business id lookup
    assert first["total"] == 33 and len(first["members"]) == 30 and first["pages"] == 2
    second = viewer.get(f"/api/hub/members?q={b_name}&page=2").get_json()
    assert len(second["members"]) == 3
    assert not {m["id"] for m in first["members"]} & {m["id"] for m in second["members"]}
    by_title = viewer.get("/api/hub/members?q=Cellar hand").get_json()["members"]
    assert "Person07" in [m["name"] for m in by_title]
    assert all(m["job_title"] == "Cellar hand" for m in by_title)  # other businesses may have one too
