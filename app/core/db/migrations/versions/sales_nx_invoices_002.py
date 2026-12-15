"""Give existing custom roles that can record sales the new invoice-approve permission.

Founder decision 7 (2026-12-16, SALES-NX-INVOICES): approving a Biz-E invoice needs its own
permission, ``sales.invoice.approve``, granted to the logical roles for now. Built-in roles get it in
code (``access_policy.ROLE_PERMISSIONS``: Admin, Staff, Sales). Custom roles store theirs in
``org_roles.permissions``: those holding ``sales.record`` get it here, so nobody who can make an
invoice today loses the ability to approve one. Auditor-based roles never do. Safe to re-run. The
downgrade removes exactly this one string from every role and nothing else.

Revision ID: sales_nx_invoices_002
Revises: sales_nx_invoices_001
"""

import sqlalchemy as sa
from alembic import op

revision = "sales_nx_invoices_002"
down_revision = "sales_nx_invoices_001"
branch_labels = None
depends_on = None

PERMISSION = "sales.invoice.approve"


def upgrade():
    op.execute(
        sa.text(
            "UPDATE org_roles SET permissions = ("
            "  SELECT jsonb_agg(DISTINCT p ORDER BY p) FROM jsonb_array_elements_text("
            "    permissions || jsonb_build_array(CAST(:perm AS text))) AS p"
            ") WHERE base_role <> 'auditor' AND permissions ? 'sales.record' AND NOT permissions ? :perm"
        ).bindparams(perm=PERMISSION)
    )


def downgrade():
    op.execute(
        sa.text("UPDATE org_roles SET permissions = permissions - CAST(:perm AS text) WHERE permissions ? :perm").bindparams(
            perm=PERMISSION
        )
    )
