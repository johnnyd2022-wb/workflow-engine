"""Someone limited to some sites looks after their own sign-in, and nothing else in Settings (S2S-SITES-STAFF).

Their own password, two-factor, passkeys and signing out. ``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these
tests turn it on to prove what it would open, and leave it off to prove it opens nothing."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from time import time
from uuid import UUID, uuid4

import pyotp
import pytest

from app.api.routes import auth_routes
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.user import User, UserRole
from app.core.security import two_factor_policy
from app.core.security.staff_site_endpoint_registry import ENDPOINT_COVERAGE
from app.core.security.staff_site_policy import PUBLIC_REQUESTS
from app.core.security.staff_site_scope import ACCOUNT_PAGE
from app.features.passkeys import config as passkey_config
from app.features.passkeys.models.user_passkey import UserPasskey
from app.features.passkeys.routes import manage_routes
from tests.factories import DEFAULT_TEST_PASSWORD
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_staff_site_roles import _person, _role
from tests.test_staff_site_stock import PAGE, _staff, switched_on, two_sites  # noqa: F401

RP_ID, ORIGIN = "passkeys.example", "https://app.passkeys.example"
NEW_PASSWORD = "Another-Pass-456!"
SOMEONE = uuid4()

# Everything the page needs, by the request it makes. Nothing here takes a person or a site.
OWN_SIGN_IN = [
    ("get", ACCOUNT_PAGE, None),
    ("get", "/auth/csrf-token", None),
    ("post", "/auth/change-password", {}),
    ("post", "/auth/2fa/enroll", {}),
    ("post", "/auth/2fa/enable", {}),
    ("post", "/auth/2fa/disable", {}),
    ("get", "/api/core/passkeys", None),
    ("post", "/api/core/passkeys/reauth", {}),
    ("post", "/api/core/passkeys/register/options", {}),
    ("post", "/api/core/passkeys/register", {}),
    ("patch", f"/api/core/passkeys/{SOMEONE}", {"name": "x"}),
    ("delete", f"/api/core/passkeys/{SOMEONE}", {}),
]


@pytest.fixture
def passkeys_on(flask_app):
    passkey_config.apply(flask_app.config, passkey_config.validate(RP_ID, [ORIGIN]))


@pytest.fixture
def must_enrol(monkeypatch, flask_app):
    """Two-factor asked of everyone, as it is of administrators today."""
    flask_app.config["REQUIRE_ADMIN_2FA"] = True
    for module in (two_factor_policy, auth_routes, manage_routes):
        monkeypatch.setattr(module, "two_factor_required", lambda user: user is not None)


def _send(client, method, path, body=None, **kwargs):
    return getattr(client, method)(path, **({} if body is None else {"json": body}), **kwargs)


def _refused(response):
    return response.status_code == 403 and response.get_json()["code"] == "site_scope_not_available"


def _user(db, person_id):
    db.expire_all()
    return db.get(User, UUID(str(person_id)))


def _codes(secret):
    totp = pyotp.TOTP(secret)
    return totp.at(time()), totp.at(time() + 30)


def _add_passkey(client):
    device = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    options = client.post("/api/core/passkeys/register/options", json={})
    assert options.status_code == 200, options.get_json()
    made = client.post("/api/core/passkeys/register", json={"credential": device.create(options.get_json()["options"])})
    assert made.status_code == 200, made.get_json()
    return made.get_json()["passkey"]["id"]


def _enrol_app(client):
    secret = client.post("/auth/2fa/enroll", json={}).get_json()["secret"]
    first, second = _codes(secret)
    return client.post("/auth/2fa/enable", json={"token1": first, "token2": second})


def test_the_page_holds_their_own_sign_in_and_nothing_else(two_sites, flask_app, passkeys_on, switched_on):
    _o, admin, shed, bond, _mine, _theirs = two_sites
    # Whatever else the role grants, being limited to some sites takes it away.
    staff, _, role = _staff(flask_app, admin, shed, permissions=["inventory.view", "sales.manage", "compliance.view"])
    page = staff.get(ACCOUNT_PAGE, headers=PAGE)
    assert page.status_code == 200
    html, full = page.get_data(as_text=True), admin.get(ACCOUNT_PAGE, headers=PAGE).get_data(as_text=True)
    for theirs in ('id="password-reset-form"', 'id="2fa-status-section"', "data-passkeys-card", "sidebar-logout-btn"):
        assert theirs in html and theirs in full, theirs
    # Signing out is in the sidebar and the account menu for everyone, never a card of its own here.
    assert "data-account-sign-out" not in html and html.count(">Sign out<") == full.count(">Sign out<")
    for not_theirs in (
        'id="settings-org-name"',
        'id="settings-email"',
        'id="session-timeout-input"',
        'id="settings-preferences"',
        'id="settings-billing"',
        "records-export-download",
        "data-ac-open",
        'href="/core/people"',
        'href="/core/sites"',
        'href="/core/integrations"',
    ):
        assert not_theirs not in html, not_theirs
        assert not_theirs in full, not_theirs
    assert bond.name not in html and "Link Google" not in html


def test_an_all_sites_person_keeps_the_whole_page(two_sites, flask_app, switched_on):
    _o, admin, *_ = two_sites
    _p, email = _person(admin, "member")
    html = _login(flask_app, email).get(ACCOUNT_PAGE, headers=PAGE).get_data(as_text=True)
    for part in ("settings-org-name", "session-timeout-input", "settings-preferences", "password-reset-form"):
        assert part in html, part


def test_a_click_inside_the_app_opens_it_too_and_old_addresses_lead_there(two_sites, flask_app, switched_on):
    _o, admin, shed, *_ = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    boosted = staff.get(ACCOUNT_PAGE, headers={"HX-Request": "true", "HX-Boosted": "true", "Accept": "*/*"})
    html = boosted.get_data(as_text=True)
    assert boosted.status_code == 200 and "password-reset-form" in html and "settings-org-name" not in html
    for old in ("/settings", "/workflow-engine/settings"):
        assert staff.get(old, headers=PAGE).location == ACCOUNT_PAGE
    # The way there is on the stock page.
    assert f'href="{ACCOUNT_PAGE}"' in staff.get("/core/inventory/view", headers=PAGE).get_data(as_text=True)


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("get", "/auth/settings", None),
        ("put", "/auth/settings", {"email": "new@test.com"}),
        ("get", "/auth/session-timeout", None),
        ("put", "/auth/session-timeout", {"session_timeout_minutes": 43200}),
        ("get", "/org/users", None),
        ("post", "/org/users", {"email": "x@test.com", "role": "admin"}),
        ("get", "/org/roles", None),
        ("get", "/api/core/sites", None),
        ("get", "/api/core/billing", None),
        ("get", "/api/core/export/records.zip", None),
        ("post", "/auth/google/link", {}),
        ("post", "/auth/google/unlink", {}),
    ],
)
def test_the_rest_of_settings_is_refused_behind_the_page(two_sites, db, flask_app, switched_on, method, path, body):
    _o, admin, shed, *_ = two_sites
    staff, person, _ = _staff(flask_app, admin, shed, permissions=["inventory.view", "sales.manage"])
    response = _send(staff, method, path, body)
    # 404: Google sign-in and billing addresses may not exist on this server; nothing answers either way.
    assert _refused(response) or response.status_code == 404, (response.status_code, response.get_data()[:200])
    assert _user(db, person["id"]).email == person["email"]


def test_every_address_in_that_list_is_real():
    """So a 404 above can't hide a typing mistake: each is a route the staff-site list knows and refuses."""
    for key in (
        ("auth.manage_user_settings", "GET"),
        ("auth.manage_user_settings", "PUT"),
        ("auth.manage_session_timeout", "GET"),
        ("auth.manage_session_timeout", "PUT"),
        ("billing.get_billing", "GET"),
        ("google_auth.link", "POST"),
        ("google_auth.unlink", "POST"),
        ("google_auth.set_password", "POST"),
        ("google_auth.second_factor", "POST"),
    ):
        assert ENDPOINT_COVERAGE[key] == "blocked", key


def test_they_change_their_own_password_and_only_their_own(two_sites, db, flask_app, switched_on):
    _o, admin, shed, *_ = two_sites
    staff, person, _ = _staff(flask_app, admin, shed)
    other, other_email = _person(admin, "member")
    before = _user(db, other["id"]).password_hash
    wrong = {"current_password": "Not-it-123!", "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD}
    assert staff.post("/auth/change-password", json=wrong).status_code == 400
    right = {**wrong, "current_password": DEFAULT_TEST_PASSWORD}
    # There is no way to name someone else.
    for field in ({"user_id": other["id"]}, {"email": other_email}):
        assert staff.post("/auth/change-password", json={**right, **field}).status_code == 400
    assert staff.post("/auth/change-password", json=right).status_code == 200
    assert _signs_in(flask_app, person["email"], NEW_PASSWORD)
    assert not _signs_in(flask_app, person["email"], DEFAULT_TEST_PASSWORD)
    assert _user(db, other["id"]).password_hash == before and _signs_in(flask_app, other_email, DEFAULT_TEST_PASSWORD)
    # Still signed in here, and still limited to their site.
    assert staff.get(ACCOUNT_PAGE).status_code == 200 and _refused(staff.get("/api/core/executions"))


def _signs_in(flask_app, email, password):
    client = flask_app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return client.post("/auth/login", json={"email": email, "password": password}).status_code == 200


def test_they_turn_two_factor_on_and_off(two_sites, db, flask_app, switched_on):
    _o, admin, shed, *_ = two_sites
    staff, person, _ = _staff(flask_app, admin, shed)
    done = _enrol_app(staff)
    assert done.status_code == 200 and len(done.get_json()["backup_codes"]) == 10
    assert _user(db, person["id"]).two_factor_enabled
    # The next sign-in waits for the code, and until it comes nothing here is open.
    pending = flask_app.test_client()
    pending.environ_base.update({"wsgi.url_scheme": "https", "HTTP_X_FORWARDED_PROTO": "https"})
    asked = pending.post("/auth/login", json={"email": person["email"], "password": DEFAULT_TEST_PASSWORD})
    assert asked.get_json()["requires_2fa"] is True
    for method, path, body in OWN_SIGN_IN:
        response = _send(pending, method, path, body)
        assert response.status_code == 401 or response.location == "/", (path, response.status_code)
    assert staff.post("/auth/2fa/disable", json={"password": DEFAULT_TEST_PASSWORD}).status_code == 200
    assert not _user(db, person["id"]).two_factor_enabled


def test_their_passkeys_are_theirs_alone(two_sites, db, flask_app, passkeys_on, switched_on):
    _o, admin, shed, bond, *_ = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    colleague, _, _ = _staff(flask_app, admin, bond)
    mine, theirs = _add_passkey(staff), _add_passkey(colleague)
    assert [p["id"] for p in staff.get("/api/core/passkeys").get_json()["passkeys"]] == [mine]
    assert staff.patch(f"/api/core/passkeys/{mine}", json={"name": "Shed tablet"}).status_code == 200
    assert staff.patch(f"/api/core/passkeys/{theirs}", json={"name": "Mine now"}).status_code == 404
    assert staff.delete(f"/api/core/passkeys/{theirs}", json={"password": DEFAULT_TEST_PASSWORD}).status_code == 404
    swap = staff.post("/api/core/passkeys/register/options", json={"replace_passkey_id": theirs})
    assert swap.status_code == 404
    db.expire_all()
    assert db.get(UserPasskey, UUID(theirs)).name != "Mine now"
    # The last one still needs the password.
    assert staff.delete(f"/api/core/passkeys/{mine}", json={}).status_code == 401
    assert staff.delete(f"/api/core/passkeys/{mine}", json={"password": DEFAULT_TEST_PASSWORD}).status_code == 200


def test_signing_out_ends_the_session(two_sites, flask_app, switched_on):
    _o, admin, shed, *_ = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    assert staff.post("/auth/logout").status_code == 200
    assert staff.get("/api/core/passkeys").status_code == 401 and staff.get(ACCOUNT_PAGE).location == "/"


@pytest.mark.parametrize("with_passkey", [False, True])
def test_told_to_set_up_two_factor_they_can_finish_and_do_nothing_else_first(
    two_sites, flask_app, passkeys_on, must_enrol, switched_on, with_passkey
):
    """The gate sends them to Settings. Before this, Settings sent them on to the stock page, which the gate sent back."""
    _o, admin, shed, *_ = two_sites
    # must_enrol asks the admin too, so theirs is done first.
    assert _enrol_app(admin).status_code == 200
    staff, _, _ = _staff(flask_app, admin, shed)
    for path in ("/core/inventory/view", "/core/dashboard", "/core/people"):
        assert staff.get(path, headers=PAGE).location == two_factor_policy.ENROLLMENT_PAGE, path
    boosted = staff.get("/core/inventory/view", headers={"HX-Request": "true", "HX-Boosted": "true"})
    assert boosted.headers["HX-Redirect"] == two_factor_policy.ENROLLMENT_PAGE
    assert staff.get(two_factor_policy.ENROLLMENT_PAGE, headers=PAGE).status_code == 200
    for path in ("/api/core/inventory", "/api/core/sites/choices", "/api/core/executions"):
        assert staff.get(path).get_json()["code"] == two_factor_policy.ENROLLMENT_REQUIRED_CODE, path
    # The gate leaves these open for someone enrolling; being limited to some sites still shuts them.
    for path in ("/auth/settings", "/auth/session-timeout"):
        assert _refused(staff.get(path)), path
    # Starting isn't finishing.
    assert staff.post("/auth/2fa/enroll", json={}).status_code == 200
    assert staff.post("/auth/2fa/enable", json={"token1": "000000", "token2": "111111"}).status_code == 400
    assert staff.get("/api/core/inventory").status_code == 403
    if with_passkey:
        _add_passkey(staff)
    else:
        assert _enrol_app(staff).status_code == 200
    assert staff.get("/core/dashboard", headers=PAGE).location == "/core/inventory/view"
    assert staff.get("/api/core/inventory").status_code == 200
    assert _refused(staff.get("/api/core/executions"))
    # And it can't be undone while it is asked of them.
    off = staff.post("/auth/2fa/disable", json={"password": DEFAULT_TEST_PASSWORD})
    if with_passkey:
        [passkey] = staff.get("/api/core/passkeys").get_json()["passkeys"]
        off = staff.delete(f"/api/core/passkeys/{passkey['id']}", json={"password": DEFAULT_TEST_PASSWORD})
    assert off.status_code == 403 and off.get_json()["code"] == "two_factor_required"


def test_the_gate_sends_people_to_a_page_this_role_can_open():
    assert two_factor_policy.ENROLLMENT_PAGE.split("?")[0] == ACCOUNT_PAGE


def test_what_they_can_open_follows_their_role_while_they_are_signed_in(two_sites, db, flask_app, switched_on):
    o, admin, shed, bond, *_ = two_sites
    staff, person, role = _staff(flask_app, admin, shed)
    role_id, person_id = UUID(role["id"]), UUID(person["id"])

    def page():
        return staff.get(ACCOUNT_PAGE, headers=PAGE)

    # Moved to another site: their account is the same.
    db.query(OrgRoleSite).filter(OrgRoleSite.role_id == role_id).update({"site_id": bond.id})
    db.commit()
    assert page().status_code == 200 and "settings-org-name" not in page().get_data(as_text=True)
    # No sites left: shut out of everything but signing out, as any broken role is.
    db.query(OrgRoleSite).filter(OrgRoleSite.role_id == role_id).delete()
    db.commit()
    for method, path, body in OWN_SIGN_IN:
        response = _send(staff, method, path, body)
        assert response.status_code == 403 and response.get_json()["code"] == "site_scope_invalid", path
    # Every site: the whole page, and the profile behind it.
    db.query(User).filter(User.id == person_id).update({User.custom_role_id: None, User.role: UserRole.MEMBER})
    db.commit()
    assert "settings-org-name" in page().get_data(as_text=True)
    assert staff.get("/auth/settings").status_code == 200
    # Limited again: narrowed on the very next request, page and API.
    db.add(OrgRoleSite(org_id=o.id, role_id=role_id, site_id=shed.id))
    db.query(User).filter(User.id == person_id).update({User.custom_role_id: role_id})
    db.commit()
    assert "settings-org-name" not in page().get_data(as_text=True) and _refused(staff.get("/auth/settings"))
    # Switched off as a person: signed out.
    db.query(User).filter(User.id == person_id).update({User.is_active: False})
    db.commit()
    assert staff.get("/api/core/passkeys").status_code == 401 and page().status_code != 200


def test_with_the_gate_off_their_account_stays_shut_too(two_sites, db, flask_app, passkeys_on):
    _o, admin, shed, *_ = two_sites
    role = _role(admin, site_access_mode="selected", site_ids=[str(shed.id)])
    person, email = _person(admin, "member")
    db.query(User).filter(User.id == UUID(person["id"])).update({User.custom_role_id: UUID(role["id"])})
    db.commit()
    staff = _login(flask_app, email)
    for method, path, body in OWN_SIGN_IN:
        assert _refused(_send(staff, method, path, body, headers=PAGE)), path
    assert staff.post("/auth/logout").status_code == 200


def test_the_list_above_is_everything_this_opened(flask_app):
    """Matched against the live routes, so a new request opened for this page has to be listed and tested here."""
    adapter = flask_app.url_map.bind("localhost")
    listed = {(adapter.match(path, method=method.upper())[0], method.upper()) for method, path, _ in OWN_SIGN_IN}
    scoped = {key for key, value in ENDPOINT_COVERAGE.items() if value == "scoped"}
    assert listed <= scoped
    assert {key for key in scoped - listed if key[0].startswith(("auth.", "passkeys.", "core.settings"))} == {
        ("auth.get_current_user", "GET")
    }
    assert ("auth.logout", "POST") in PUBLIC_REQUESTS
    # An AI assistant signed in as them can't reach any of it: these are outside what a token may call.
    assert not {key for key in flask_app.extensions.get("mcp_operations", ()) if key[0] in {e for e, _ in listed}}
