"""Private links that open one frozen copy of the evidence pack (WB AUDIT-CONNECT).

Adds one empty table and changes no rows: nothing is shared until somebody makes a link.
Downgrade drops the table, so every link stops working.

Revision ID: evidence_pack_links_001
Revises: excise_credit_answers_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "evidence_pack_links_001"
down_revision = "excise_credit_answers_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evidence_pack_links",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("business_name", sa.String(255), nullable=False),
        sa.Column("label", sa.String(100), nullable=True),
        sa.Column("content", sa.LargeBinary(), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("token_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("shared_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("open_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_opened_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_opened_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint("(token_hash IS NULL) = (expires_at IS NULL)", name="ck_evidence_pack_link_expires"),
        sa.CheckConstraint("cancelled_at IS NULL OR content IS NULL", name="ck_evidence_pack_link_cancelled_wiped"),
    )
    op.create_index("ix_evidence_pack_links_org_id", "evidence_pack_links", ["org_id"])


def downgrade() -> None:
    op.drop_table("evidence_pack_links")
