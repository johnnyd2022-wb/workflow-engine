"""NAMEID-RETURN-CONTACT backfill: existing credit notes get their customer's Xero ContactID.

Revision ID: nameid_return_contact_fill_001
Revises: nameid_return_contact_001
Create Date: 2026-12-07

Fills ``xero_credit_notes.xero_contact_id`` on notes that have none, **only from a ContactID
already stored**, never from a name:

1. the note's own sync snapshot, ``raw_fields->>'contact_id'``;
2. else the invoices the note is allocated to, when every one of them is stored and they all carry
   the same ``xero_contact_id`` (Xero only allocates a credit note to its own contact's invoices).

Disagreeing, partly unknown or absent: left NULL. The next full Xero sync fills it; until then a
return against that note waits for a person to choose the customer.

Idempotent (only NULLs are filled). Reversible exactly: every row it fills is recorded in
``nameid_return_contact_backfill``; the downgrade clears those rows where the value is still the one
it wrote (a later sync's value is kept), then drops the record table.
"""

import sqlalchemy as sa
from alembic import op

revision = "nameid_return_contact_fill_001"
down_revision = "nameid_return_contact_001"
branch_labels = None
depends_on = None

RECORD = "nameid_return_contact_backfill"

CANDIDATES = """
    SELECT cn.id AS credit_note_id, left(cn.raw_fields->>'contact_id', 100) AS xero_contact_id
      FROM xero_credit_notes AS cn
     WHERE cn.xero_contact_id IS NULL
       AND coalesce(cn.raw_fields->>'contact_id', '') <> ''
    UNION ALL
    SELECT cn.id, min(inv.xero_contact_id)
      FROM xero_credit_notes AS cn
      CROSS JOIN LATERAL jsonb_array_elements_text(
           CASE WHEN jsonb_typeof(cn.allocated_invoice_ids) = 'array'
                THEN cn.allocated_invoice_ids ELSE '[]'::jsonb END
      ) AS allocated(xero_invoice_id)
      LEFT JOIN xero_invoices AS inv
        ON inv.org_id = cn.org_id
       AND inv.xero_tenant_id = cn.xero_tenant_id
       AND inv.xero_invoice_id = allocated.xero_invoice_id
     WHERE cn.xero_contact_id IS NULL
       AND coalesce(cn.raw_fields->>'contact_id', '') = ''
     GROUP BY cn.id
    HAVING count(DISTINCT inv.xero_contact_id) = 1
       AND count(*) = count(inv.xero_contact_id)
"""


def upgrade():
    op.create_table(
        RECORD,
        sa.Column("credit_note_id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("xero_contact_id", sa.String(100), nullable=False),
    )
    op.execute(sa.text(f"INSERT INTO {RECORD} (credit_note_id, xero_contact_id) {CANDIDATES}"))
    op.execute(
        sa.text(
            f"""
            UPDATE xero_credit_notes AS cn
               SET xero_contact_id = rec.xero_contact_id
              FROM {RECORD} AS rec
             WHERE cn.id = rec.credit_note_id
               AND cn.xero_contact_id IS NULL
            """
        )
    )


def downgrade():
    op.execute(
        sa.text(
            f"""
            UPDATE xero_credit_notes AS cn
               SET xero_contact_id = NULL
              FROM {RECORD} AS rec
             WHERE cn.id = rec.credit_note_id
               AND cn.xero_contact_id = rec.xero_contact_id
            """
        )
    )
    op.drop_table(RECORD)
