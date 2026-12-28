"""A counted line remembers the last stock event before it, so a later correction can be told apart."""

import sqlalchemy as sa
from alembic import op

revision = "stocktake_counted_seq_001"
down_revision = "closure_uploads_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("stocktake_lines", sa.Column("counted_after_seq", sa.BigInteger()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("stocktake_lines", "counted_after_seq")
