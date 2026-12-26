"""Whether a possible duty credit was claimed back from Customs (WB EXCISE-RETURNED-DUTY-PAID).

Adds one empty table and changes no rows. Downgrade refuses while the table holds any answer: without them, bottles
whose duty was refunded would be treated as duty paid.

Revision ID: excise_credit_answers_001
Revises: excise_left_out_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "excise_credit_answers_001"
down_revision = "excise_left_out_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "excise_credit_answers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("record", sa.String(255), nullable=False),
        sa.Column("claimed", sa.Boolean(), nullable=False),
        sa.Column("answered_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("answered_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )
    op.create_index("ix_excise_credit_answers_org_record", "excise_credit_answers", ["org_id", "record"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM excise_credit_answers LIMIT 1")).first():
        raise RuntimeError("Somebody has said which duty credits were claimed; dropping that would lose duty owed")
    op.drop_table("excise_credit_answers")
