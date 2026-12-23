"""DEMO-RESET: which organisations are demos the admin site built, so a reset can only wipe those.

Additive. Downgrade drops the table; the demo organisations themselves stay."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "demo_organisations_001"
down_revision = "sales_nx_report_units_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "demo_organisations",
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organisations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("company", sa.String(20), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("built_by", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("company IN ('new', 'established')", name="ck_demo_organisations_company"),
        sa.CheckConstraint("state IN ('building', 'ready')", name="ck_demo_organisations_state"),
    )
    op.create_index(
        "uq_demo_organisations_ready",
        "demo_organisations",
        ["company"],
        unique=True,
        postgresql_where=sa.text("state = 'ready'"),
    )


def downgrade():
    op.drop_table("demo_organisations")
