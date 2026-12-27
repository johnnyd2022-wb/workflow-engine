"""Hub's two-bar shell: bar 1 offers the same workspaces as the side rail it replaces, bar 2 Hub's sections."""

from __future__ import annotations

import re

import pytest

from app.core.db.models.org_role import OrgRole
from app.core.db.models.user import UserRole


def _workspaces(page: str) -> list[tuple[str, str]]:
    bar = re.search(r'<nav class="hub-ws" aria-label="Workspaces">(.*?)</nav>', page, re.S).group(1)
    return re.findall(r'<a href="([^"]+)" class="hub-ws__link" data-hub-workspace="(\w+)"', bar)


def _rail(page: str) -> list[tuple[str, str]]:
    """(href, key) for each workspace the side rail shows; the rail calls Home "dashboard"."""
    rail = re.search(r'<aside class="sidebar" id="sidebar">(.*?)</aside>', page, re.S).group(1)
    links = re.findall(r'<a href="([^"]+)" class="nav-link[^"]*" data-nav-section="(\w+)"', rail)
    return [(href, "home" if key == "dashboard" else key) for href, key in links]


def _hub_only_user(hub):
    role = OrgRole(org_id=hub.orgs["a"].id, name="Hub only", base_role="member", permissions=["hub.access"])
    hub.db.add(role)
    hub.db.commit()
    user = hub.add_user("a", UserRole.MEMBER, "Hana")
    user.custom_role_id = role.id
    hub.db.commit()
    return user


@pytest.mark.parametrize("who", ["a_admin", "a_staff", "a_sales", "hub_only"])
def test_bar_one_offers_the_side_rails_workspaces(hub, who):
    user = _hub_only_user(hub) if who == "hub_only" else who
    page = hub.login(user).get("/hub").get_data(as_text=True)
    assert _workspaces(page) == _rail(page)
    workspaces = [key for _, key in _workspaces(page)]
    assert workspaces[0] == "home" and workspaces[-1] == "settings"
    if who == "hub_only":
        assert workspaces == ["home", "settings"]
    else:
        assert "production" not in workspaces and len(workspaces) <= 4
    sheet = re.search(r'<nav class="hub-wslist" aria-label="Workspaces">(.*?)</nav>', page, re.S).group(1)
    assert re.findall(r'data-hub-workspace="(\w+)"', sheet) == workspaces
    assert re.findall(r'data-hub-workspace="(\w+)" aria-current="page"', page) == ["home", "home"]


def test_bar_one_names_the_org_and_bar_two_holds_the_sections(hub):
    page = hub.login("a_staff").get("/hub/groups").get_data(as_text=True)
    assert hub.orgs["a"].name in re.search(r'<header class="hub-top.*?</header>', page, re.S).group(0)
    sections = re.search(r'<nav class="hub-sections[^>]*aria-label="Hub"[^>]*>(.*?)</nav>', page, re.S).group(1)
    assert re.findall(r'data-hub-nav="(\w+)"', sections) == [
        "feed",
        "offers",
        "members",
        "dms",
        "groups",
        "events",
        "stories",
    ]
    assert re.findall(r'aria-current="page" data-hub-nav="(\w+)"', sections) == ["groups"]
    assert "data-hub-nav" not in re.search(r'<header class="hub-top.*?</header>', page, re.S).group(0)
