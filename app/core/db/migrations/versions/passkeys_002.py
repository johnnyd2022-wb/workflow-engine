"""Passwordless, username-less passkey sign-in (wb AUTH-PASSKEYS-PASSWORDLESS, spec .agents/specs/passkeys.md).

``user_passkeys.discoverable``: whether the browser said the passkey is discoverable (``credProps.rk``) at
registration. Null when it didn't say, which includes every passkey registered before this revision; a successful
passwordless sign-in sets it true. Only drives the Settings label.

``webauthn_login_challenges``: challenges for a passwordless sign-in. Nobody is known when one is issued, so the
table has no org and no user (and holds no personal data): id, 32 random bytes, issue and expiry times, and when it
was used. Single use, 120 seconds.

Additive and reversible: downgrade drops only the new table and the new column.

Revision ID: passkeys_002
Revises: nameid_stocktake_places_002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "passkeys_002"
down_revision = "nameid_stocktake_places_002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("user_passkeys", sa.Column("discoverable", sa.Boolean(), nullable=True))
    op.create_table(
        "webauthn_login_challenges",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("challenge", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.TIMESTAMP(timezone=True)),
    )
    op.create_index("ix_webauthn_login_challenges_expires_at", "webauthn_login_challenges", ["expires_at"])


def downgrade():
    op.drop_index("ix_webauthn_login_challenges_expires_at", table_name="webauthn_login_challenges")
    op.drop_table("webauthn_login_challenges")
    op.drop_column("user_passkeys", "discoverable")
