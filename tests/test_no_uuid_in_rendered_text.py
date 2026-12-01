"""No UUID in what a person reads (AUDIT-NAME-AS-ID, .agents/conventions.md "IDs, not names").

Ids may travel in APIs, URLs and ``data-*`` attributes. They must never reach page text, the
attributes a person sees or hears (title, aria-label, alt, placeholder) or a PDF's text. This
renders every registered page (``app.ui.page_registry.PAGES``, the list the sidebar and the
boosted-navigation e2e test walk) as a signed-in admin, and builds the NP3 register PDF from
records whose ids are real UUIDs, then scans the output.

Client-rendered text is held to the same rule by the blocking semgrep rule
``ui-text-falls-back-to-id`` (.semgrep/rules/ids-not-names.yml).
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.db.models.organisation import Organisation
from app.core.db.models.user import UserRole
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.ui.page_registry import PAGES
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.uuid_text import pdf_uuids, visible_uuids

# Pages whose path needs an id have no page to render without seeding one; the docket has its own
# test (tests/test_site_transfers.py::test_docket_names_the_stock_without_showing_ids).
STATIC_PAGES = [page.path for page in PAGES if "<" not in page.path]


def test_the_scanner_finds_ids_in_text_and_read_out_attributes_but_not_in_data_or_scripts():
    uid = str(uuid4())
    assert visible_uuids(f"<p>Lot {uid}</p>") == [f"text: {uid}"]
    assert visible_uuids(f'<button title="{uid}">x</button>') == [f"<button title>: {uid}"]
    assert visible_uuids(f'<img alt="{uid.upper()}">') == [f"<img alt>: {uid.upper()}"]
    assert (
        visible_uuids(
            f'<a href="/core/lots/{uid}" data-id="{uid}" id="row-{uid}">Gin</a>'
            f"<script>var id = '{uid}';</script><style>/* {uid} */</style>"
        )
        == []
    )


@pytest.fixture
def admin(db, flask_app):  # noqa: F811
    org = OrganisationFactory()
    email = f"uuid-text-{uuid4()}@test.com"
    UserRepository(db).create_user(
        org_id=org.id,
        email=email,
        password_hash=AuthService.hash_password(DEFAULT_TEST_PASSWORD),
        role=UserRole.ADMIN,
        is_active=True,
    )
    FeatureSubscriptionRepository(db).grant(org.id, "compliant")
    db.commit()
    client = flask_app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    assert client.post("/auth/login", json={"email": email, "password": DEFAULT_TEST_PASSWORD}).status_code == 200
    yield client
    db.rollback()
    db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
    db.commit()


def test_no_registered_page_shows_a_uuid(admin):
    rendered, leaks = 0, {}
    for path in STATIC_PAGES:
        response = admin.get(path)
        if response.status_code != 200 or not response.mimetype.startswith("text/html"):
            continue  # a feature this org lacks, or a redirect: not a page this admin sees
        rendered += 1
        found = visible_uuids(response.get_data(as_text=True))
        if found:
            leaks[path] = found
    assert leaks == {}
    # Guard the guard: if sign-in or the registry broke, nothing would render and nothing would leak.
    assert rendered >= len(STATIC_PAGES) // 2, f"only {rendered} of {len(STATIC_PAGES)} pages rendered"


def _np3_audit_with_ids() -> dict:
    """An audit shaped like ``build_np3_audit_rows`` builds it, ids included where it carries them."""
    record_id, user_id, file_id, source_id = (str(uuid4()) for _ in range(4))
    return {
        "org_name": "Uuid Text Distillery",
        "verification": {"date": "2026-12-02", "verifier": "Verifier", "location": "Site"},
        "rows": [
            {
                "category": "Documentation and record keeping",
                "control_id": "documentation-record-keeping",
                "topic": "Keep records",
                "requirement_summary": "Keep accurate records.",
                "state": "ready",
                "history": [
                    {
                        "id": record_id,
                        "title": "Daily review",
                        "record_type": "attestation",
                        "status": "complete",
                        "created_at": "2026-12-02T08:30:00Z",
                        "created_by_user_id": user_id,
                        "signed_off_by": "Operations manager",
                        "how_we_meet": "The register is reviewed before production starts.",
                        "evidence_fields": {"review_result": "No gaps found"},
                        "files": [{"id": file_id, "file_name": "review.txt", "mime_type": "text/plain"}],
                    }
                ],
                "derived_evidence": [
                    {"title": "Batch record", "detail": "Recorded in Core.", "source_refs": [source_id]}
                ],
            }
        ],
    }


def test_np3_register_pdf_shows_no_ids():
    from app.features.compliant.np3_evidence_pdf import build_np3_evidence_register_pdf

    audit = _np3_audit_with_ids()
    pdf = build_np3_evidence_register_pdf(audit, [])
    assert pdf_uuids(pdf) == []
    # Guard the guard: the scanner reads this PDF's text, and the text it reads names the record.
    from io import BytesIO

    from pypdf import PdfReader

    assert "Daily review" in "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages)
