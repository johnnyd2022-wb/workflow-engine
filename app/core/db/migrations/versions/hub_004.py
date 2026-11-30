"""Add anonymous Hub writing and concealed content blocks."""

import sqlalchemy as sa
from alembic import op

revision = "hub_004"
down_revision = "hub_003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("hub_org_settings", sa.Column("anonymous", sa.Boolean(), nullable=True))
    for table in ("hub_posts", "hub_comments"):
        op.add_column(table, sa.Column("anonymous", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "hub_anonymous_blocks",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("blocker_id", sa.UUID(), nullable=False),
        sa.Column("author_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organisations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["blocker_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["author_id"], ["hub_members.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("blocker_id", "author_id"),
        sa.CheckConstraint("blocker_id <> author_id", name="ck_hub_anonymous_blocks_not_self"),
    )
    op.create_index("ix_hub_anonymous_blocks_org_id", "hub_anonymous_blocks", ["org_id"])


def downgrade():
    # Older application code would expose the authors of anonymous content.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM hub_posts WHERE anonymous)
                OR EXISTS (SELECT 1 FROM hub_comments WHERE anonymous) THEN
                RAISE EXCEPTION 'Resolve existing anonymous Hub content before downgrading hub_004.';
            END IF;
        END
        $$;
    """)
    op.drop_table("hub_anonymous_blocks")
    for table in ("hub_posts", "hub_comments"):
        op.drop_column(table, "anonymous")
    op.drop_column("hub_org_settings", "anonymous")
