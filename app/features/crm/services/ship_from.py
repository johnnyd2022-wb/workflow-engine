"""Which site a sale takes its stock from, with several sites on (plan 7.1f).

A sale ships from the main site unless its Xero tracking option (a sales channel, such as "Cellar door") is linked
to another. When the links can't settle it, the sale waits on Batch matching: stock is never taken from a guess.
"""

from __future__ import annotations

from functools import cached_property
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.site_entitlement import sites_on
from app.features.crm.models.sales_channel_site import SalesChannelSite

NO_IDS = (
    "This sale came from Xero before biz-e recorded which tracking option it used, so its site isn't known. "
    "Sync with Xero to fill it in."
)
TWO_SITES = "This sale's tracking options are linked to different sites. Change the links, or the sale in Xero."


class ShipFromError(ValueError):
    """The site can't be settled. The message says why, for the people who match sales."""


class ShipFrom:
    """One organisation's links, read once for a run."""

    def __init__(self, db: Session, org_id: UUID):
        self.db, self.org_id = db, org_id

    @cached_property
    def on(self) -> bool:
        """Several sites are switched on."""
        flag = self.db.query(Organisation.multiple_sites_enabled).filter(Organisation.id == self.org_id).scalar()
        return bool(flag)

    @cached_property
    def _sites(self) -> dict[UUID, Site]:
        return {site.id: site for site in self.db.query(Site).filter(Site.org_id == self.org_id)}

    @cached_property
    def _links(self) -> dict[str, UUID]:
        rows = self.db.query(SalesChannelSite.tracking_option_id, SalesChannelSite.site_id).filter(
            SalesChannelSite.org_id == self.org_id
        )
        return dict(rows.all())

    @cached_property
    def _extra_sites_open(self) -> bool:
        return sites_on(self.db, self.org_id, self.on)

    def site_for(self, line) -> Site | None:
        """The site ``line`` ships from; None while the organisation works as one place."""
        if not self.on:
            return None
        used = [entry for entry in (line.tracking or []) if entry.get("name") or entry.get("option")]
        if self._links and any(not entry.get("option_id") for entry in used):
            raise ShipFromError(NO_IDS)
        linked = {self._links[entry["option_id"]] for entry in used if entry.get("option_id") in self._links}
        if len(linked) > 1:
            raise ShipFromError(TWO_SITES)
        if not linked:
            return next((site for site in self._sites.values() if site.is_default), None)
        site = self._sites[linked.pop()]
        if not site.is_active or not (site.is_default or self._extra_sites_open):
            raise ShipFromError(f"This sale ships from {site.name}, which isn't in use now. Link it to another site.")
        return site


def channels(db: Session, org_id: UUID) -> list[dict]:
    """Every tracking option seen on this organisation's sales, or already linked, with the site it is linked to."""
    links = {
        row.tracking_option_id: row for row in db.query(SalesChannelSite).filter(SalesChannelSite.org_id == org_id)
    }
    found = {
        option_id: {"option_id": option_id, "category": row.category_name, "option": row.option_name}
        for option_id, row in links.items()
    }
    # The newest line's wording wins: an option renamed in Xero keeps its id.
    rows = db.execute(
        text(
            "SELECT DISTINCT ON (t->>'option_id') t->>'option_id' AS option_id, t->>'name' AS category, "
            "t->>'option' AS option FROM xero_invoice_line_items l "
            "CROSS JOIN LATERAL jsonb_array_elements("
            "CASE WHEN jsonb_typeof(l.tracking) = 'array' THEN l.tracking ELSE '[]'::jsonb END) t "
            "WHERE l.org_id = :org_id AND t->>'option_id' IS NOT NULL "
            "ORDER BY t->>'option_id', l.created_at DESC"
        ),
        {"org_id": org_id},
    )
    for row in rows:
        found[row.option_id] = {
            "option_id": row.option_id,
            "category": row.category or "Tracking",
            "option": row.option or "Unnamed option",
        }
    for option_id, channel in found.items():
        channel["site_id"] = str(links[option_id].site_id) if option_id in links else None
    return sorted(found.values(), key=lambda c: (c["category"].lower(), c["option"].lower(), c["option_id"]))


def overview(db: Session, org_id: UUID) -> dict:
    """What the Sales settings section shows. ``enabled`` is False while the organisation works as one place."""
    org = db.query(Organisation).filter(Organisation.id == org_id).one()
    if not sites_on(db, org_id, org.multiple_sites_enabled):
        return {"enabled": False, "sites": [], "channels": []}
    sites = db.query(Site).filter(Site.org_id == org_id).order_by(Site.is_default.desc(), Site.name).all()
    rows = channels(db, org_id)
    linked = {row["site_id"] for row in rows}
    return {
        "enabled": True,
        "sites": [
            {"id": str(s.id), "name": s.name, "is_default": bool(s.is_default), "is_active": bool(s.is_active)}
            for s in sites
            if s.is_active or str(s.id) in linked
        ],
        "channels": rows,
    }


def save(db: Session, org_id: UUID, wanted: dict[str, UUID | None]) -> list[dict]:
    """Link options to sites, or unlink them (None). Returns what changed; the caller commits.

    Only sales matched from now on follow a link: stock an earlier sale took stays taken from where it was."""
    current = overview(db, org_id)
    if not current["enabled"]:
        raise ValueError("Several sites are switched off, so every sale ships from one place")
    known = {channel["option_id"]: channel for channel in current["channels"]}
    active = {site["id"]: site for site in current["sites"] if site["is_active"]}
    rows = {
        row.tracking_option_id: row
        for row in db.query(SalesChannelSite).filter(SalesChannelSite.org_id == org_id).with_for_update()
    }
    changes = []
    for option_id, site_id in wanted.items():
        channel, row = known.get(option_id), rows.get(option_id)
        if channel is None:
            raise ValueError("That tracking option isn't on any sale here. Reload and try again")
        before = row.site_id if row is not None else None
        if site_id == before:
            continue
        if site_id is not None and str(site_id) not in active:
            raise ValueError("Choose a site that is in use")
        if site_id is None:
            db.delete(row)
        elif row is not None:
            row.site_id, row.category_name, row.option_name = (
                site_id,
                channel["category"][:255],
                channel["option"][:255],
            )
        else:
            db.add(
                SalesChannelSite(
                    org_id=org_id,
                    tracking_option_id=option_id,
                    category_name=channel["category"][:255],
                    option_name=channel["option"][:255],
                    site_id=site_id,
                )
            )
        changes.append(
            {
                "option_id": option_id,
                "option": channel["option"],
                "from_site_id": str(before) if before else None,
                "to_site_id": str(site_id) if site_id else None,
            }
        )
    db.flush()
    if changes:
        # The site a waiting sale draws from decides why it is waiting, and no event is written here.
        from app.features.compliance_checks.system_findings_cache import invalidate

        invalidate(db, org_id)
    return changes
