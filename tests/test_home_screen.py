"""biz-e added to a phone's home screen: its icon, its name, and that it opens full screen."""

# ruff: noqa: F811 -- fixture re-exports
import struct

import pytest
from flask import render_template

from app.features.phone_app import home_screen
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401


def _phone(app):
    client = app.test_client()
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return client


def _png_size(body):
    assert body[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", body[16:24])


def test_a_signed_out_phone_gets_the_manifest_and_every_icon_in_it(flask_app):
    client = _phone(flask_app)
    response = client.get("/manifest.webmanifest")
    assert (response.status_code, response.mimetype) == (200, "application/manifest+json")
    manifest = response.get_json(force=True)
    assert (manifest["display"], manifest["start_url"], manifest["scope"]) == ("standalone", "/", "/")
    assert {i["purpose"] for i in manifest["icons"]} == {"any", "maskable"}
    for icon in manifest["icons"]:
        found = client.get(icon["src"])
        assert found.status_code == 200
        assert "x".join(map(str, _png_size(found.data))) == icon["sizes"]


@pytest.mark.parametrize(("environment", "name"), [("production", "biz-e"), ("test", "biz-e test")])
def test_the_test_site_says_so_under_its_icon(flask_app, monkeypatch, environment, name):
    monkeypatch.setattr(home_screen.config, "environment", environment)
    client = _phone(flask_app)
    assert client.get("/manifest.webmanifest").get_json(force=True)["short_name"] == name


def test_the_guide_and_its_tags_are_on_the_settings_page(db, flask_app):
    _, client = _admin_client(db, flask_app)
    page = client.get("/core/settings").get_data(as_text=True)
    assert "Add to Home Screen" in page and "Add to Home screen" in page  # Apple's words, then Chrome's
    for tag in ('rel="manifest"', 'rel="apple-touch-icon"', "viewport-fit=cover", "apple-mobile-web-app-capable"):
        assert page.count(tag) == 1, tag
    # The test site is behind Cloudflare's sign-in, and a manifest is fetched without cookies unless told.
    assert 'crossorigin="use-credentials"' in page.split('rel="manifest"')[1].split(">")[0]


def test_the_landing_page_can_be_installed_but_stays_inside_the_notch(flask_app):
    with flask_app.test_request_context("/"):  # app/app.py serves it, outside the factory
        page = render_template("landing.html")
    assert page.count('rel="manifest"') == 1 and page.count('name="viewport"') == 1
    assert "viewport-fit" not in page


def test_the_manifest_leaves_the_session_alone(db, flask_app):
    """Fetched with cookies, so it must not be stored for others, count as activity or need a live session."""
    org, client = _admin_client(db, flask_app)
    with client.session_transaction() as session:
        session["last_activity_at"] = before = "2020-01-01T00:00:00+00:00"
    response = client.get("/manifest.webmanifest")
    assert (response.status_code, response.mimetype) == (200, "application/manifest+json")
    assert "public" not in response.headers["Cache-Control"]
    with client.session_transaction() as session:
        assert session["last_activity_at"] == before


def test_our_android_app_is_not_told_to_install_what_is_already_open(db, flask_app):
    _, client = _admin_client(db, flask_app)
    inside = client.get("/core/settings", headers={"User-Agent": "Mozilla/5.0 BizEApp/1.0 (nz.bize.app.test)"})
    assert inside.status_code == 200 and "home-screen-title" not in inside.get_data(as_text=True)
