"""Merge the two alembic heads left on main by !874 and !880.

Revision ID: merge_packsize_contacts_001
Revises: sale_line_pack_size_001, mcp_share_contacts_001
Create Date: 2026-12-22

Both branched off hub_product_001 and merged without being rebased onto each other, so
`alembic upgrade head` on main fails with "Multiple head revisions". They touch different
tables (crm_sales_fifo_allocations and mcp_org_settings), so this is an empty merge: it only
gives the graph one head again, from a fresh database or one that already has either or both.
"""

from collections.abc import Sequence

revision: str = "merge_packsize_contacts_001"
down_revision: tuple[str, ...] | str | None = ("sale_line_pack_size_001", "mcp_share_contacts_001")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
