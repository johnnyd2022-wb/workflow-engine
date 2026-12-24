"""Which Customs product profile a lot, sale or movement is, by identity (wb NAMEID-EXCISE).

A profile (ABV fallback, pack size, tariff item) describes one **workflow output**: its
``output_id`` is ``steps.outputs[].id``, the same id a batch stamps on the lots it makes
(``InventoryItem.source_output_id``) and a Xero mapping sells (``ProductMapping.biz_e_source_output_id``).
Every excise, LAL, costing and tasting lookup goes through that id. ``inventory_name`` is a
display label only: two workflows can each make a "Gin", and either can be renamed.

Library stock (a run's part-filled remainder, ``app.core.domain.library_stock``) is the same
liquid as its bottles, so it shares their profile: its derived id resolves to the bottles' profile.
A profile with no ``output_id`` (an old one nobody has linked) matches nothing; Customs settings
asks for its "Workflow – Output". It is never matched by name.

A product a person has marked "Not alcohol" (``NotAlcoholProduct``, WB EXCISE-NOT-ALCOHOL) is known the same way,
by its output id. Anything on record that says it has alcohol in it beats the mark.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.domain.library_stock import library_output_id
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.not_alcohol_product import NotAlcoholProduct


def as_uuid(value) -> UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def index_profiles(profiles) -> dict[UUID, AlcoholProductProfile]:
    """``{output id: profile}`` for linked profiles, with each one's library-stock id too."""
    by_output: dict[UUID, AlcoholProductProfile] = {}
    for profile in profiles:
        if profile.output_id is None:
            continue
        by_output[profile.output_id] = profile
        by_output[library_output_id(profile.output_id)] = profile
    return by_output


def profiles_by_output(session: Session, org_id: UUID) -> dict[UUID, AlcoholProductProfile]:
    """The organisation's active profiles by the output id they describe (and its library stock's)."""
    return index_profiles(
        session.query(AlcoholProductProfile)
        .filter(
            AlcoholProductProfile.org_id == org_id,
            AlcoholProductProfile.is_active.is_(True),
            AlcoholProductProfile.output_id.isnot(None),
        )
        .all()
    )


def says_alcohol(profile: AlcoholProductProfile) -> bool:
    """Whether this Customs setup treats the product as alcohol: a product type, a strength or a tariff item.
    A pack size alone doesn't, nor a 0% strength."""
    return bool(profile.excise_category or profile.customs_product_code or (profile.abv_percent or 0) > 0)


def is_marked_not_alcohol(session: Session, org_id: UUID, output_id) -> bool:
    """Whether a person marked this output (a bottle's or its library stock's) "Not alcohol"."""
    output_id = as_uuid(output_id)
    marked = session.query(NotAlcoholProduct.output_id).filter(NotAlcoholProduct.org_id == org_id)
    return any(output_id in (row, library_output_id(row)) for (row,) in marked)


def not_alcohol_outputs(session: Session, org_id: UUID, by_output: dict) -> set[UUID]:
    """The output ids (and their library stock's) marked "Not alcohol", less any set up as alcohol since."""
    marked = set()
    rows = session.query(NotAlcoholProduct.output_id).filter(NotAlcoholProduct.org_id == org_id).all()
    for (output_id,) in rows:
        profile = by_output.get(output_id)
        if profile is None or not says_alcohol(profile):
            marked |= {output_id, library_output_id(output_id)}
    return marked


def profile_for_output(session: Session, org_id: UUID, output_id) -> AlcoholProductProfile | None:
    """The active profile of one output id (a bottle's or its library stock's), or None."""
    output_id = as_uuid(output_id)
    if output_id is None:
        return None
    return profiles_by_output(session, org_id).get(output_id)


class ProductProfiles:
    """One request's profile lookups and display labels, loaded once."""

    def __init__(self, session: Session, org_id: UUID):
        self.session = session
        self.org_id = org_id
        self.by_output = profiles_by_output(session, org_id)
        self.not_alcohol = not_alcohol_outputs(session, org_id, self.by_output)
        self._labels: dict[UUID, str] | None = None
        self._library_parents: dict[UUID, UUID] = {}

    def for_output(self, output_id) -> AlcoholProductProfile | None:
        output_id = as_uuid(output_id)
        return self.by_output.get(output_id) if output_id is not None else None

    def for_item(self, item) -> AlcoholProductProfile | None:
        return self.for_output(getattr(item, "source_output_id", None))

    def is_not_alcohol(self, output_id, abv=None) -> bool:
        """Whether a person marked this product "Not alcohol". A batch with its own strength (``abv``) isn't
        covered: it is a problem to look at, never left out."""
        return as_uuid(output_id) in self.not_alcohol and not (abv is not None and abv > 0)

    def _output_labels(self) -> dict[UUID, str]:
        """``{output id: label}``, the library-stock id of each output labelled as its bottles."""
        if self._labels is None:
            from app.core.services.product_identity import output_labels

            labels: dict[UUID, str] = {}
            for output_id, label in output_labels(self.session, self.org_id).items():
                parsed = as_uuid(output_id)
                if parsed is not None:
                    labels.setdefault(parsed, label)
            # Library stock is excised as its bottles' product, so it reads as theirs.
            for parsed, label in list(labels.items()):
                derived_id = library_output_id(parsed)
                labels[derived_id] = label
                self._library_parents[derived_id] = parsed
            self._labels = labels
        return self._labels

    def setup_output_id(self, output_id: UUID | None) -> UUID | None:
        """The output to configure for this lot, including unprofiled library stock."""
        profile = self.for_output(output_id)
        if profile is not None:
            return profile.output_id
        if output_id is not None:
            self._output_labels()
            return self._library_parents.get(output_id, output_id)
        return None

    def label(self, profile: AlcoholProductProfile | None, output_id=None, fallback: str = "") -> str:
        """What a person reads for a product: its output's label ("Workflow – Output" where names
        collide), else the profile's own label, else ``fallback``. Never an id."""
        output_id = profile.output_id if profile is not None else as_uuid(output_id)
        if output_id is not None:
            label = self._output_labels().get(output_id)
            if label:
                return label
        if profile is not None:
            return profile.inventory_name
        return fallback

    def key(self, profile: AlcoholProductProfile | None, output_id=None, fallback: str = "") -> str:
        """A grouping key for one product: the profile's id, else its output's, else the label."""
        if profile is not None:
            return f"profile:{profile.id}"
        output_id = as_uuid(output_id)
        if output_id is not None:
            return f"output:{output_id}"
        return f"label:{fallback.casefold()}"
