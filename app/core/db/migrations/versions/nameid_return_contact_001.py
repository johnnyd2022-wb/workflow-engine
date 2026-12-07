"""NAMEID-RETURN-CONTACT: a credit note keeps its customer's Xero ContactID.

Revision ID: nameid_return_contact_001
Revises: nameid_excise_001
Create Date: 2026-12-07

A customer return recorded against a Xero credit note found its customer by the note's contact
*name* (``XeroContact.name == xero_credit_notes.contact``, lowest UUID first), so two customers with
one name sent the return to the wrong customer's history and recall list (audit
``.agents/reports/audit/name-as-id-2026-12.md`` F4). Returns now resolve the customer through
Xero's ``Contact.ContactID`` (``xero_contacts.xero_contact_id``), and wait for a person to choose
when the note has none.

This revision adds the nullable column ``xero_credit_notes.xero_contact_id`` (Xero's ContactID;
new syncs fill it). Existing notes are filled by ``nameid_return_contact_fill_001``, from
stored ContactIDs only.

Additive and reversible: the downgrade drops the column.
"""

import sqlalchemy as sa
from alembic import op

revision = "nameid_return_contact_001"
down_revision = "nameid_excise_001"
branch_labels = None
depends_on = None

TABLE = "xero_credit_notes"
COLUMN = "xero_contact_id"


def upgrade():
    op.add_column(TABLE, sa.Column(COLUMN, sa.String(100), nullable=True))


def downgrade():
    op.drop_column(TABLE, COLUMN)
