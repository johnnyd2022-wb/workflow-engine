"""ACCOUNT-CLOSE: organisation_status CLOSING and the org_closures record.

Additive. Downgrade turns any CLOSING organisation into SUSPENDED (so nobody regains access) and drops
org_closures, which loses closure records: destructive on downgrade only.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "account_close_001"
down_revision = "merge_packsize_contacts_001"
branch_labels = None
depends_on = None


def upgrade():
    # ADD VALUE commits on its own in an autocommit block (it cannot be used in the transaction that adds it).
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE organisation_status ADD VALUE IF NOT EXISTS 'CLOSING'")
    op.create_table(
        "org_closures",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("closed_by_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("grace_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reopened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reopened_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", sa.String(255), nullable=True),
        sa.Column("erased_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("erased_by", sa.String(255), nullable=True),
        sa.Column("row_counts", postgresql.JSONB(), nullable=True),
        sa.CheckConstraint("status IN ('closing', 'reopened', 'cancelled', 'erased')", name="ck_org_closures_status"),
    )
    op.create_index("ix_org_closures_org_id", "org_closures", ["org_id"])
    op.create_index("ix_org_closures_due", "org_closures", ["status", "grace_until"])
    op.create_index(
        "uq_org_closures_open", "org_closures", ["org_id"], unique=True, postgresql_where=sa.text("status = 'closing'")
    )


def downgrade():
    op.drop_index("uq_org_closures_open", table_name="org_closures")
    op.drop_index("ix_org_closures_due", table_name="org_closures")
    op.drop_index("ix_org_closures_org_id", table_name="org_closures")
    op.drop_table("org_closures")
    op.execute("UPDATE organisations SET status = 'SUSPENDED' WHERE status = 'CLOSING'")
    op.execute("ALTER TABLE organisations ALTER COLUMN status DROP DEFAULT")
    op.execute("ALTER TABLE organisations ALTER COLUMN status TYPE text USING status::text")
    op.execute("DROP TYPE organisation_status")
    op.execute("CREATE TYPE organisation_status AS ENUM ('ACTIVE', 'SUSPENDED')")
    op.execute(
        "ALTER TABLE organisations ALTER COLUMN status TYPE organisation_status USING status::organisation_status"
    )
