"""Signed-out sessions, so logout ends a session on the server too (wb FLAKE-LOGOUT-E2E).

The session is a signed cookie. Clearing it on logout leaves every earlier copy valid, and a
request still in flight at logout writes one back. Each signed-in session now carries a random
id; logout records it in ``revoked_sessions`` and ``tenant_context`` refuses it. Rows are kept
only until the cookie would have expired anyway. Tenant-scoped, with a composite foreign key to
``users(org_id, id)`` keeping a row inside its user's org.

Additive and reversible: downgrade drops only the new table. Losing its rows would let
signed-out cookies sign in again until they expire, so downgrade only when rolling back.

Revision ID: session_revocation_001
Revises: nameid_stocktake_places_002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "session_revocation_001"
down_revision = "nameid_stocktake_places_002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "revoked_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_revoked_sessions_org_user",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_revoked_sessions_org_id", "revoked_sessions", ["org_id"])
    op.create_index("ix_revoked_sessions_org_expiry", "revoked_sessions", ["org_id", "expires_at"])


def downgrade():
    op.drop_index("ix_revoked_sessions_org_expiry", table_name="revoked_sessions")
    op.drop_index("ix_revoked_sessions_org_id", table_name="revoked_sessions")
    op.drop_table("revoked_sessions")
