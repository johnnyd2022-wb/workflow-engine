"""Which site a demand is planned at (S2S 7.3h).

The installed compliance module says what a site is missing before a product can be made there
(`compliant.platform.production_checks`); this only picks between sites. A person's own choice
stands unless that site can't make it and another can. When no site can, it's planned at the
site asked for (or the main one) with the reasons kept, because the paperwork can still be
recorded before the start day and the start check asks again then.
"""

from dataclasses import dataclass

from app.core.db.models.site import Site
from app.core.db.site_entitlement import sites_on
from app.features.compliant.platform.production_checks import site_blockers


@dataclass(frozen=True)
class SiteChoice:
    site: Site | None
    # Why this site, in plain words; None when there's nothing to say.
    reason: str | None = None


def _others(db, org, site):
    """Every other site the business may work at, main site first."""
    if site is None or not sites_on(db, org.id, org.multiple_sites_enabled):
        return []
    return (
        db.query(Site)
        .filter(Site.org_id == org.id, Site.is_active.is_(True), Site.id != site.id)
        .order_by(Site.is_default.desc(), Site.name, Site.id)
        .with_for_update(read=True)
        .all()
    )


def choose_site(db, org, site, output_id, on, *, chosen: bool) -> SiteChoice:
    """``site`` if it can make the output on ``on``, else the first other site that can.

    ``chosen`` means a person picked ``site``: it's never swapped, only refused.
    """
    from app.features.planning.batch_service import PlanningConflictError

    missing = site_blockers(db, org.id, site, on, output_id)
    if not missing:
        return SiteChoice(site)
    others = _others(db, org, site)
    if not others:
        return SiteChoice(site)  # nothing to choose between: the start check says what's missing
    able = next((row for row in others if not site_blockers(db, org.id, row, on, output_id)), None)
    why = ". ".join(missing)
    if able is None:
        return SiteChoice(site, f"When this was planned, no site had everything it needs. {why}")
    if chosen:
        raise PlanningConflictError(f"{why}. Or plan it at {able.name}, which can make it")
    return SiteChoice(able, f"Planned at {able.name}. {why}")
