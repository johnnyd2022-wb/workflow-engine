"""Signed-out staff admin-site sessions, so admin sign-out ends a session on the server too (wb ADMIN-LOGOUT-REVOKE).

The admin site's session is a signed cookie (``bize_admin_session``). Clearing it on sign-out left every
earlier copy valid until its idle or absolute limit. Each admin session now carries a random id; sign-out
records it here and ``require_admin`` refuses it. The same mechanism as ``revoked_sessions``
(session_revocation_001), in a table of its own because staff are not users of any organisation: that
table's rows are tied to ``users(org_id, id)``. No org, no user, nothing personal: an id and two times.
Rows are kept only until the session would have expired anyway.

Additive and reversible: downgrade drops only the new table. Losing its rows would let signed-out admin
cookies sign in again until they expire (at most SESSION_HOURS), so downgrade only when rolling back.

Revision ID: admin_session_revocation_001
Revises: session_revocation_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "admin_session_revocation_001"
down_revision = "session_revocation_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "revoked_admin_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )
    op.create_index("ix_revoked_admin_sessions_expires_at", "revoked_admin_sessions", ["expires_at"])


def downgrade():
    op.drop_index("ix_revoked_admin_sessions_expires_at", table_name="revoked_admin_sessions")
    op.drop_table("revoked_admin_sessions")
