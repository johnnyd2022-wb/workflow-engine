"""Site roles are switched on for the test site only.

An admin on test can give someone a role limited to some sites. Production ignores the setting, and nothing else sets
it, so everywhere else an admin can prepare such a role but not give it to anyone.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.core.security import staff_site_roles
from app.utils.config_loader import config
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_deploy_test_mcp import APP_REF, MCP_REF, _deploy
from tests.test_staff_site_roles import _person, _role, _sites
from tests.test_staff_site_stock import switched_on  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SETTING = "SELECTED_SITE_ROLES"


@pytest.mark.parametrize(
    ("value", "production", "on"),
    [("on", False, True), (None, False, False), ("", False, False), ("off", False, False), ("on", True, False)],
)
def test_only_the_setting_turns_it_on_and_never_in_production(monkeypatch, value, production, on):
    monkeypatch.setattr(type(config), "is_production", property(lambda _self: production))
    monkeypatch.delenv(SETTING, raising=False)
    if value is not None:
        monkeypatch.setenv(SETTING, value)
    assert staff_site_roles._switched_on() is on


def test_the_test_sites_deploy_sets_it(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    app_run = next(line for line in log if line.startswith("docker run -d --name workflow-engine-test "))
    assert f"-e {SETTING}=on" in app_run


def test_no_other_script_or_image_sets_it():
    places = [*ROOT.glob("scripts/*.sh"), *ROOT.glob("ci/*"), *ROOT.glob("Dockerfile*"), *ROOT.glob("docker-compose*")]
    setters = {p.name for p in places if p.is_file() and re.search(rf"\b{SETTING}\b", p.read_text(errors="ignore"))}
    assert setters == {"deploy_test_simple.sh", "run_test.sh"}


def test_the_role_editor_is_told_whether_it_can_be_given(org, db, request):  # noqa: F811
    o, admin = org
    assert admin.get("/org/roles").get_json()["site_roles_assignable"] is False
    request.getfixturevalue("switched_on")
    assert admin.get("/org/roles").get_json()["site_roles_assignable"] is True
    shed, _bond = _sites(db, o.id)
    made = _role(admin, site_access_mode="selected", site_ids=[str(shed.id)])
    person, _email = _person(admin, made["value"])
    assert person
