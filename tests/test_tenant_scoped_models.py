"""Every table that belongs to an organisation is behind the automatic filter (WB TENANT-SCOPE-MISSING-TABLES)."""

from uuid import uuid4

import pytest

import app.app  # noqa: F401 -- loads every feature's models
from app.core.db.models.feature_subscription import FeatureSubscription
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.db.tenant_flush_guard import TenantScopeViolationError
from app.core.security.tenant_scope import tenant_scope
from app.features.account_closure.models import OrgClosure
from app.features.compliant.models.licensing import LiquorLicence
from tests.factories import OrganisationFactory

# The Producer Hub is shared between organisations; app/features/hub decides who sees what, row by row.
SHARED = "app.features.hub.models."


def test_a_table_with_an_organisation_is_filtered_unless_it_is_the_hubs():
    missing = [
        m.class_.__name__
        for m in Base.registry.mappers
        if "org_id" in m.columns
        and not m.columns["org_id"].nullable
        and not issubclass(m.class_, TenantScoped)
        and not m.class_.__module__.startswith(SHARED)
    ]
    assert not missing, f"make these TenantScoped: {missing}"


@pytest.fixture
def two_orgs(db):
    mine, theirs = OrganisationFactory(), OrganisationFactory()
    db.commit()
    return mine.id, theirs.id


def test_a_query_that_forgets_the_organisation_still_reads_only_its_own(db, two_orgs):
    mine, theirs = two_orgs
    key = f"test-{uuid4().hex[:8]}"
    db.add_all([FeatureSubscription(org_id=o, feature_key=key, active=True) for o in two_orgs])
    db.commit()
    with tenant_scope(mine):
        assert [r.org_id for r in db.query(FeatureSubscription).filter_by(feature_key=key)] == [mine]
        assert db.query(FeatureSubscription).filter_by(org_id=theirs).count() == 0


@pytest.mark.parametrize("model", [LiquorLicence, OrgClosure])
def test_a_row_for_another_organisation_cannot_be_written(db, two_orgs, model):
    mine, theirs = two_orgs
    with tenant_scope(mine):
        db.add(model(org_id=theirs))
        with pytest.raises(TenantScopeViolationError):
            db.flush()
    db.rollback()
