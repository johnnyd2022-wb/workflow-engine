"""AUDIT-CONNECT: a private link opens one frozen copy of the evidence pack, and nothing else.

This is a public door into a business's records, so most of these tests try to get round it.
"""

import hashlib
import json
import logging
from datetime import timedelta
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from pypdf import PdfReader

from app.api.routes.auth_routes import limiter
from app.core.db.models.api_idempotency_key import ApiIdempotencyKey
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.user import User, UserRole
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.core.utils.time import utc_now
from app.features.audit_pack.models.evidence_pack_link import EvidencePackLink
from app.features.audit_pack.services import links
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory

API = "/api/compliant/audit-links"
SCOPE_NOTE = "The scope register is reviewed before every verification."


@pytest.fixture(scope="module")
def flask_app():
    from app.api.app_factory import create_app

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    return app


@pytest.fixture(autouse=True)
def _no_rate_limit():
    was = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was


def _client(app):
    client = app.test_client()
    client.environ_base.update({"wsgi.url_scheme": "https", "HTTP_X_FORWARDED_PROTO": "https"})
    return client


def _sign_in(app, db, org_id, role=UserRole.ADMIN):
    email = f"audit-link-{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org_id,
        email=email,
        password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
        role=role,
        is_active=True,
    )
    db.commit()
    client = _client(app)
    assert client.post("/auth/login", json={"email": email, "password": DEFAULT_TEST_PASSWORD}).status_code == 200
    return client


def _business(app, db):
    org_id = OrganisationFactory().id
    FeatureSubscriptionRepository(db).grant(org_id, "compliant")
    db.commit()
    client = _sign_in(app, db, org_id)
    settings = {"enabled": True, "settings": {"food_control_programme": "np3"}}
    assert client.put("/api/compliant/profile", json=settings).status_code == 200
    _attest(client, SCOPE_NOTE)
    return org_id, client


def _attest(client, words):
    answer = client.post(
        "/api/compliant/np3-audit/attestations",
        json={
            "control_id": "registration-scope",
            "how_we_meet": words,
            "confirmed": True,
            "review_interval_months": 6,
        },
    )
    assert answer.status_code == 201


@pytest.fixture
def business(db, flask_app):
    return _business(flask_app, db)


@pytest.fixture
def auditor(flask_app):
    return _client(flask_app)


def _copy(client, *, check=True):
    made = client.post(API, json={})
    assert made.status_code == 201, made.get_json()
    link_id = made.get_json()["link"]["id"]
    if check:
        assert client.get(f"{API}/{link_id}/file").status_code == 200
    return link_id


def _share(client, link_id=None, **body):
    link_id = link_id or _copy(client)
    answer = client.post(f"{API}/{link_id}/share", json={"confirmed": True, **body})
    assert answer.status_code == 201, answer.get_json()
    page, token = answer.get_json()["path"].split("#")
    assert page == "/audit-pack"
    return link_id, token


def _details(client, token):
    return client.post("/audit-pack/details", json={"token": token})


def _file(client, token, **more):
    return client.post("/audit-pack/file", data={"token": token, **more})


def _row(db, link_id):
    db.expire_all()
    return db.query(EvidencePackLink).filter(EvidencePackLink.id == UUID(link_id)).one()


def _change(db, link_id, **values):
    db.query(EvidencePackLink).filter(EvidencePackLink.id == UUID(link_id)).update(values)
    db.commit()


def _text(pdf):
    return " ".join(" ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages).split())


def _assert_shut(client, token):
    assert _details(client, token).status_code == 404
    assert _file(client, token).status_code == 404


# ---- what a link does ----


def test_a_link_opens_the_copy_that_was_checked(db, business, auditor):
    _org_id, client = business
    link_id = _copy(client, check=False)
    checked = client.get(f"{API}/{link_id}/file").data
    _link_id, token = _share(client, link_id)

    opened = _file(auditor, token)

    assert opened.status_code == 200 and opened.mimetype == "application/pdf"
    assert opened.data == checked
    assert SCOPE_NOTE in _text(opened.data)
    assert opened.headers["Content-Disposition"] == 'inline; filename="food-safety-evidence-pack.pdf"'
    saved = _file(auditor, token, save="1")
    assert saved.headers["Content-Disposition"].startswith("attachment;") and saved.data == checked


def test_the_copy_is_the_pack_the_download_gives(db, business, auditor):
    _org_id, client = business
    _link_id, token = _share(client)
    downloaded = client.get("/api/compliant/np3-audit?format=pdf")
    assert downloaded.headers["Content-Disposition"] == "attachment; filename=np3-verification-evidence.pdf"

    def without_time(pdf):
        words = _text(pdf)
        return words[words.index("Organisation:") :]

    assert without_time(_file(auditor, token).data) == without_time(downloaded.data)


def test_later_changes_never_reach_a_shared_copy(db, business, auditor):
    _org_id, client = business
    _link_id, token = _share(client)
    before = _file(auditor, token).data
    _attest(client, "Written after the link was sent.")
    assert "Written after the link was sent." in _text(client.get("/api/compliant/np3-audit?format=pdf").data)
    assert _file(auditor, token).data == before


def test_the_auditor_is_told_five_things_and_no_ids(db, business, auditor):
    org_id, client = business
    link_id, token = _share(client, label="Secret note about the auditor")
    answer = _details(auditor, token)
    assert set(answer.get_json()) == {"business_name", "copied_at", "expires_at", "pages", "size_bytes"}
    body = answer.get_data(as_text=True)
    assert str(org_id) not in body and link_id not in body and "Secret note" not in body


def test_nothing_is_shared_until_a_link_is_made(db, business):
    org_id, client = business
    assert client.get(API).get_json() == {"links": []}
    link_id = _copy(client)
    row = _row(db, link_id)
    assert row.token_hash is None and row.expires_at is None
    assert client.get(API).get_json() == {"links": []}


# ---- the token ----


def test_only_a_hash_of_the_token_is_kept_anywhere(db, business):
    org_id, client = business
    link_id = _copy(client)
    answer = client.post(f"{API}/{link_id}/share", json={"confirmed": True}, headers={"Idempotency-Key": uuid4().hex})
    token = answer.get_json()["path"].split("#")[1]
    assert len(token) == 43
    row = _row(db, link_id)
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert row.label is None

    kept = [r.response_json or "" for r in db.query(ApiIdempotencyKey).filter(ApiIdempotencyKey.org_id == org_id)]
    kept += [json.dumps(r.meta_data, default=str) for r in _audit(db, org_id)]
    assert not [text for text in kept if token in text or row.token_hash in text]
    assert token not in client.get(API).get_data(as_text=True)
    assert row.token_hash not in client.get(API).get_data(as_text=True)


def _audit(db, org_id):
    return db.query(AuditLog).filter(AuditLog.org_id == org_id).all()


def test_the_token_is_in_no_log_line(db, business, auditor, capfd, caplog):
    _org_id, client = business
    caplog.set_level(logging.DEBUG)
    link_id, token = _share(client)
    _details(auditor, token)
    _file(auditor, token)
    client.post(f"{API}/{link_id}/cancel", json={})
    _assert_shut(auditor, token)
    written = capfd.readouterr()
    logged = written.out + written.err + caplog.text
    assert "audit_pack_link_refused" in logged  # the capture works, so the next line means something
    assert token not in logged


def test_a_token_in_the_address_is_never_read(db, business, auditor):
    _org_id, client = business
    _link_id, token = _share(client)
    for path in ("/audit-pack/details", "/audit-pack/file"):
        assert auditor.get(f"{path}?token={token}").status_code == 405
        assert auditor.post(f"{path}?token={token}").status_code == 404
    assert auditor.get(f"/audit-pack?token={token}").data == auditor.get("/audit-pack").data


def test_a_copy_becomes_one_link_only(db, business, auditor):
    _org_id, client = business
    link_id, token = _share(client)
    again = client.post(f"{API}/{link_id}/share", json={"confirmed": True})
    assert again.status_code == 409 and "path" not in again.get_json()
    assert _details(auditor, token).status_code == 200


# ---- links that don't work all look the same ----


def test_every_link_that_does_not_work_looks_the_same(db, business, auditor):
    _org_id, client = business
    ended_id, ended = _share(client)
    _change(db, ended_id, expires_at=utc_now() - timedelta(seconds=1))
    cancelled_id, cancelled = _share(client)
    client.post(f"{API}/{cancelled_id}/cancel", json={})
    draft = _copy(client)
    wrong = "A" * 43
    tokens = [ended, cancelled, wrong, "", "short", "x" * 3000, "é" * 43, draft, "../../etc/passwd", ended + "\n"]

    def shape(response):
        headers = {k: v for k, v in response.headers if k not in ("X-Request-ID", "Content-Security-Policy")}
        headers.pop("Content-Security-Policy-Report-Only", None)
        return response.status_code, response.data, headers

    details = [shape(_details(auditor, token)) for token in tokens]
    files = [shape(_file(auditor, token)) for token in tokens]
    assert details[0][0] == 404 and files[0][0] == 404
    assert all(one == details[0] for one in details)
    assert all(one == files[0] for one in files)
    for body in (None, [], 3, {"token": None}, {"token": 5}, {"token": [ended]}, {"token": {"a": 1}}, {}):
        assert shape(auditor.post("/audit-pack/details", json=body)) == details[0]
    assert shape(auditor.post("/audit-pack/details", data="not json")) == details[0]


def test_cancelling_works_straight_away_and_wipes_the_copy(db, business, auditor):
    _org_id, client = business
    link_id, token = _share(client)
    assert _file(auditor, token).status_code == 200
    answer = client.post(f"{API}/{link_id}/cancel", json={})
    assert answer.status_code == 200 and answer.get_json()["link"]["state"] == "cancelled"
    _assert_shut(auditor, token)
    row = _row(db, link_id)
    assert row.content is None and row.open_count == 1
    assert client.post(f"{API}/{link_id}/cancel", json={}).status_code == 200
    assert client.get(f"{API}/{link_id}/file").status_code == 404
    assert client.post(f"{API}/{link_id}/share", json={"confirmed": True}).status_code == 409


def test_a_link_cancelled_between_the_check_and_the_read_gives_nothing(db, business, auditor, monkeypatch):
    """The PDF is read by the same statement that checks the link still works."""
    _org_id, client = business
    link_id, token = _share(client)
    found = links._find

    def then_cancelled(session, given):
        row = found(session, given)
        _change(db, link_id, cancelled_at=utc_now(), content=None)
        return row

    monkeypatch.setattr(links, "_find", then_cancelled)
    assert _file(auditor, token).status_code == 404
    assert _row(db, link_id).open_count == 0


def test_a_link_ends_on_time_and_its_copy_is_dropped(db, business, auditor):
    _org_id, client = business
    link_id, token = _share(client, days=1)
    _change(db, link_id, expires_at=utc_now() + timedelta(minutes=1))
    assert _details(auditor, token).status_code == 200
    _change(db, link_id, expires_at=utc_now())
    _assert_shut(auditor, token)
    assert client.get(API).get_json()["links"][0]["state"] == "ended"
    assert _row(db, link_id).content is None


@pytest.mark.parametrize("status", [s for s in OrganisationStatus if s != OrganisationStatus.ACTIVE])
def test_a_business_that_is_not_open_shares_nothing(db, business, auditor, status):
    org_id, client = business
    _link_id, token = _share(client)
    db.query(Organisation).filter(Organisation.id == org_id).update({"status": status})
    db.commit()
    _assert_shut(auditor, token)


def test_a_business_without_compliance_shares_nothing(db, business, auditor):
    org_id, client = business
    _link_id, token = _share(client)
    FeatureSubscriptionRepository(db).revoke(org_id, "compliant")
    db.commit()
    _assert_shut(auditor, token)
    assert client.get(API).status_code == 404
    assert client.post(API, json={}).status_code == 404


def test_closing_the_account_cancels_every_link(db, business, auditor):
    from app.features.account_closure import service as closure

    org_id, client = business
    link_id, token = _share(client)
    draft = _copy(client)
    admin = db.query(User).filter(User.org_id == org_id).one()
    admin.two_factor_enabled = True
    db.commit()
    name = db.query(Organisation.name).filter(Organisation.id == org_id).scalar()
    closure.close_org(db, admin, confirm_name=name, second_factor_ok=True)
    row = _row(db, link_id)
    assert row.cancelled_at is not None and row.content is None
    assert db.query(EvidencePackLink).filter(EvidencePackLink.id == UUID(draft)).count() == 0
    # Reopening doesn't bring it back.
    db.query(Organisation).filter(Organisation.id == org_id).update({"status": OrganisationStatus.ACTIVE})
    db.commit()
    _assert_shut(auditor, token)


# ---- a link is not a way in ----


def test_a_link_makes_no_session_and_opens_no_other_page(db, business, auditor):
    _org_id, client = business
    link_id, token = _share(client)
    for response in (auditor.get("/audit-pack"), _details(auditor, token), _file(auditor, token)):
        assert response.status_code == 200
        assert "Set-Cookie" not in response.headers
    bearer = {"Authorization": f"Bearer {token}"}
    for path in (API, f"{API}/{link_id}/file", "/api/compliant/np3-audit?format=pdf", "/api/compliant/overview"):
        assert auditor.get(path).status_code == 401
        assert auditor.get(path, headers=bearer).status_code == 401
    assert auditor.get(f"/compliant/nz-alcohol/food-safety/audit-links/{link_id}/preview").status_code in (302, 401)


def test_two_businesses_links_never_cross(db, flask_app, business, auditor):
    org_id, client = business
    other_id, other = _business(flask_app, db)
    link_id, token = _share(client)
    _other_link, other_token = _share(other)
    names = dict(db.query(Organisation.id, Organisation.name).filter(Organisation.id.in_([org_id, other_id])).all())
    assert _details(auditor, token).get_json()["business_name"] == names[org_id]
    assert _details(auditor, other_token).get_json()["business_name"] == names[other_id]

    assert other.get(f"{API}/{link_id}/file").status_code == 404
    assert other.post(f"{API}/{link_id}/share", json={"confirmed": True}).status_code == 409
    assert other.post(f"{API}/{link_id}/cancel", json={}).status_code == 404
    assert other.get(f"/compliant/nz-alcohol/food-safety/audit-links/{link_id}/preview").status_code == 404
    assert link_id not in other.get(API).get_data(as_text=True)
    assert _details(auditor, token).status_code == 200


def test_being_signed_in_elsewhere_changes_nothing(db, flask_app, business):
    """Another business's admin follows the link: they get the link's pack, and no more than anyone else."""
    _org_id, client = business
    _other_id, other = _business(flask_app, db)
    link_id, token = _share(client)
    assert _file(other, token).data == client.get(f"{API}/{link_id}/file").data
    client.post(f"{API}/{link_id}/cancel", json={})
    _assert_shut(client, token)  # even its own business


def test_a_customer_portal_session_is_kept_apart(db, business, auditor):
    """The portal's own rule, unchanged: with its cookie, nothing outside the portal answers."""
    _org_id, client = business
    _link_id, token = _share(client)
    auditor.set_cookie("__Host-contract_portal_session", "x" * 43, secure=True)
    assert _details(auditor, token).status_code == _file(auditor, token).status_code == 403


@pytest.mark.parametrize("role", [r for r in UserRole if r not in (UserRole.ADMIN, UserRole.COMPLIANCE)])
def test_only_people_who_manage_compliance_can_touch_links(db, flask_app, business, role):
    org_id, client = business
    link_id, _token = _share(client)
    draft = _copy(client)
    person = _sign_in(flask_app, db, org_id, role)
    preview = f"/compliant/nz-alcohol/food-safety/audit-links/{draft}/preview"
    answers = [
        person.get(API),
        person.post(API, json={}),
        person.get(f"{API}/{draft}/file"),
        person.post(f"{API}/{draft}/share", json={"confirmed": True}),
        person.post(f"{API}/{link_id}/cancel", json={}),
        person.get(preview),
    ]
    assert [a.status_code for a in answers] == [403] * 6
    page = person.get("/compliant/nz-alcohol/food-safety")
    if page.status_code == 200:
        assert "data-audit-share" not in page.get_data(as_text=True)


def test_the_compliance_role_can(db, flask_app, business, auditor):
    org_id, _client_ = business
    person = _sign_in(flask_app, db, org_id, UserRole.COMPLIANCE)
    _link_id, token = _share(person)
    assert _details(auditor, token).status_code == 200


def test_making_and_cancelling_need_the_csrf_token_and_opening_does_not(db, flask_app, business, auditor):
    _org_id, client = business
    link_id, token = _share(client)
    draft = _copy(client)
    flask_app.config["WTF_CSRF_ENABLED"] = True
    try:
        for path in (API, f"{API}/{draft}/share", f"{API}/{link_id}/cancel"):
            assert client.post(path, json={"confirmed": True}).status_code == 400
        assert _details(auditor, token).status_code == 200
        assert _file(auditor, token).status_code == 200
    finally:
        flask_app.config["WTF_CSRF_ENABLED"] = False


# ---- making one ----


def test_a_copy_must_be_opened_and_confirmed_before_it_is_shared(db, business):
    _org_id, client = business
    link_id = _copy(client, check=False)
    refused = client.post(f"{API}/{link_id}/share", json={"confirmed": True})
    assert refused.status_code == 409 and "Open the pack" in refused.get_json()["error"]
    client.get(f"/compliant/nz-alcohol/food-safety/audit-links/{link_id}/preview")
    assert client.post(f"{API}/{link_id}/share", json={"confirmed": True}).status_code == 409
    client.get(f"{API}/{link_id}/file")
    for body in ({}, {"confirmed": False}, {"confirmed": "true"}):
        assert client.post(f"{API}/{link_id}/share", json=body).status_code == 400
    assert _row(db, link_id).token_hash is None


@pytest.mark.parametrize("days", [0, -1, 91, 3650, "14", 1.5, None, True])
def test_the_length_has_limits(db, business, days):
    _org_id, client = business
    link_id = _copy(client)
    assert client.post(f"{API}/{link_id}/share", json={"confirmed": True, "days": days}).status_code == 400
    assert _row(db, link_id).token_hash is None


@pytest.mark.parametrize(("body", "days"), [({}, 14), ({"days": 1}, 1), ({"days": 90}, 90)])
def test_the_length_chosen_is_the_length_given(db, business, body, days):
    _org_id, client = business
    link_id, _token = _share(client, **body)
    row = _row(db, link_id)
    assert row.expires_at - row.shared_at == timedelta(days=days)


def test_the_preview_is_the_auditors_own_page(db, business, auditor):
    _org_id, client = business
    link_id = _copy(client)
    page = client.get(f"/compliant/nz-alcohol/food-safety/audit-links/{link_id}/preview")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Nothing is shared yet" in html and f"{API}/{link_id}/file" in html
    _link_id, token = _share(client, link_id)
    told = _details(auditor, token).get_json()
    assert told["business_name"] in html and told["copied_at"][:19] in html


def test_unshared_copies_do_not_pile_up_or_go_stale(db, business):
    org_id, client = business
    first = _copy(client)
    second = _copy(client)
    assert client.get(f"{API}/{first}/file").status_code == 404
    _change(db, second, created_at=utc_now() - timedelta(hours=25))
    assert client.post(f"{API}/{second}/share", json={"confirmed": True}).status_code == 409


def test_there_is_a_most_you_can_have_working(db, business, monkeypatch):
    _org_id, client = business
    monkeypatch.setattr(links, "MAX_LIVE_LINKS", 1)
    first, _token = _share(client)
    second = _copy(client)
    assert client.post(f"{API}/{second}/share", json={"confirmed": True}).status_code == 409
    client.post(f"{API}/{first}/cancel", json={})
    _share(client, second)


def test_a_pack_too_big_to_hold_is_refused(db, business, monkeypatch):
    _org_id, client = business
    monkeypatch.setattr(links, "MAX_COPY_BYTES", 100)
    answer = client.post(API, json={})
    assert answer.status_code == 413 and "Download it" in answer.get_json()["error"]


# ---- what is recorded, and what the outside sees ----


def test_openings_are_counted_and_nothing_about_the_auditor_is_kept(db, business, auditor):
    org_id, client = business
    link_id, token = _share(client)
    auditor.get("/audit-pack")
    _details(auditor, token)
    assert _row(db, link_id).open_count == 0  # looking at the page, or a link scanner, isn't an opening
    auditor.environ_base.update({"REMOTE_ADDR": "203.0.113.9", "HTTP_USER_AGENT": "AuditorBrowser/1"})
    _file(auditor, token)
    first = _row(db, link_id).first_opened_at
    _file(auditor, token, save="1")
    row = _row(db, link_id)
    assert row.open_count == 2 and row.first_opened_at == first and row.last_opened_at >= first
    seen = client.get(API).get_json()["links"][0]
    assert seen["open_count"] == 2 and seen["last_opened_at"]
    everything = str([getattr(row, c.key) for c in EvidencePackLink.__table__.columns if c.key != "content"])
    assert "203.0.113.9" not in everything and "AuditorBrowser" not in everything
    actions = [entry.action for entry in _audit(db, org_id)]
    assert "evidence_pack_link_shared" in actions


def test_nothing_is_cached_indexed_framed_or_referred(db, business, auditor):
    _org_id, client = business
    link_id, token = _share(client)
    outside = [auditor.get("/audit-pack"), _details(auditor, token), _file(auditor, token), _file(auditor, "x")]
    for response in outside:
        assert "no-store" in response.headers["Cache-Control"]
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert "noindex" in response.headers["X-Robots-Tag"]
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    for response in (client.get(API), client.get(f"{API}/{link_id}/file")):
        assert "no-store" in response.headers["Cache-Control"]


def test_the_page_runs_no_analytics(auditor):
    html = auditor.get("/audit-pack").get_data(as_text=True).lower()
    assert html.count("<script") == 1 and "/audit-pack/static/open.js" in html
    for word in ("posthog", "faro", "telemetry", "rum", "csrf"):
        assert word not in html


@pytest.mark.parametrize("path", ["/audit-pack/details", "/audit-pack/file"])
def test_guessing_is_slowed_down(auditor, path):
    limiter.enabled = True
    limiter.reset()
    try:
        answers = [auditor.post(path, json={"token": "C" * 43}).status_code for _ in range(21)]
    finally:
        limiter.reset()
        limiter.enabled = False
    assert answers == [404] * 20 + [429]


def test_a_huge_body_is_refused(auditor):
    assert _file(auditor, "x" * 100_000).status_code in (404, 413)
    assert _details(auditor, "x" * 100_000).status_code in (404, 413)


def test_the_export_leaves_out_the_hash_and_the_copy():
    from app.features.data_export.service import EXCLUDED_COLUMNS

    assert {("evidence_pack_links", "token_hash"), ("evidence_pack_links", "content")} <= set(EXCLUDED_COLUMNS)


def test_lookups_name_the_business_themselves(db, business, flask_app):
    """Not only through the app-wide tenant filter: with it off, another business's id still finds nothing."""
    from app.core.security.tenant_scope import unscoped
    from app.features.audit_pack.repositories.link_repo import EvidencePackLinkRepository

    org_id, client = business
    link_id, _token = _share(client)
    other_id = OrganisationFactory().id
    db.commit()
    repo, now = EvidencePackLinkRepository(db), utc_now()
    with unscoped():
        assert repo.find_link(org_id, UUID(link_id)) is not None
        assert repo.find_link(other_id, UUID(link_id)) is None
        assert repo.shared(other_id, 20) == [] and repo.live_count(other_id, now) == 0
        assert repo.cancel(other_id, UUID(link_id), now) is False
        assert repo.open_copy(other_id, UUID(link_id), now) is None
