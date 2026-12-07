"""Passkeys as a second factor (wb AUTH-PASSKEYS, spec .agents/specs/passkeys.md).

``user_passkeys``: WebAuthn credentials, many per user, ``credential_id`` unique across every
account. ``webauthn_challenges``: server-side challenges, so each is used once (the session is a
signed cookie and can be replayed). Pending second-factor sign-ins are also stored server-side. All are tenant-scoped, and a composite foreign key to
``users(org_id, id)`` keeps a row inside its user's org.

Additive and reversible: downgrade drops only the new tables.

Revision ID: passkeys_001
Revises: nameid_fifo_backfill_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "passkeys_001"
down_revision = "nameid_fifo_backfill_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "user_passkeys",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("credential_id", sa.LargeBinary(), nullable=False),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("transports", JSONB, nullable=False, server_default="[]"),
        sa.Column("aaguid", sa.String(36)),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("device_type", sa.String(16), nullable=False),
        sa.Column("backup_eligible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("backed_up", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", sa.TIMESTAMP(timezone=True)),
        sa.ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_user_passkeys_org_user",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("credential_id", name="uq_user_passkeys_credential_id"),
        sa.CheckConstraint("device_type IN ('single_device', 'multi_device')", name="ck_user_passkeys_device_type"),
        sa.CheckConstraint("sign_count >= 0", name="ck_user_passkeys_sign_count"),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 64", name="ck_user_passkeys_name"),
    )
    op.create_index("ix_user_passkeys_org_id", "user_passkeys", ["org_id"])
    op.create_index("ix_user_passkeys_org_user", "user_passkeys", ["org_id", "user_id"])

    op.create_table(
        "webauthn_challenges",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("challenge", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.TIMESTAMP(timezone=True)),
        sa.ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_webauthn_challenges_org_user",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("purpose IN ('register', 'authenticate')", name="ck_webauthn_challenges_purpose"),
    )
    op.create_index("ix_webauthn_challenges_org_id", "webauthn_challenges", ["org_id"])
    op.create_index("ix_webauthn_challenges_org_user", "webauthn_challenges", ["org_id", "user_id", "purpose"])

    op.create_table(
        "pending_two_factor_logins",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["users.org_id", "users.id"],
            name="fk_pending_two_factor_logins_org_user",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_pending_two_factor_logins_org_expiry", "pending_two_factor_logins", ["org_id", "expires_at"])


def downgrade():
    op.drop_table("pending_two_factor_logins")
    op.drop_index("ix_webauthn_challenges_org_user", table_name="webauthn_challenges")
    op.drop_index("ix_webauthn_challenges_org_id", table_name="webauthn_challenges")
    op.drop_table("webauthn_challenges")
    op.drop_index("ix_user_passkeys_org_user", table_name="user_passkeys")
    op.drop_index("ix_user_passkeys_org_id", table_name="user_passkeys")
    op.drop_table("user_passkeys")
