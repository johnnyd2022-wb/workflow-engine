"""NZ alcohol: making alcohol at a site needs a food registration that covers manufacturing there
on that day (Food Act 2014; the record kept under Compliance, Food registrations).

Choosing a site for an alcohol product also looks for a Customs manufacturing licence covering it,
once the business has put one on a site. That's advice for planning; it never stops a start."""

from datetime import date

from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.modules.nz_alcohol.food_registrations import covers_activity
from app.features.compliant.modules.nz_alcohol.premises import manufacturing_sites
from app.features.compliant.product_profiles import is_marked_not_alcohol, says_alcohol


class NZAlcoholProductionChecks:
    module_id = "nz_alcohol"

    def start_blockers(self, session, org_id, site, on: date) -> list[str]:
        if site is None:
            return ["Add your site under Settings, Sites, so its food registration can be checked"]
        if covers_activity(session, org_id, site.id, "manufacturing", on):
            return []
        return [
            f"No food registration covers manufacturing at {site.name} on {on.day} {on:%b}; "
            "record it under Compliance, Food registrations"
        ]

    def site_blockers(self, session, org_id, site, on: date, output_id) -> list[str]:
        missing = self.start_blockers(session, org_id, site, on)
        if site is None or not self._is_alcohol(session, org_id, output_id):
            return missing
        # None recorded at all means the register isn't in use, not that no site has a licence.
        if manufacturing_sites(session, org_id) and site.id not in manufacturing_sites(session, org_id, on):
            missing.append(
                f"No Customs manufacturing licence covers {site.name} on {on.day} {on:%b}; "
                "record it under Compliance, Customs licences and areas"
            )
        return missing

    @staticmethod
    def _is_alcohol(session, org_id, output_id) -> bool:
        profile = (
            session.query(AlcoholProductProfile)
            .filter(AlcoholProductProfile.org_id == org_id, AlcoholProductProfile.output_id == output_id)
            .first()
        )
        return profile is not None and (says_alcohol(profile) or not is_marked_not_alcohol(session, org_id, output_id))
