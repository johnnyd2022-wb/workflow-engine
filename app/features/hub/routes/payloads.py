"""Every Hub JSON body, on the shared typed layer (``app.utils.request_validation``, MR !775).

``extra="forbid"`` and strict types come from ``JsonInput``. Lengths follow spec A20. Multi-line
text allows newlines and tabs but no other control characters; nothing is ever rendered as HTML
(A16), so text is stored as typed.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from unicodedata import category
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, StringConstraints, model_validator

from app.features.hub.models.events import EVENT_KINDS, RSVP_STATUSES
from app.features.hub.models.feed import REACTION_KINDS
from app.features.hub.models.groups import GROUP_CATEGORIES
from app.features.hub.models.offers import OFFER_KINDS, ORDER_REQUEST_STATUSES
from app.features.hub.models.safety import NOTIFICATION_KINDS, REPORT_TARGETS
from app.features.hub.services.moderation import REPORT_REASONS
from app.utils.request_validation import CleanName, CleanText, JsonInput, OptionalIsoDateTime


def _check_body(value):
    if isinstance(value, str) and any(category(ch) in {"Cc", "Cs"} and ch not in "\n\r\t" for ch in value):
        raise ValueError("Control characters are not allowed.")
    return value


def _https(value):
    if value is None or value == "":
        return None
    if not value.lower().startswith("https://") or any(ch.isspace() for ch in value):
        raise ValueError("Use a link that starts with https://.")
    return value


Body = Annotated[str, BeforeValidator(_check_body), StringConstraints(strip_whitespace=True)]


def txt(max_length: int, *, required: bool = True):
    base = CleanName if required else CleanText
    return Annotated[base, StringConstraints(max_length=max_length)]


def para(max_length: int, *, min_length: int = 1):
    return Annotated[Body, StringConstraints(min_length=min_length, max_length=max_length)]


HttpsUrl = Annotated[CleanText, StringConstraints(max_length=500), AfterValidator(_https)]
Money = Annotated[Decimal, Field(ge=0, le=1_000_000, max_digits=12, decimal_places=2)]
Currency = Literal["NZD", "AUD", "USD", "GBP", "EUR"]
Quantity = Annotated[int, Field(ge=1, le=100_000)]


def _to_decimal(value):
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        try:
            return Decimal(str(value))
        except ArithmeticError:
            raise ValueError("Enter a price.") from None
    return value


Price = Annotated[Money, BeforeValidator(_to_decimal)]


def _uuid(value):
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            raise ValueError("Enter a valid id.") from None
    return value


Id = Annotated[UUID, BeforeValidator(_uuid)]


# --- profiles -----------------------------------------------------------------------------------


class BusinessProfileInput(JsonInput):
    display_name: txt(120) | None = None
    tagline: txt(160, required=False) | None = None
    about: para(2000, min_length=0) | None = None
    region: txt(80, required=False) | None = None
    industry: txt(80, required=False) | None = None
    website: HttpsUrl | None = None

    @model_validator(mode="after")
    def _no_blank_name(self):
        if "display_name" in self.model_fields_set and not self.display_name:
            raise ValueError("Enter your business's name.")
        return self


class MemberProfileInput(JsonInput):
    display_name: txt(120) = Field(default_factory=lambda: None, validate_default=False)
    job_title: txt(120, required=False) | None = None
    bio: para(1000, min_length=0) | None = None


class NotificationPrefsInput(JsonInput):
    prefs: dict[Literal[NOTIFICATION_KINDS], bool] = Field(max_length=len(NOTIFICATION_KINDS))


class SuspendInput(JsonInput):
    suspended: bool


# --- offers -------------------------------------------------------------------------------------


class OfferInput(JsonInput):
    title: txt(140)
    kind: Literal[OFFER_KINDS]
    product_output_id: Id | None = None
    stock_visibility: Literal["hidden", "status", "exact"] = "status"
    empty_action: Literal["sold_out", "pause"] = "sold_out"
    product_name: txt(140)
    product_details: para(2000, min_length=0) | None = None
    pack_size: txt(80, required=False) | None = None
    price: Price
    currency: Currency = "NZD"
    regular_price: Price | None = None
    availability: txt(200, required=False) | None = None
    quantity_available: Annotated[int, Field(ge=0, le=100_000)] | None = None
    eligibility: Literal["all_members", "note"] = "all_members"
    eligibility_note: txt(300, required=False) | None = None
    starts_at: OptionalIsoDateTime = None
    expires_at: OptionalIsoDateTime = None
    ordering_terms: para(2000, min_length=0) | None = None
    delivery_terms: para(2000, min_length=0) | None = None
    order_mode: Literal["checkout_link", "order_request"]
    checkout_url: HttpsUrl | None = None
    publish: bool = True

    @model_validator(mode="after")
    def _dates(self):
        for value in (self.starts_at, self.expires_at):
            if value is not None and value.tzinfo is None:
                raise ValueError("Include a time zone in the date.")
        return self


class OfferUpdateInput(JsonInput):
    title: txt(140) | None = None
    kind: Literal[OFFER_KINDS] | None = None
    product_output_id: Id | None = None
    stock_visibility: Literal["hidden", "status", "exact"] = "status"
    empty_action: Literal["sold_out", "pause"] = "sold_out"
    product_name: txt(140) | None = None
    product_details: para(2000, min_length=0) | None = None
    pack_size: txt(80, required=False) | None = None
    price: Price | None = None
    currency: Currency | None = None
    regular_price: Price | None = None
    availability: txt(200, required=False) | None = None
    quantity_available: Annotated[int, Field(ge=0, le=100_000)] | None = None
    eligibility: Literal["all_members", "note"] | None = None
    eligibility_note: txt(300, required=False) | None = None
    starts_at: OptionalIsoDateTime = None
    expires_at: OptionalIsoDateTime = None
    ordering_terms: para(2000, min_length=0) | None = None
    delivery_terms: para(2000, min_length=0) | None = None
    order_mode: Literal["checkout_link", "order_request"] | None = None
    checkout_url: HttpsUrl | None = None

    @model_validator(mode="after")
    def _required_stay_set(self):
        for name in ("title", "kind", "product_name", "price", "currency", "eligibility", "order_mode"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class OfferStatusInput(JsonInput):
    status: Literal["live", "withdrawn", "draft"]


class OrderRequestInput(JsonInput):
    quantity: Quantity
    message: para(2000, min_length=0) | None = None


class OrderRequestUpdateInput(JsonInput):
    status: Literal[ORDER_REQUEST_STATUSES]
    note: para(1000, min_length=0) | None = None


# --- feed ---------------------------------------------------------------------------------------


class PostInput(JsonInput):
    kind: Literal["update", "launch", "question", "offer"]
    body: para(5000)
    offer_id: Id | None = None
    group_id: Id | None = None
    anonymous: bool = False


class PostEditInput(JsonInput):
    body: para(5000)


class CommentInput(JsonInput):
    body: para(5000)


class CommentCreateInput(CommentInput):
    anonymous: bool = False


class ReactionInput(JsonInput):
    kind: Literal[REACTION_KINDS]


# --- messages -----------------------------------------------------------------------------------


class StartConversationInput(JsonInput):
    member_id: Id


class MessageInput(JsonInput):
    body: para(2000)


class MessageReadInput(JsonInput):
    message_id: Id


# --- groups -------------------------------------------------------------------------------------


class GroupInput(JsonInput):
    name: txt(80)
    category: Literal[GROUP_CATEGORIES]
    description: para(1000, min_length=0) | None = None


class GroupDecisionInput(JsonInput):
    approve: bool
    note: txt(300, required=False) | None = None


# --- events -------------------------------------------------------------------------------------


class EventInput(JsonInput):
    title: txt(140)
    kind: Literal[EVENT_KINDS]
    description: para(3000, min_length=0) | None = None
    starts_at: datetime
    ends_at: OptionalIsoDateTime = None
    location: txt(200, required=False) | None = None
    capacity: Annotated[int, Field(ge=1, le=10_000)] | None = None
    group_id: Id | None = None


class EventUpdateInput(JsonInput):
    title: txt(140) | None = None
    kind: Literal[EVENT_KINDS] | None = None
    description: para(3000, min_length=0) | None = None
    starts_at: OptionalIsoDateTime = None
    ends_at: OptionalIsoDateTime = None
    location: txt(200, required=False) | None = None
    capacity: Annotated[int, Field(ge=1, le=10_000)] | None = None
    group_id: Id | None = None

    @model_validator(mode="after")
    def _start_stays(self):
        if "starts_at" in self.model_fields_set and self.starts_at is None:
            raise ValueError("starts_at can't be empty.")
        return self


class RsvpInput(JsonInput):
    status: Literal[RSVP_STATUSES]


# --- stories ------------------------------------------------------------------------------------


class MediaInput(JsonInput):
    kind: Literal["video", "podcast", "clip"]
    url: HttpsUrl
    title: txt(140, required=False) | None = None


class StoryInput(JsonInput):
    business_id: Id
    title: txt(160)
    summary: txt(400, required=False) | None = None
    body: para(20000, min_length=0) | None = None
    media: list[MediaInput] = Field(default_factory=list, max_length=6)
    visibility: Literal["members", "public"] = "members"


class StoryUpdateInput(JsonInput):
    title: txt(160) = Field(default_factory=lambda: None, validate_default=False)
    summary: txt(400, required=False) | None = None
    body: para(20000, min_length=0) | None = None
    media: list[MediaInput] | None = Field(default=None, max_length=6)
    visibility: Literal["members", "public"] = Field(default_factory=lambda: None, validate_default=False)


class StoryDecisionInput(JsonInput):
    approve: bool
    note: txt(500, required=False) | None = None


class NoteInput(JsonInput):
    note: txt(500, required=False) | None = None


# --- safety -------------------------------------------------------------------------------------


class AnonymousBlockInput(JsonInput):
    target_type: Literal["post", "comment"]
    target_id: Id


class ReportInput(JsonInput):
    target_type: Literal[REPORT_TARGETS]
    target_id: Id
    reason: Literal[REPORT_REASONS]
    details: para(1000, min_length=0) | None = None


class ResolveReportInput(JsonInput):
    outcome: Literal["dismissed", "actioned"]
    remove_content: bool = False
    suspend_member: bool = False
    note: txt(500, required=False) | None = None
