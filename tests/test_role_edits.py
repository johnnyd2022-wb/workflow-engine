"""An admin's old page can't give a role, or a person, back access another admin removed
(WB ROLE-EDIT-SAVES-WHOLE-FORM)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.db.models.audit_log import AuditLog
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_custom_roles import _login, org, seen  # noqa: F401 -- fixture re-export
from tests.test_staff_site_roles import _person, _role, _sites

THREE = ["inventory.view", "sales.record", "sales.view"]
TWO = ["inventory.view", "sales.view"]


@pytest.fixture
def admins(org, flask_app):  # noqa: F811
    """Two admins of one organisation, each signed in."""
    _, first = org
    _, email = _person(first, "admin")
    return first, _login(flask_app, email)


@pytest.fixture
def role(admins):
    return _role(admins[0], base_role="sales", permissions=THREE, description="Weekends")


def now(admin, role):
    return next(r for r in admin.get("/org/roles").get_json()["custom_roles"] if r["id"] == role["id"])


def save(admin, role, shown=None, **changes):
    body = {**changes, "seen": seen(shown)} if shown else changes
    return admin.patch(f"/org/roles/{role['id']}", json=body)


def whole_form(role, **changes):
    """What a page from before this change sends: every field, and no word of what it saw."""
    return {**seen(role), **changes}


def test_a_rename_leaves_a_removed_permission_removed(admins, role):
    first, second = admins
    assert save(first, role, role, permissions=TWO).status_code == 200
    assert save(second, role, role, name="Cellar team").status_code == 200
    after = now(first, role)
    assert (after["name"], after["permissions"]) == ("Cellar team", TWO)


def test_a_rename_writes_nothing_about_access(org, db, admins):  # noqa: F811
    site, _ = _sites(db, org[0].id)
    role = _role(admins[0], site_access_mode="selected", site_ids=[str(site.id)])

    def grants():
        """The rows with the transaction that wrote each, so writing the same grants again shows."""
        db.rollback()
        found = text("SELECT site_id, xmin::text FROM org_role_sites WHERE role_id = :role")
        return db.execute(found, {"role": role["id"]}).all()

    before = grants()
    assert len(before) == 1
    assert save(admins[0], role, name=f"New {uuid4()}").status_code == 200
    assert grants() == before


def test_a_page_from_before_this_change_cannot_restore_a_permission(admins, role):
    first, second = admins
    assert save(first, role, role, permissions=TWO).status_code == 200
    refused = second.patch(f"/org/roles/{role['id']}", json=whole_form(role, name="Cellar team"))
    assert (refused.status_code, refused.get_json()["code"]) == (409, "reload_needed")
    after = now(first, role)
    assert (after["name"], after["permissions"]) == (role["name"], TWO)
    # Nobody changed what the role can do since that page opened: its rename still saves.
    assert second.patch(f"/org/roles/{role['id']}", json=whole_form(after, name="Cellar team")).status_code == 200


@pytest.mark.parametrize("missing", ["permissions", "site_access_mode", "site_ids"])
def test_changing_access_needs_all_that_was_seen(admins, role, missing):
    body = {"permissions": [*THREE, "production.view"], "seen": {**seen(role), missing: None}}
    refused = admins[0].patch(f"/org/roles/{role['id']}", json=body)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "reload_needed")
    assert now(admins[0], role)["permissions"] == THREE


def test_the_refusal_says_what_changed_and_what_it_is_now(admins, role):
    first, second = admins
    assert save(first, role, role, permissions=["inventory.view", "production.view"]).status_code == 200
    refused = save(second, role, role, permissions=[*THREE, "compliance.view"])
    body = refused.get_json()
    assert (refused.status_code, body["code"]) == (409, "role_access_changed")
    assert body["now"] == {
        "permissions": ["inventory.view", "production.view"],
        "site_access_mode": "all",
        "site_ids": [],
    }
    assert "Removed: “" in body["error"] and "Added: “" in body["error"] and "Nothing was saved" in body["error"]
    assert "sales.view" not in body["error"], "it names permissions in words"


def test_changing_sites_does_not_bring_back_a_permission(org, db, admins):  # noqa: F811
    """What a role can do is its permissions and its sites together."""
    first, second = admins
    here, there = _sites(db, org[0].id)
    role = _role(first, permissions=TWO, site_access_mode="selected", site_ids=[str(here.id)])
    assert save(first, role, role, permissions=["sales.view"]).status_code == 200
    assert save(second, role, role, site_ids=[str(here.id), str(there.id)]).status_code == 409
    after = now(first, role)
    assert (after["permissions"], after["site_ids"]) == (["sales.view"], [str(here.id)])


def test_a_site_taken_away_is_not_given_back(org, db, admins):  # noqa: F811
    first, second = admins
    here, there = _sites(db, org[0].id)
    both = sorted([str(here.id), str(there.id)])
    role = _role(first, permissions=TWO, site_access_mode="selected", site_ids=both)
    assert save(first, role, role, site_ids=[str(here.id)]).status_code == 200
    # The old page, then a new page that opened before the change: neither restores the site.
    assert second.patch(f"/org/roles/{role['id']}", json=whole_form(role, name="Shop")).status_code == 409
    refused = save(second, role, role, site_access_mode="all", site_ids=[])
    assert refused.status_code == 409 and "site access" in refused.get_json()["error"]
    assert now(first, role)["site_ids"] == [str(here.id)]


def test_a_name_somebody_else_changed_is_not_overwritten_unseen(admins, role):
    first, second = admins
    assert save(first, role, role, name="Tasting room").status_code == 200
    refused = save(second, role, role, name="Cellar team")
    assert refused.get_json()["now"] == {"name": "Tasting room"}
    assert save(second, role, now(second, role), name="Cellar team").status_code == 200


def test_two_admins_saving_at_the_same_moment(admins, role, db):
    """Each takes away a different permission. One is refused, never both half applied."""
    wanted = [["inventory.view", "sales.view"], ["sales.record", "sales.view"]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda job: save(job[0], role, role, permissions=job[1]), zip(admins, wanted)))
    codes = [a.status_code for a in answers]
    assert sorted(codes) == [200, 409]
    assert now(admins[0], role)["permissions"] == wanted[codes.index(200)]
    logged = db.query(AuditLog).filter(AuditLog.entity_id == UUID(role["id"]), AuditLog.action == "update").count()
    assert logged == 1


def test_a_person_given_another_role_meanwhile_is_not_changed_unseen(admins, role):
    """A person has a role and no permissions of their own, so the role is all that can go stale."""
    first, second = admins
    person, _ = _person(first, role["value"])
    url = f"/org/users/{person['id']}"
    assert first.patch(url, json={"role": "member", "seen": {"role": role["value"]}}).status_code == 200
    refused = second.patch(url, json={"role": "sales", "seen": {"role": role["value"]}})
    assert refused.status_code == 409
    assert refused.get_json()["now"] == {"role": "member"} and role["name"] in refused.get_json()["error"]
    assert second.patch(url, json={"role": "sales", "seen": {"role": "member"}}).status_code == 200


def _days(number):
    return (datetime.now(UTC) + timedelta(days=number)).date().isoformat()


def _shown(admin, person):
    """What the People page shows of this person now, and sends back as ``seen``."""
    row = next(p for p in admin.get("/org/users").get_json()["users"] if p["id"] == person["id"])
    return {field: row[field] for field in ("role", "access_expires_at")}


def _audit(admin, person, day, shown=None):
    body = {"role": "auditor", "access_expires_at": day}
    return admin.patch(f"/org/users/{person['id']}", json={**body, "seen": shown} if shown else body)


def test_a_second_admin_cannot_push_out_the_first_end_date_unseen(admins):
    """AUDITOR-EXPIRY-CONCURRENT-ASSIGNMENT: both see a Staff member, and both make them an auditor."""
    first, second = admins
    person, _ = _person(first, "member")
    both_saw = _shown(first, person)
    assert _audit(first, person, _days(2), both_saw).status_code == 200
    given = _shown(first, person)

    refused = _audit(second, person, _days(30), both_saw)
    assert refused.status_code == 409
    body = refused.get_json()
    assert body["now"]["role"] == "auditor"
    assert datetime.fromisoformat(body["now"]["access_expires_at"]) == datetime.fromisoformat(
        given["access_expires_at"]
    )
    assert "Their role and end date are now Auditor, until" in body["error"]
    assert "(they were Staff, no end date)" in body["error"]
    assert _shown(first, person) == given
    # Having seen it, they may choose another; and choosing the same one is no conflict.
    assert _audit(second, person, _days(30), {**given, **body["now"]}).status_code == 200
    assert _audit(first, person, _days(30), given).status_code == 200


def test_a_date_changed_meanwhile_is_not_overwritten_though_the_role_is_the_same(admins):
    first, second = admins
    person, _ = _person(first, "member")
    assert _audit(first, person, _days(30), _shown(first, person)).status_code == 200
    long = _shown(first, person)
    assert _audit(first, person, _days(2), long).status_code == 200
    assert _audit(second, person, _days(40), long).status_code == 409


def test_a_page_from_before_this_check_cannot_change_an_end_date(admins):
    first, second = admins
    person, _ = _person(first, "member")
    # Nothing to overwrite, so an open page still works during the deploy.
    assert _audit(first, person, _days(2), {"role": "member"}).status_code == 200
    given = _shown(first, person)
    for old_page in (None, {"role": "auditor"}):
        refused = _audit(second, person, _days(30), old_page)
        assert refused.status_code == 409
        assert refused.get_json()["code"] == "reload_needed" and "already ends on" in refused.get_json()["error"]
    assert _audit(second, person, _days(30), {"role": "member"}).status_code == 409  # the old page of the two admins
    assert _shown(first, person) == given
    # The rest of what an old page does is untouched.
    assert (
        second.patch(f"/org/users/{person['id']}", json={"role": "sales", "seen": {"role": "auditor"}}).status_code
        == 200
    )
    assert _shown(first, person)["access_expires_at"] == given["access_expires_at"]


def test_two_admins_making_an_auditor_at_the_same_moment(admins, db):
    person, _ = _person(admins[0], "member")
    saw = _shown(admins[0], person)
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda job: _audit(job[0], person, job[1], saw), zip(admins, (_days(2), _days(30)))))
    codes = [a.status_code for a in answers]
    assert sorted(codes) == [200, 409]
    kept = answers[codes.index(200)].get_json()["user"]["access_expires_at"]
    assert datetime.fromisoformat(_shown(admins[0], person)["access_expires_at"]) == datetime.fromisoformat(kept)


@pytest.mark.parametrize("junk", ["soon", "2026-13-01T00:00:00Z", 5, {}])
def test_an_end_date_that_was_never_shown_is_refused(admins, junk):
    person, _ = _person(admins[0], "member")
    assert _audit(admins[0], person, _days(2), {"role": "member", "access_expires_at": junk}).status_code == 400


def test_another_organisations_role_is_not_described(admins, role, db, flask_app):  # noqa: F811
    from tests.test_compliant_routes import _admin_client

    other, outsider = _admin_client(db, flask_app)
    try:
        answer = save(outsider, role, role, permissions=TWO)
        assert answer.status_code == 404 and "now" not in answer.get_json()
    finally:
        from app.core.db.models.organisation import Organisation
        from tests.dag_traversal_helpers import clear_org_synthetic_data

        clear_org_synthetic_data(db, other.id)
        db.query(Organisation).filter(Organisation.id == other.id).delete(synchronize_session=False)
        db.commit()
