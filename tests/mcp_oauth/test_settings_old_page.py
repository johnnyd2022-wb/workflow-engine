"""Saving AI assistant settings from a page left open (WB AI-ASSISTANT-SETTINGS-OLD-PAGE).

The page sent the switch and every ticked role on each save, so a save for one thing switched assistants back on, or
gave a role back its access, after somebody else had taken it away.
"""

from __future__ import annotations

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.org_role import OrgRole
from app.features.mcp_oauth.services.settings_service import shares_customer_contacts
from tests.mcp_oauth.support import bearer, mint_grant
from tests.mcp_oauth.test_settings_api import _run, _settings
from tests.test_xero_void_return_concurrency import _in_thread, _until_blocked_or_done

URL = "/api/core/mcp/settings"
ADMIN, MEMBER, SALES = "builtin:admin", "builtin:member", "builtin:sales"


def _access(db, org_id):
    row, keys = _settings(db, org_id)
    return row.enabled, keys, row.share_customer_contacts


def _save(world, body):
    return world.session("admin").put(URL, json=body)


@pytest.mark.parametrize("change", [{"share_customer_contacts": True}, {"allowed_roles": [ADMIN, MEMBER, SALES]}])
@pytest.mark.parametrize(
    ("elsewhere", "says"),
    [
        ({"enabled": False}, "Assistants are now off."),
        ({"allowed_roles": [ADMIN]}, "No longer ticked: Staff."),
    ],
    ids=["switched-off", "role-removed"],
)
def test_access_taken_away_meanwhile_is_not_given_back(world, db, elsewhere, says, change):
    world.enable(roles=["admin", "member"])
    page = world.seen(**change)
    assert _save(world, world.seen(**elsewhere)).status_code == 200
    left = _access(db, world.org.id)
    saves = db.query(AuditLog).filter_by(org_id=world.org.id, action="mcp_settings_updated").count()

    answer = _save(world, page)
    assert (answer.status_code, answer.get_json()["code"]) == (409, "assistant_access_changed")
    assert answer.get_json()["error"] == (
        f"Somebody changed these settings while you had them open. {says} Nothing was saved. The page now shows what "
        "is there, so make your change again, then save."
    )
    assert _access(db, world.org.id) == left
    assert db.query(AuditLog).filter_by(org_id=world.org.id, action="mcp_settings_updated").count() == saves
    now = answer.get_json()["now"]
    assert now == world.session("admin").get(URL).get_json(), "the page can show what is there and save again"
    assert _save(world, world.seen(**change)).status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": True, "allowed_roles": [ADMIN]},
        {"enabled": False, "allowed_roles": [ADMIN, MEMBER]},
        {"enabled": False, "allowed_roles": [ADMIN], "share_customer_contacts": True},
    ],
    ids=["switches-on", "adds-a-role", "shares-contacts"],
)
def test_a_page_from_before_this_check_cannot_widen_access(world, db, change):
    world.enable(enabled=False, roles=["admin"])
    before = _access(db, world.org.id)
    answer = _save(world, change)
    assert (answer.status_code, answer.get_json()["code"]) == (409, "reload_needed")
    assert "Reload the page" in answer.get_json()["error"]
    assert _access(db, world.org.id) == before


def test_a_page_from_before_this_check_can_still_narrow_access(world, db):
    world.enable(roles=["admin", "member"])
    assert _save(world, {"enabled": True, "allowed_roles": [ADMIN]}).status_code == 200
    assert _access(db, world.org.id) == (True, [ADMIN], False)
    assert _save(world, {"enabled": False, "allowed_roles": []}).status_code == 200
    assert _access(db, world.org.id) == (False, [], False)


def test_switching_off_goes_through_whatever_else_changed(world, db):
    """And it leaves the rest as it is now, not as the page showed it."""
    world.enable(roles=["admin", "member"])
    _grant, token, _refresh = mint_grant(db, world.users["admin"], world.client_row)
    page = world.seen(enabled=False)
    assert _save(world, world.seen(allowed_roles=[ADMIN])).status_code == 200
    assert _save(world, page).status_code == 200
    assert _access(db, world.org.id) == (False, [ADMIN], False)
    assert world.anon().get("/api/core/inventory", headers=bearer(token)).status_code == 403


@pytest.mark.parametrize("sees", [False, True], ids=["page-from-before-this-check", "page-of-today"])
def test_switching_off_goes_through_with_the_rest_of_an_out_of_date_form(world, db, sees):
    """Codex on !1072: the old page sends all it has ticked, so a role removed since stopped it switching off."""
    world.enable(roles=["admin", "member"])
    _grant, token, _refresh = mint_grant(db, world.users["admin"], world.client_row)
    form = {"enabled": False, "allowed_roles": [ADMIN, MEMBER, SALES], "share_customer_contacts": True}
    page = world.seen(**form) if sees else form
    assert _save(world, world.seen(allowed_roles=[ADMIN])).status_code == 200

    answer = _save(world, page)
    assert answer.status_code == 200, answer.get_json()
    assert _access(db, world.org.id) == (False, [ADMIN], False)
    assert answer.get_json()["notice"] == (
        "Assistants are now off. Nothing else was saved, because this page was out of date. It now shows what is there."
    )
    assert world.anon().get("/api/core/inventory", headers=bearer(token)).status_code == 403
    assert _save(world, page).status_code == 409, "already off, so this only asks for more access"


def test_a_deleted_role_never_saved_does_not_stop_assistants_being_switched_off(world, db):
    """AI-ASSISTANT-OFF-DELETED-ROLE: the settings match what the page showed, so only the role itself is wrong."""
    role = OrgRole(org_id=world.org.id, name="Short lived", base_role="production", permissions=[])
    db.add(role)
    db.commit()
    world.enable(roles=["admin"])
    _grant, token, _refresh = mint_grant(db, world.users["admin"], world.client_row)
    ticked = [ADMIN, f"custom:{role.id}"]
    page = world.seen(enabled=False, allowed_roles=ticked, share_customer_contacts=True)
    adding = world.seen(allowed_roles=ticked)
    assert world.session("admin").delete(f"/org/roles/{role.id}").status_code == 200

    refused = _save(world, adding)
    assert refused.status_code == 400, "leaving them on, the role still has to exist"
    assert _access(db, world.org.id) == (True, [ADMIN], False)
    answer = _save(world, page)
    assert answer.status_code == 200, answer.get_json()
    assert "Assistants are now off. Nothing else was saved" in answer.get_json()["notice"]
    assert _access(db, world.org.id) == (False, [ADMIN], False)
    assert world.anon().get("/api/core/inventory", headers=bearer(token)).status_code == 403


def test_one_change_leaves_the_other_settings_alone(world, db):
    world.enable(roles=["admin"])
    assert _save(world, world.seen(share_customer_contacts=True)).status_code == 200
    assert _access(db, world.org.id) == (True, [ADMIN], True)
    assert _save(world, world.seen(allowed_roles=[ADMIN, SALES])).status_code == 200
    assert _access(db, world.org.id) == (True, [ADMIN, SALES], True)
    db.rollback()
    assert shares_customer_contacts(db, world.org.id)


def test_a_role_deleted_while_the_page_was_open_is_said_in_words(world, db):
    role = OrgRole(org_id=world.org.id, name="Short lived", base_role="production", permissions=[])
    db.add(role)
    db.commit()
    key = f"custom:{role.id}"
    world.enable(roles=["admin"], extra_keys=[key])
    page = world.seen(allowed_roles=[ADMIN, MEMBER, key])
    assert world.session("admin").delete(f"/org/roles/{role.id}").status_code == 200
    answer = _save(world, page)
    assert answer.status_code == 409
    assert "No longer ticked: a deleted role." in answer.get_json()["error"]
    assert _access(db, world.org.id) == (True, [ADMIN], False)


@pytest.mark.parametrize(
    "body",
    [
        {"seen": {"enabled": True, "allowed_roles": [ADMIN], "share_customer_contacts": False}},
        {"enabled": True, "seen": {"enabled": True}},
        {
            "enabled": True,
            "seen": {"enabled": True, "allowed_roles": "builtin:admin", "share_customer_contacts": False},
        },
        {"enabled": True, "seen": []},
    ],
    ids=["nothing-changed", "part-of-what-it-saw", "roles-not-a-list", "not-an-object"],
)
def test_a_body_that_does_not_say_enough_is_refused(world, db, body):
    world.enable(enabled=False, roles=["admin"])
    assert _save(world, body).status_code == 400
    assert _access(db, world.org.id) == (False, [ADMIN], False)


def test_two_saves_at_the_same_moment_are_compared_one_after_the_other(world, db):
    from app.features.mcp_oauth.services import settings_service

    world.enable(roles=["admin", "member"])
    org_id, page = world.org.id, world.seen(share_customer_contacts=True)
    settings_service.lock_role_administration(db, org_id)
    waiting, outcome = _in_thread(lambda s: settings_service.update_settings(s, org_id, None, page))
    _until_blocked_or_done(waiting)
    assert waiting.is_alive()
    settings_service.update_settings(db, org_id, None, {"enabled": True, "allowed_roles": [ADMIN]})
    waiting.join(15)
    assert getattr(outcome.get("error"), "code", None) == "assistant_access_changed", outcome
    assert _access(db, org_id) == (True, [ADMIN], False)


def test_the_operators_command_needs_no_page(world, db):
    world.enable(enabled=False, roles=["admin"])
    org_id = world.org.id
    assert _run("enable", "--org-id", str(org_id), "--roles", "admin,sales").exit_code == 0
    assert _access(db, org_id) == (True, [ADMIN, SALES], False)
