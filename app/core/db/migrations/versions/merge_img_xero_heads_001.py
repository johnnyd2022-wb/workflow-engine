"""Merge the two heads left by MR !790 and MR !794.

Revision ID: merge_img_xero_heads_001
Revises: alcohol_product_workflow_001, xero_sync_requests_001

Both MRs branched from cache_generations_003 and merged separately, leaving two heads
(CI's `alembic upgrade head` then fails). This revision only joins them: no schema change.
"""

from collections.abc import Sequence

revision: str = "merge_img_xero_heads_001"
down_revision: str | Sequence[str] | None = ("alcohol_product_workflow_001", "xero_sync_requests_001")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
