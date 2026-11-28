"""Producer Hub tables (DESTRUCTIVE ON DOWNGRADE: drops them with their rows).

Spec ``.agents/specs/producer-hub.md``. Additive: new ``hub_*`` tables only. The permission grant on
existing custom roles is its own revision, ``hub_002``.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "hub_001"
down_revision = "product_image_version_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "hub_org_settings",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("hub", sa.Boolean(), nullable=True),
        sa.Column("offers", sa.Boolean(), nullable=True),
        sa.Column("feed", sa.Boolean(), nullable=True),
        sa.Column("dms", sa.Boolean(), nullable=True),
        sa.Column("groups", sa.Boolean(), nullable=True),
        sa.Column("events", sa.Boolean(), nullable=True),
        sa.Column("stories", sa.Boolean(), nullable=True),
        sa.Column("updated_by", sa.String(length=120), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("org_id"),
    )
    op.create_table(
        "hub_audit_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("actor_user_id", sa.UUID(), nullable=True),
        sa.Column("actor_label", sa.String(length=120), nullable=True),
        sa.Column("action", sa.String(length=60), nullable=False),
        sa.Column("target_type", sa.String(length=30), nullable=False),
        sa.Column("target_id", sa.UUID(), nullable=True),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_audit_events_org_id"), "hub_audit_events", ["org_id"], unique=False)
    op.create_table(
        "hub_business_profiles",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("tagline", sa.String(length=160), nullable=True),
        sa.Column("about", sa.Text(), nullable=True),
        sa.Column("region", sa.String(length=80), nullable=True),
        sa.Column("industry", sa.String(length=80), nullable=True),
        sa.Column("website", sa.String(length=300), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("org_id"),
    )
    op.create_table(
        "hub_stories",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("summary", sa.String(length=400), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("media", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("visibility", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("created_by_user_id", sa.UUID(), nullable=False),
        sa.Column("approved_by_user_id", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approval_note", sa.String(length=500), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'awaiting_approval', 'changes_requested', 'approved', 'published', 'withdrawn')",
            name="ck_hub_stories_status",
        ),
        sa.CheckConstraint("visibility IN ('members', 'public')", name="ck_hub_stories_visibility"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.create_index(op.f("ix_hub_stories_org_id"), "hub_stories", ["org_id"], unique=False)
    op.create_table(
        "hub_members",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("job_title", sa.String(length=120), nullable=True),
        sa.Column("bio", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("org_suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("org_suspended_by", sa.UUID(), nullable=True),
        sa.Column("platform_suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("platform_suspended_by", sa.UUID(), nullable=True),
        sa.Column("notification_prefs", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
    )
    op.create_index(op.f("ix_hub_members_org_id"), "hub_members", ["org_id"], unique=False)
    op.create_table(
        "hub_platform_admins",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("granted_by", sa.String(length=120), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("granted_by <> ''", name="ck_hub_platform_admins_granted_by"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index(op.f("ix_hub_platform_admins_org_id"), "hub_platform_admins", ["org_id"], unique=False)
    op.create_table(
        "hub_blocks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("blocker_id", sa.UUID(), nullable=False),
        sa.Column("blocked_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("blocker_id <> blocked_id", name="ck_hub_blocks_not_self"),
        sa.ForeignKeyConstraint(["blocked_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["blocker_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("blocker_id", "blocked_id", name="uq_hub_blocks_pair"),
    )
    op.create_index(op.f("ix_hub_blocks_blocked_id"), "hub_blocks", ["blocked_id"], unique=False)
    op.create_index(op.f("ix_hub_blocks_blocker_id"), "hub_blocks", ["blocker_id"], unique=False)
    op.create_index(op.f("ix_hub_blocks_org_id"), "hub_blocks", ["org_id"], unique=False)
    op.create_table(
        "hub_conversations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("member_low_id", sa.UUID(), nullable=False),
        sa.Column("member_high_id", sa.UUID(), nullable=False),
        sa.Column("low_last_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("high_last_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("member_low_id < member_high_id", name="ck_hub_conversations_order"),
        sa.ForeignKeyConstraint(["member_high_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["member_low_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("member_low_id", "member_high_id", name="uq_hub_conversations_pair"),
    )
    op.create_index(
        op.f("ix_hub_conversations_last_message_at"), "hub_conversations", ["last_message_at"], unique=False
    )
    op.create_index(op.f("ix_hub_conversations_member_high_id"), "hub_conversations", ["member_high_id"], unique=False)
    op.create_index(op.f("ix_hub_conversations_member_low_id"), "hub_conversations", ["member_low_id"], unique=False)
    op.create_index(op.f("ix_hub_conversations_org_id"), "hub_conversations", ["org_id"], unique=False)
    op.create_table(
        "hub_groups",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column("decided_by", sa.UUID(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "category IN ('industry', 'region', 'interest', 'collaboration')", name="ck_hub_groups_category"
        ),
        sa.CheckConstraint("status IN ('proposed', 'active', 'rejected', 'archived')", name="ck_hub_groups_status"),
        sa.ForeignKeyConstraint(["created_by"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_groups_created_by"), "hub_groups", ["created_by"], unique=False)
    op.create_index(op.f("ix_hub_groups_org_id"), "hub_groups", ["org_id"], unique=False)
    op.create_table(
        "hub_notifications",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("member_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("link", sa.String(length=300), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('comment', 'reaction', 'dm', 'order_request', 'event', 'story', 'group')",
            name="ck_hub_notifications_kind",
        ),
        sa.ForeignKeyConstraint(["member_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_hub_notifications_member", "hub_notifications", ["member_id", "created_at"], unique=False)
    op.create_index(op.f("ix_hub_notifications_org_id"), "hub_notifications", ["org_id"], unique=False)
    op.create_table(
        "hub_offers",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("title", sa.String(length=140), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("product_name", sa.String(length=140), nullable=False),
        sa.Column("product_details", sa.Text(), nullable=True),
        sa.Column("pack_size", sa.String(length=80), nullable=True),
        sa.Column("price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("regular_price", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("availability", sa.String(length=200), nullable=True),
        sa.Column("quantity_available", sa.Integer(), nullable=True),
        sa.Column("eligibility", sa.String(length=20), nullable=False),
        sa.Column("eligibility_note", sa.String(length=300), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ordering_terms", sa.Text(), nullable=True),
        sa.Column("delivery_terms", sa.Text(), nullable=True),
        sa.Column("order_mode", sa.String(length=20), nullable=False),
        sa.Column("checkout_url", sa.String(length=500), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('member_price', 'surplus', 'limited_release', 'early_access', 'bundle')",
            name="ck_hub_offers_kind",
        ),
        sa.CheckConstraint("order_mode IN ('checkout_link', 'order_request')", name="ck_hub_offers_order_mode"),
        sa.CheckConstraint("status IN ('draft', 'live', 'withdrawn')", name="ck_hub_offers_status"),
        sa.CheckConstraint(
            "expires_at IS NULL OR starts_at IS NULL OR expires_at > starts_at", name="ck_hub_offers_dates"
        ),
        sa.CheckConstraint("price >= 0", name="ck_hub_offers_price"),
        sa.ForeignKeyConstraint(["created_by"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_offers_created_by"), "hub_offers", ["created_by"], unique=False)
    op.create_index("ix_hub_offers_live", "hub_offers", ["status", "created_at"], unique=False)
    op.create_index(op.f("ix_hub_offers_org_id"), "hub_offers", ["org_id"], unique=False)
    op.create_table(
        "hub_reports",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("reporter_id", sa.UUID(), nullable=False),
        sa.Column("target_type", sa.String(length=20), nullable=False),
        sa.Column("target_id", sa.UUID(), nullable=False),
        sa.Column("reason", sa.String(length=40), nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("resolved_by_user_id", sa.UUID(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_note", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('open', 'dismissed', 'actioned')", name="ck_hub_reports_status"),
        sa.CheckConstraint(
            "target_type IN ('post', 'comment', 'message', 'offer', 'event', 'member')", name="ck_hub_reports_target"
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reporter_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_reports_org_id"), "hub_reports", ["org_id"], unique=False)
    op.create_index(op.f("ix_hub_reports_reporter_id"), "hub_reports", ["reporter_id"], unique=False)
    op.create_index("ix_hub_reports_status", "hub_reports", ["status", "created_at"], unique=False)
    op.create_table(
        "hub_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("host_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=True),
        sa.Column("title", sa.String(length=140), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("location", sa.String(length=200), nullable=True),
        sa.Column("capacity", sa.Integer(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('tasting', 'visit', 'workshop', 'social', 'other')", name="ck_hub_events_kind"),
        sa.CheckConstraint("capacity IS NULL OR capacity > 0", name="ck_hub_events_capacity"),
        sa.CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_hub_events_dates"),
        sa.ForeignKeyConstraint(["group_id"], ["hub_groups.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["host_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_events_host_id"), "hub_events", ["host_id"], unique=False)
    op.create_index(op.f("ix_hub_events_org_id"), "hub_events", ["org_id"], unique=False)
    op.create_index(op.f("ix_hub_events_starts_at"), "hub_events", ["starts_at"], unique=False)
    op.create_table(
        "hub_group_members",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("member_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["hub_groups.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["member_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("group_id", "member_id", name="uq_hub_group_members"),
    )
    op.create_index(op.f("ix_hub_group_members_group_id"), "hub_group_members", ["group_id"], unique=False)
    op.create_index(op.f("ix_hub_group_members_member_id"), "hub_group_members", ["member_id"], unique=False)
    op.create_index(op.f("ix_hub_group_members_org_id"), "hub_group_members", ["org_id"], unique=False)
    op.create_table(
        "hub_messages",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("conversation_id", sa.UUID(), nullable=False),
        sa.Column("sender_id", sa.UUID(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["conversation_id"], ["hub_conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["sender_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_hub_messages_conversation", "hub_messages", ["conversation_id", "created_at"], unique=False)
    op.create_index(op.f("ix_hub_messages_org_id"), "hub_messages", ["org_id"], unique=False)
    op.create_index(op.f("ix_hub_messages_sender_id"), "hub_messages", ["sender_id"], unique=False)
    op.create_table(
        "hub_order_requests",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("offer_id", sa.UUID(), nullable=False),
        sa.Column("seller_org_id", sa.UUID(), nullable=False),
        sa.Column("requester_id", sa.UUID(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("seller_note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('new', 'accepted', 'declined', 'fulfilled')", name="ck_hub_order_requests_status"
        ),
        sa.CheckConstraint("quantity > 0", name="ck_hub_order_requests_quantity"),
        sa.ForeignKeyConstraint(["offer_id"], ["hub_offers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["requester_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["seller_org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_order_requests_offer_id"), "hub_order_requests", ["offer_id"], unique=False)
    op.create_index(op.f("ix_hub_order_requests_org_id"), "hub_order_requests", ["org_id"], unique=False)
    op.create_index(op.f("ix_hub_order_requests_requester_id"), "hub_order_requests", ["requester_id"], unique=False)
    op.create_index(op.f("ix_hub_order_requests_seller_org_id"), "hub_order_requests", ["seller_org_id"], unique=False)
    op.create_table(
        "hub_posts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("author_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=True),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("offer_id", sa.UUID(), nullable=True),
        sa.Column("story_id", sa.UUID(), nullable=True),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('update', 'launch', 'question', 'offer', 'story')", name="ck_hub_posts_kind"),
        sa.ForeignKeyConstraint(["author_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["hub_groups.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["offer_id"], ["hub_offers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["story_id"], ["hub_stories.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_posts_author_id"), "hub_posts", ["author_id"], unique=False)
    op.create_index("ix_hub_posts_feed", "hub_posts", ["created_at", "id"], unique=False)
    op.create_index(op.f("ix_hub_posts_group_id"), "hub_posts", ["group_id"], unique=False)
    op.create_index(op.f("ix_hub_posts_org_id"), "hub_posts", ["org_id"], unique=False)
    op.create_table(
        "hub_comments",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("post_id", sa.UUID(), nullable=False),
        sa.Column("author_id", sa.UUID(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["author_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["post_id"], ["hub_posts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_hub_comments_author_id"), "hub_comments", ["author_id"], unique=False)
    op.create_index(op.f("ix_hub_comments_org_id"), "hub_comments", ["org_id"], unique=False)
    op.create_index(op.f("ix_hub_comments_post_id"), "hub_comments", ["post_id"], unique=False)
    op.create_table(
        "hub_event_rsvps",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column("member_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('going', 'maybe', 'not_going')", name="ck_hub_event_rsvps_status"),
        sa.ForeignKeyConstraint(["event_id"], ["hub_events.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["member_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id", "member_id", name="uq_hub_event_rsvps"),
    )
    op.create_index(op.f("ix_hub_event_rsvps_event_id"), "hub_event_rsvps", ["event_id"], unique=False)
    op.create_index(op.f("ix_hub_event_rsvps_member_id"), "hub_event_rsvps", ["member_id"], unique=False)
    op.create_index(op.f("ix_hub_event_rsvps_org_id"), "hub_event_rsvps", ["org_id"], unique=False)
    op.create_table(
        "hub_reactions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("post_id", sa.UUID(), nullable=False),
        sa.Column("member_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('like', 'celebrate', 'insightful')", name="ck_hub_reactions_kind"),
        sa.ForeignKeyConstraint(["member_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["post_id"], ["hub_posts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("post_id", "member_id", "kind", name="uq_hub_reactions_post_member_kind"),
    )
    op.create_index(op.f("ix_hub_reactions_member_id"), "hub_reactions", ["member_id"], unique=False)
    op.create_index(op.f("ix_hub_reactions_org_id"), "hub_reactions", ["org_id"], unique=False)
    op.create_index(op.f("ix_hub_reactions_post_id"), "hub_reactions", ["post_id"], unique=False)


def downgrade():
    op.drop_table("hub_reactions")
    op.drop_table("hub_event_rsvps")
    op.drop_table("hub_comments")
    op.drop_table("hub_posts")
    op.drop_table("hub_order_requests")
    op.drop_table("hub_messages")
    op.drop_table("hub_group_members")
    op.drop_table("hub_events")
    op.drop_table("hub_reports")
    op.drop_table("hub_offers")
    op.drop_table("hub_notifications")
    op.drop_table("hub_groups")
    op.drop_table("hub_conversations")
    op.drop_table("hub_blocks")
    op.drop_table("hub_platform_admins")
    op.drop_table("hub_members")
    op.drop_table("hub_stories")
    op.drop_table("hub_business_profiles")
    op.drop_table("hub_audit_events")
    op.drop_table("hub_org_settings")
