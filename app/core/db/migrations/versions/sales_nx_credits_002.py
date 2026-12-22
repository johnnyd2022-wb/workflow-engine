"""Pack size snapshot on credit-note lines (!852 review, SALES-NX-CREDITS).

A credited case comes back as its bottles. `xero_credit_note_lines.units_per_line` records how many
stock units one credited unit is, when the line is mapped, so editing the product mapping's pack size
after the fact no longer changes how much an existing credit can have returned, or when it stops
being pending. Existing mapped lines are backfilled from their mapping's current pack size, the value
they were already being read with; unmapped lines stay NULL.

Additive only; the downgrade drops the column.

Revision ID: sales_nx_credits_002
Revises: sales_nx_credits_001
"""

import sqlalchemy as sa
from alembic import op

revision = "sales_nx_credits_002"
down_revision = "sales_nx_credits_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("xero_credit_note_lines", sa.Column("units_per_line", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_xero_credit_note_lines_units_per_line_positive", "xero_credit_note_lines", "units_per_line >= 1"
    )
    op.execute(
        """
        UPDATE xero_credit_note_lines AS l
           SET units_per_line = COALESCE(m.units_per_line, 1)
          FROM product_mappings AS m
         WHERE m.org_id = l.org_id
           AND m.id = l.product_mapping_id
           AND l.units_per_line IS NULL
        """
    )


def downgrade():
    op.drop_constraint("ck_xero_credit_note_lines_units_per_line_positive", "xero_credit_note_lines", type_="check")
    op.drop_column("xero_credit_note_lines", "units_per_line")
