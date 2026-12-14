"""Member offers and the order requests made against them."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.features.hub.models._base import created_at, member_fk, org_fk, pk, updated_at

OFFER_KINDS = ("member_price", "surplus", "limited_release", "early_access", "bundle")
OFFER_STATUSES = ("draft", "live", "withdrawn")
ORDER_MODES = ("checkout_link", "order_request")
ORDER_REQUEST_STATUSES = ("new", "accepted", "declined", "fulfilled")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class HubOffer(Base):
    """An offer a business publishes to members. A link is always scoped to the publishing org."""

    __tablename__ = "hub_offers"
    __table_args__ = (
        CheckConstraint(_in("kind", OFFER_KINDS), name="ck_hub_offers_kind"),
        CheckConstraint(_in("status", OFFER_STATUSES), name="ck_hub_offers_status"),
        CheckConstraint(_in("order_mode", ORDER_MODES), name="ck_hub_offers_order_mode"),
        CheckConstraint("price >= 0", name="ck_hub_offers_price"),
        CheckConstraint(
            "expires_at IS NULL OR starts_at IS NULL OR expires_at > starts_at", name="ck_hub_offers_dates"
        ),
        Index("ix_hub_offers_live", "status", "created_at"),
    )

    id = pk()
    org_id = org_fk()
    created_by = member_fk(nullable=True)
    title = Column(String(140), nullable=False)
    kind = Column(String(30), nullable=False)
    status = Column(String(20), nullable=False, default="draft")
    product_output_id = Column(UUID(as_uuid=True), nullable=True)
    stock_visibility = Column(String(10), nullable=True)
    empty_action = Column(String(10), nullable=True)
    product_name = Column(String(140), nullable=False)
    product_details = Column(Text, nullable=True)
    pack_size = Column(String(80), nullable=True)
    price = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(3), nullable=False, default="NZD")
    regular_price = Column(Numeric(12, 2), nullable=True)
    availability = Column(String(200), nullable=True)
    quantity_available = Column(Integer, nullable=True)
    eligibility = Column(String(20), nullable=False, default="all_members")
    eligibility_note = Column(String(300), nullable=True)
    starts_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    ordering_terms = Column(Text, nullable=True)
    delivery_terms = Column(Text, nullable=True)
    order_mode = Column(String(20), nullable=False)
    checkout_url = Column(String(500), nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)
    withdrawn_at = Column(DateTime(timezone=True), nullable=True)
    removed_at = Column(DateTime(timezone=True), nullable=True)  # moderation
    created_at = created_at()
    updated_at = updated_at()


class HubOrderRequest(Base):
    __tablename__ = "hub_order_requests"
    __table_args__ = (
        CheckConstraint(_in("status", ORDER_REQUEST_STATUSES), name="ck_hub_order_requests_status"),
        CheckConstraint("quantity > 0", name="ck_hub_order_requests_quantity"),
    )

    id = pk()
    # The requester's org (the purge and the requester's own list read it).
    org_id = org_fk()
    offer_id = Column(UUID(as_uuid=True), ForeignKey("hub_offers.id", ondelete="CASCADE"), nullable=False, index=True)
    seller_org_id = Column(
        UUID(as_uuid=True), ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    requester_id = member_fk()
    quantity = Column(Integer, nullable=False)
    message = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="new")
    seller_note = Column(Text, nullable=True)
    created_at = created_at()
    updated_at = updated_at()
