"""A stocktake resolution remembers which recorded wastage the person said was a separate loss."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "stocktake_other_wastage_001"
down_revision = "stocktake_counted_seq_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "stocktake_resolutions", sa.Column("different_wastage_ids", postgresql.ARRAY(postgresql.UUID(as_uuid=True)))
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("stocktake_resolutions", "different_wastage_ids")
