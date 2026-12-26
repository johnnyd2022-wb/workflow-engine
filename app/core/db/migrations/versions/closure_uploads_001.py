"""Erased closures with no completion time are durable upload cleanup jobs."""

import sqlalchemy as sa
from alembic import op

revision = "closure_uploads_001"
down_revision = "excise_credit_answers_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("org_closures", sa.Column("uploads_removed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("org_closures", "uploads_removed_at")
