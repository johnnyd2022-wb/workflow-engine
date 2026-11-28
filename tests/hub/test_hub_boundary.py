"""Cross-cutting Hub guarantees (spec AC9, AC32, AC33, AC34, AC39, AC40, A2/A22, migration data step)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.hub.conftest import offer_payload

ROOT = Path(__file__).resolve().parents[2]


def test_ac34_no_operational_data_from_another_org_in_any_hub_get(hub, flask_app):
    """Seed org A's operational records, then walk every Hub GET as a member of org B."""
    from tests.factories import ExecutionFactory, InventoryItemFactory, ProcessFactory

    org_a = hub.orgs["a"].id
    secret_item = InventoryItemFactory(org_id=org_a, name="Secret Botanical Blend ZX9")
    process = ProcessFactory(org_id=org_a, name="Secret Recipe Workflow QQ7")
    execution = ExecutionFactory(org_id=org_a, process_id=process.id)
    hub.db.commit()
    a = hub.login("a_admin")
    a.post("/api/hub/offers", json=offer_payload())
    a.post("/api/hub/posts", json={"kind": "update", "body": "Public news"})
    a.post("/api/hub/events", json={"title": "Open day", "kind": "visit", "starts_at": "2030-01-01T10:00:00+00:00"})
    b = hub.login("b_staff")
    needles = [
        secret_item.name,
        process.name,
        str(secret_item.id),
        str(process.id),
        str(execution.id),
        str(org_a),
        hub.users["a_admin"].email,
    ]
    rules = [
        r
        for r in flask_app.url_map.iter_rules()
        if r.endpoint.startswith(("hub_api.", "hub_pages.")) and "GET" in r.methods
    ]
    seen = 0
    for rule in rules:
        if rule.arguments:
            continue
        body = b.get(rule.rule).data.decode()
        seen += 1
        for needle in needles:
            assert needle not in body, (rule.rule, needle)
    # Detail routes with real ids too.
    biz = b.get("/api/hub/businesses").get_json()["businesses"]
    a_biz = [x for x in biz if x["id"] != b.get("/api/hub/business").get_json()["id"]][0]
    for path in (f"/api/hub/businesses/{a_biz['id']}", f"/api/hub/offers?business={a_biz['id']}"):
        body = b.get(path).data.decode()
        for needle in needles:
            assert needle not in body, (path, needle)
    assert seen > 20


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


def test_ac33_csrf_enforced_on_writes(hub):
    hub.app.config["WTF_CSRF_ENABLED"] = True
    try:
        c = hub.login("a_staff")
        assert c.post("/api/hub/posts", json={"kind": "update", "body": "x"}).status_code == 400
        assert c.post("/api/hub/reports", json={}).status_code == 400
    finally:
        hub.app.config["WTF_CSRF_ENABLED"] = False


def test_ac33_every_write_route_reads_a_typed_body_or_takes_none():
    source = (ROOT / "app/features/hub/routes/api.py").read_text()
    assert "request.get_json" not in source and "request.json" not in source
    assert "read_service_json" not in source


def test_ac32_rate_limits_are_declared_and_enforced(hub):
    from app.features.hub.routes import api

    for name, limit in (
        ("create_post", api.LIMIT_POST),
        ("create_post_comment", api.LIMIT_COMMENT),
        ("send_message", api.LIMIT_DM),
        ("create_report", api.LIMIT_REPORT),
        ("create_order_request", api.LIMIT_ORDER),
        ("create_group", api.LIMIT_PROPOSAL),
    ):
        assert limit
    api.limiter.enabled = True
    try:
        c = hub.login("a_staff")
        statuses = [c.post("/api/hub/posts", json={"kind": "update", "body": f"p{i}"}).status_code for i in range(31)]
        assert statuses[:30] == [201] * 30 and statuses[30] == 429
        other = hub.login("a_sales")  # per person, not per business
        assert other.post("/api/hub/posts", json={"kind": "update", "body": "ok"}).status_code == 201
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
