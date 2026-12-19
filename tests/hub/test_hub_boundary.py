"""Cross-cutting Hub guarantees (spec AC9, AC32, AC33, AC34, AC39, AC40, A2/A22, migration data step)."""

from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

import pytest

from tests.hub.conftest import offer_payload

ROOT = Path(__file__).resolve().parents[2]


def test_ac34_no_operational_data_from_another_org_in_any_hub_get(hub, flask_app, platform_admin):
    """Walk the real route map with org A records as an ordinary viewer from org B."""
    from tests.factories import ExecutionFactory, InventoryItemFactory, ProcessFactory
    from tests.hub.test_hub_stories import _published

    org_a = hub.orgs["a"].id
    secret_item = InventoryItemFactory(org_id=org_a, name="Secret Botanical Blend ZX9")
    process = ProcessFactory(org_id=org_a, name="Secret Recipe Workflow QQ7")
    execution = ExecutionFactory(org_id=org_a, process_id=process.id)
    hub.db.commit()

    a, b = hub.login("a_admin"), hub.login("b_staff")
    moderator = hub.login(platform_admin)
    member = hub.member(a)
    offer = _created(a, "/offers", offer_payload())
    _created(b, "/offers", offer_payload(title="A different business's offer"))
    post = _created(a, "/posts", {"kind": "update", "body": "Public news"})
    event = _created(a, "/events", {"title": "Open day", "kind": "visit", "starts_at": "2030-01-01T10:00:00+00:00"})
    group = _created(a, "/groups", {"name": f"Bottling {uuid4()}", "category": "interest"})
    assert moderator.post(f"/api/hub/groups/{group['id']}/decision", json={"approve": True}).status_code == 200
    colleague = hub.member(hub.login("a_sales"))
    conversation = _created(a, "/conversations", {"member_id": colleague["id"]})
    _created(a, f"/conversations/{conversation['id']}/messages", {"body": "Private order planning"})
    story = _published(hub, platform_admin)

    needles = [
        secret_item.name,
        process.name,
        str(secret_item.id),
        str(process.id),
        str(execution.id),
        str(org_a),
        hub.users["a_admin"].email,
        "Private order planning",
    ]
    ids = {
        "business_id": member["business"]["id"],
        "member_id": member["id"],
        "offer_id": offer["id"],
        "post_id": post["id"],
        "event_id": event["id"],
        "group_id": group["id"],
        "story_id": story["id"],
        "slug": story["slug"],
        "conversation_id": conversation["id"],
    }
    refused = {
        "hub_api.offer_image": 404,  # manual offers have no published photo
        "hub_api.list_business_members": 403,
        "hub_api.get_conversation": 404,
        "hub_api.list_moderation_reports": 403,
        "hub_api.list_moderation_audit": 403,
        "hub_pages.moderation_page": 404,
    }
    used_ids = set()
    for rule in flask_app.url_map.iter_rules():
        is_hub = rule.endpoint.startswith(("hub_api.", "hub_pages.")) or rule.endpoint == "hub_public.public_story_page"
        if not is_hub or "GET" not in rule.methods:
            continue
        assert rule.arguments <= ids.keys(), rule
        used_ids.update(rule.arguments)
        path = _route_path(rule, ids)
        response = b.get(path)
        assert response.status_code == refused.get(rule.endpoint, 200), (path, response.status_code)
        for needle in needles:
            assert needle not in response.get_data(as_text=True), (path, needle)
    assert used_ids == ids.keys()
    filtered = b.get("/api/hub/offers", query_string={"business": ids["business_id"]})
    assert filtered.status_code == 200
    assert [row["id"] for row in filtered.get_json()["offers"]] == [offer["id"]]
    for needle in needles:
        assert needle not in filtered.get_data(as_text=True), needle


def _route_path(rule, ids):
    return re.sub(r"<(?:[^:>]+:)?([^>]+)>", lambda m: ids[m[1]], rule.rule)


def _created(client, path, body):
    response = client.post(f"/api/hub{path}", json=body)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def test_ac6_member_cards_have_no_account_fields(hub):
    a_me = hub.member(hub.login("a_admin"))
    b = hub.login("b_staff")
    card = b.get(f"/api/hub/members/{a_me['id']}").get_json()
    assert set(card) <= {"id", "name", "job_title", "initials", "active", "business", "bio", "me", "can_message"}
    assert set(card["business"]) <= {"id", "name", "tagline", "region", "industry", "initials", "active"}
    row = b.get("/api/hub/members").get_json()["members"][0]
    assert set(row) <= {"id", "name", "job_title", "initials", "active", "business"}


def test_ac5_business_profile_edit_is_own_org_and_https_only(hub):
    a = hub.login("a_admin")
    assert (
        a.patch("/api/hub/business", json={"tagline": "Small batch", "website": "https://example.nz"}).status_code
        == 200
    )
    assert a.patch("/api/hub/business", json={"website": "javascript:alert(1)"}).status_code == 400
    assert a.patch("/api/hub/business", json={"website": "http://example.nz"}).status_code == 400
    b_biz = hub.login("b_staff").get("/api/hub/business").get_json()["id"]
    # There is no route that edits another business: the only edit route is your own.
    assert hub.login("b_staff").get(f"/api/hub/businesses/{b_biz}").get_json()["can_edit"] is True
    assert a.get(f"/api/hub/businesses/{b_biz}").get_json()["can_edit"] is False


def test_ac33_csrf_enforced_on_every_write(hub, monkeypatch):
    client = hub.login("a_admin")
    monkeypatch.setitem(hub.app.config, "WTF_CSRF_ENABLED", True)
    writes = {"POST", "PATCH", "PUT", "DELETE"}
    for rule in hub.app.url_map.iter_rules():
        if not rule.endpoint.startswith(("hub_api.", "hub_pages.", "hub_public.")):
            continue
        if not rule.methods & writes:
            continue
        path = _route_path(rule, dict.fromkeys(rule.arguments, str(uuid4())))
        for method in sorted(rule.methods & writes):
            response = client.open(path, method=method, json={})
            assert response.status_code == 400, (method, path, response.status_code)
            assert response.get_json()["code"] == "csrf", (method, path)


def test_ac33_every_write_route_reads_a_typed_body_or_takes_none():
    source = (ROOT / "app/features/hub/routes/api.py").read_text()
    assert "request.get_json" not in source and "request.json" not in source
    assert "read_service_json" not in source


RATE_CASES = {
    "create_post": ("/posts", "LIMIT_POST", 30, 201, 201),
    "toggle_post_reaction": ("/posts/{post_id}/reactions", "LIMIT_COMMENT", 60, 200, 200),
    "create_post_comment": ("/posts/{post_id}/comments", "LIMIT_COMMENT", 60, 201, 201),
    "start_conversation": ("/conversations", "LIMIT_DM", 60, 201, 201),
    "send_message": ("/conversations/{conversation_id}/messages", "LIMIT_DM", 60, 201, 201),
    "create_order_request": ("/offers/{offer_id}/order-requests", "LIMIT_ORDER", 20, 201, 201),
    "create_event": ("/events", "LIMIT_POST", 30, 201, 201),
    "create_group": ("/groups", "LIMIT_PROPOSAL", 5, 201, 409),
    "create_report": ("/reports", "LIMIT_REPORT", 20, 201, 409),
}


def test_ac32_covers_all_declared_limits():
    source = (ROOT / "app/features/hub/routes/api.py").read_text()
    # Compare pairs since multiple endpoints intentionally share a quota size.
    assert set(re.findall(r"@limiter.limit\((LIMIT_\w+),[^\n]*\)\ndef (\w+)", source)) == {
        (case[1], name) for name, case in RATE_CASES.items()
    }


@pytest.mark.parametrize("endpoint", RATE_CASES)
def test_ac32_rate_limits_are_enforced(hub, endpoint):
    from app.features.hub.routes import api

    client, other = hub.login("a_staff"), hub.login("b_staff")
    member = hub.member(other)
    post = _created(other, "/posts", {"kind": "update", "body": "Open day"})
    offer = _created(other, "/offers", offer_payload())
    conversation = _created(client, "/conversations", {"member_id": member["id"]})
    bodies = {
        "create_post": {"kind": "update", "body": "Open day"},
        "toggle_post_reaction": {"kind": "like"},
        "create_post_comment": {"body": "Count me in"},
        "start_conversation": {"member_id": member["id"]},
        "send_message": {"body": "Hello"},
        "create_order_request": {"quantity": 1},
        "create_event": {"title": "Open day", "kind": "visit", "starts_at": "2030-01-01T10:00:00+00:00"},
        "create_group": {"name": f"Bottling {uuid4()}", "category": "interest"},
        "create_report": {"target_type": "post", "target_id": post["id"], "reason": "spam"},
    }
    path, limit, quota, created, repeated = RATE_CASES[endpoint]
    assert getattr(api, limit).split()[0] == str(quota)
    path = path.format(post_id=post["id"], offer_id=offer["id"], conversation_id=conversation["id"])
    api.limiter.enabled = True
    try:
        statuses = [client.post(f"/api/hub{path}", json=bodies[endpoint]).status_code for _ in range(quota + 1)]
        assert statuses == [created, *([repeated] * (quota - 1)), 429]
        if endpoint == "create_post":
            another = hub.login("a_sales")
            another.environ_base["REMOTE_ADDR"] = client.environ_base["REMOTE_ADDR"]
            assert another.post(f"/api/hub{path}", json=bodies[endpoint]).status_code == 201
    finally:
        api.limiter.enabled = False
        api.limiter.reset()


_SELECTOR_SPLIT = re.compile(r",(?![^()]*\))")


def _selectors(css: str):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    buf, out, stack = "", [], []
    for ch in css:
        if ch == "{":
            head = buf.strip()
            if head.startswith("@media") or head.startswith("@supports"):
                stack.append("at")
            elif head.startswith("@keyframes") or (stack and stack[-1] == "kf"):
                stack.append("kf")
            else:
                stack.append("rule")
                if not (len(stack) > 1 and stack[-2] == "kf"):
                    out.append(head)
            buf = ""
        elif ch == "}":
            stack.pop() if stack else None
            buf = ""
        elif ch == ";":
            buf = ""
        else:
            buf += ch
    return [s.strip() for head in out for s in _SELECTOR_SPLIT.split(head)]


def test_ac9_every_hub_glass_rule_is_scoped_under_hub():
    css = (ROOT / "app/features/hub/frontend/static/hub-glass.css").read_text()
    selectors = _selectors(css)
    assert len(selectors) > 100
    bad = [s for s in selectors if not re.search(r"(^|[\s>+~])(\S*)?\.hub(?![\w-])", s)]
    assert bad == []


def test_ac9_scope_check_catches_an_unscoped_rule():
    assert _selectors(".hub .x{a:b} body{c:d}") == [".hub .x", "body"]
    assert not re.search(r"(^|[\s>+~])(\S*)?\.hub(?![\w-])", ".hub-card")


def test_ac9_only_hub_templates_link_the_glass_sheet():
    hits = [p for p in (ROOT / "app").rglob("*.html") if "hub-glass.css" in p.read_text(errors="ignore")]
    assert hits and all("features/hub/" in str(p) for p in hits)


def test_ac40_public_story_escapes_text(hub, platform_admin):
    admin = hub.login(platform_admin)
    biz = hub.login("a_admin").get("/api/hub/business").get_json()["id"]
    story = admin.post(
        "/api/hub/stories",
        json={
            "business_id": biz,
            "title": "<script>alert(1)</script>",
            "body": "<img src=x onerror=alert(1)>",
            "visibility": "public",
        },
    ).get_json()
    admin.post(f"/api/hub/stories/{story['id']}/request-approval")
    hub.login("a_admin").post(f"/api/hub/stories/{story['id']}/decision", json={"approve": True})
    admin.post(f"/api/hub/stories/{story['id']}/publish")
    html = hub.client().get(f"/stories/{story['slug']}").data.decode()
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert "<img src=x" not in html


def test_ac40_hub_scripts_never_write_html_from_data():
    for name in ("hub-core.js", "hub-pages.js"):
        js = (ROOT / "app/features/hub/frontend/static" / name).read_text()
        assert "innerHTML" not in js and "outerHTML" not in js and "insertAdjacentHTML" not in js, name
        assert "document.write" not in js


def test_hub_002_grants_hub_permissions_to_custom_roles_but_not_auditor_based(db):
    """Run hub_002's upgrade and downgrade for real, inside a transaction that is rolled back."""
    import importlib.util
    import json
    from uuid import uuid4

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import text

    from tests.factories import OrganisationFactory

    spec = importlib.util.spec_from_file_location("hub_002", ROOT / "app/core/db/migrations/versions/hub_002.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    org = OrganisationFactory()
    db.commit()
    conn = db.connection()
    outer = conn.begin_nested()
    try:
        roles = {}
        for name, base, perms in (
            ("member", "member", ["production.view"]),
            ("already", "member", ["hub.access"]),
            ("auditor", "auditor", ["production.view"]),
        ):
            rid = uuid4()
            roles[name] = rid
            conn.execute(
                text(
                    "INSERT INTO org_roles (id, org_id, name, base_role, permissions, site_access_mode, created_at, updated_at) "
                    "VALUES (:id, :org, :name, :base, CAST(:perms AS jsonb), 'all', now(), now())"
                ),
                {"id": rid, "org": org.id, "name": f"r-{name}-{rid.hex[:6]}", "base": base, "perms": json.dumps(perms)},
            )

        def perms(name):
            return conn.execute(text("SELECT permissions FROM org_roles WHERE id = :id"), {"id": roles[name]}).scalar()

        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            assert sorted(perms("member")) == ["hub.access", "hub.manage", "hub.publish", "production.view"]
            assert sorted(perms("already")) == ["hub.access", "hub.manage", "hub.publish"]  # no duplicate
            assert perms("auditor") == ["production.view"]  # founder: no Hub for Auditors
            migration.downgrade()
            assert perms("member") == ["production.view"]
            assert perms("already") == []
            assert perms("auditor") == ["production.view"]
    finally:
        outer.rollback()


def test_hub_models_are_not_tenant_scoped_by_design():
    from app.core.db.models.tenant_mixin import TenantScoped
    from app.features.hub import models

    for name in models.__all__:
        assert not issubclass(getattr(models, name), TenantScoped), name
        assert "org_id" in getattr(models, name).__table__.c, name


def test_membership_hook_marks_member_inactive_on_deactivation(hub):
    from app.features.hub.models import HubMember

    user = hub.add_user("a")
    hub.member(hub.login(user))
    user.is_active = False
    hub.db.commit()
    hub.db.expire_all()
    assert hub.db.query(HubMember).filter(HubMember.user_id == user.id).one().is_active is False


@pytest.mark.parametrize("cmd", ["grant", "switch"])
def test_ac39_cli_grants_admin_and_sets_switches(hub, cmd):
    from click.testing import CliRunner

    from app.cli import cli
    from app.features.hub.models import HubAuditEvent, HubPlatformAdmin

    runner = CliRunner()
    user = hub.users["a_staff"]
    if cmd == "grant":
        assert hub.db.get(HubPlatformAdmin, user.id) is None  # off by default
        out = runner.invoke(cli, ["hub", "grant-admin", "--email", user.email])
        assert out.exit_code == 0, out.output
        hub.db.expire_all()
        assert hub.db.get(HubPlatformAdmin, user.id) is not None
        assert hub.member(hub.login("a_staff"))["is_platform_admin"] is True
        out = runner.invoke(cli, ["hub", "revoke-admin", "--email", user.email])
        assert out.exit_code == 0
        hub.db.expire_all()
        assert hub.db.get(HubPlatformAdmin, user.id) is None
    else:
        org = str(hub.orgs["a"].id)
        out = runner.invoke(cli, ["hub", "switch", "--org-id", org, "--switch", "offers", "--off"])
        assert out.exit_code == 0, out.output
        assert "offers   off" in out.output
        assert hub.login("a_staff").get("/api/hub/offers").status_code == 404
        runner.invoke(cli, ["hub", "switch", "--org-id", org, "--switch", "offers", "--default"])
        assert hub.login("a_staff").get("/api/hub/offers").status_code == 200
        assert runner.invoke(cli, ["hub", "switch", "--org-id", org, "--switch", "nope", "--on"]).exit_code != 0
    hub.db.expire_all()
    assert (
        hub.db.query(HubAuditEvent)
        .filter(HubAuditEvent.org_id == hub.orgs["a"].id, HubAuditEvent.actor_label == "cli")
        .count()
        >= 1
    )
