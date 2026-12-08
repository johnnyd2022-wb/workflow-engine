"""A per-user session generation, so a credential or access change can end every session (wb SESSION-END-ON-ACCOUNT-CHANGE).

A signed-in session is a signed cookie, and there is no per-user index of the sessions a person holds, so
nothing could end "all of this person's sessions" except a password change (GL-A02's ``auth_stamp``). The
session stamp now also covers ``users.session_generation``: bumping it ends every session signed in before.
Generation 0 gives exactly the old stamp, so deploying this signs no one out.

Additive and reversible: a constant default, so Postgres adds the column without rewriting ``users``.
Downgrade drops the column; sessions still carrying a stamp from a non-zero generation then end once.

Revision ID: session_generation_001
Revises: admin_session_revocation_001
"""

import sqlalchemy as sa
from alembic import op

revision = "session_generation_001"
down_revision = "admin_session_revocation_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("session_generation", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("users", "session_generation")
