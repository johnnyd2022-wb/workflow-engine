"""One customer history when connecting Xero (SALES-NX-IDENTITY).

New ``crm_customer_links``: which Xero contact a Sales customer is, per Xero organisation, with what is
needed to undo a link. New ``xero_contacts.xero_kept_fields``: details edited in Biz-E that a sync must not
overwrite. Additive, and no rows are written, so nothing changes for an existing org.

The downgrade refuses while any customer is linked: the table holds the only record of what an undo must
put back, and of the contacts a customer was in earlier Xero organisations.

Revision ID: sales_nx_identity_001
Revises: billing_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "sales_nx_identity_001"
down_revision = "billing_001"
branch_labels = None
depends_on = None

LINKED = sa.text("status = 'linked'")


def _fk(target, ondelete):
    return sa.ForeignKey(target, ondelete=ondelete)


def upgrade():
    uuid = UUID(as_uuid=True)
    op.add_column("xero_contacts", sa.Column("xero_kept_fields", JSONB, nullable=True))
    op.create_table(
        "crm_customer_links",
        sa.Column("id", uuid, primary_key=True),
        sa.Column("org_id", uuid, _fk("organisations.id", "CASCADE"), nullable=False),
        sa.Column("contact_id", uuid, _fk("xero_contacts.id", "CASCADE"), nullable=False),
        sa.Column("xero_tenant_id", sa.String(100), nullable=False),
        sa.Column("xero_contact_id", sa.String(100), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("folded_contact_id", uuid, nullable=True),
        sa.Column("snapshot", JSONB, nullable=True),
        sa.Column("moved", JSONB, nullable=True),
        sa.Column("evidence", JSONB, nullable=True),
        sa.Column("decided_by", uuid, _fk("users.id", "SET NULL"), nullable=True),
        sa.Column("decided_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("undone_by", uuid, _fk("users.id", "SET NULL"), nullable=True),
        sa.Column("undone_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('linked', 'separate', 'unlinked')", name="ck_crm_customer_links_status"),
    )
    op.create_index("ix_crm_customer_links_org_id", "crm_customer_links", ["org_id"])
    op.create_index("ix_crm_customer_links_contact_id", "crm_customer_links", ["contact_id"])
    op.create_index("ix_crm_customer_links_folded", "crm_customer_links", ["org_id", "folded_contact_id"])
    op.create_index(
        "uq_crm_customer_links_xero",
        "crm_customer_links",
        ["org_id", "xero_tenant_id", "xero_contact_id"],
        unique=True,
        postgresql_where=LINKED,
    )
    op.create_index(
        "uq_crm_customer_links_contact",
        "crm_customer_links",
        ["org_id", "contact_id", "xero_tenant_id"],
        unique=True,
        postgresql_where=LINKED,
    )


def downgrade():
    linked = op.get_bind().execute(sa.text("SELECT count(*) FROM crm_customer_links WHERE status = 'linked'")).scalar()
    if linked:
        raise RuntimeError(
            f"{linked} customer(s) are linked to a Xero contact. Dropping the table would lose what is needed "
            "to undo those links. Undo them first."
        )
    op.drop_table("crm_customer_links")
    op.drop_column("xero_contacts", "xero_kept_fields")
