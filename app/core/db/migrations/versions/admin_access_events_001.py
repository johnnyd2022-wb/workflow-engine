"""A record of staff admin-site sign-ins, refusals and sign-outs (wb ADMIN-PLATFORM-LOG).

These went to the container's log only, which goes when the container is replaced. Changes to an
organisation are already in its own audit log; signing in belongs to no organisation, so it needs a
table with no org.

Additive and reversible: downgrade drops only the new table, and the records in it.

Revision ID: admin_access_events_001
Revises: sales_nx_credits_003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "admin_access_events_001"
down_revision = "sales_nx_credits_003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "admin_access_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("event", sa.String(16), nullable=False),
        sa.Column("method", sa.String(16), nullable=True),
        sa.Column("reason", sa.String(40), nullable=True),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("ip", sa.String(45), nullable=True),
        sa.Column("at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="1"),
        sa.Column("refusal_key", sa.String(64), nullable=True),
        sa.CheckConstraint("event IN ('signed_in', 'refused', 'signed_out')", name="ck_admin_access_events_event"),
    )
    op.create_index("ix_admin_access_events_last_at", "admin_access_events", ["last_at"])
    op.create_index("uq_admin_access_events_refusal_key", "admin_access_events", ["refusal_key"], unique=True)


def downgrade():
    op.drop_table("admin_access_events")
