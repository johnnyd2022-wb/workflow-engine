"""What a compliance module needs in place before production starts at a site (GL-P07 B4).

The planner's start check asks this before a planned batch becomes an execution. The installed
module answers with plain-words reasons, one per missing thing; none means it has nothing to
stop. Planning asks a wider question when it picks between sites: what each one is missing to make
this product. Core never names a module: with no compliance profile, or a module without production
checks, there is nothing to stop.
"""

from datetime import date
from typing import Protocol

from app.features.compliant.models.compliance_profile import ComplianceProfile


class ProductionChecks(Protocol):
    module_id: str

    def start_blockers(self, session, org_id, site, on: date) -> list[str]: ...

    def site_blockers(self, session, org_id, site, on: date, output_id) -> list[str]: ...


def _providers():
    from app.features.compliant.modules.nz_alcohol.production_checks import NZAlcoholProductionChecks

    return (NZAlcoholProductionChecks(),)


def _provider(session, org_id):
    profile = session.query(ComplianceProfile).filter(ComplianceProfile.org_id == org_id).one_or_none()
    if profile is None or not profile.enabled:
        return None
    return next((p for p in _providers() if p.module_id == profile.industry_module), None)


def start_blockers(session, org_id, site, on: date) -> list[str]:
    """Reasons production can't start at ``site`` (a Site row, or None) on ``on``."""
    provider = _provider(session, org_id)
    return list(provider.start_blockers(session, org_id, site, on)) if provider else []


def site_blockers(session, org_id, site, on: date, output_id) -> list[str]:
    """What ``site`` is missing to make the workflow output ``output_id`` on ``on``."""
    provider = _provider(session, org_id)
    return list(provider.site_blockers(session, org_id, site, on, output_id)) if provider else []
