"""Independent staff and contract portal passkeys. No changes to existing identities."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "site_passkeys_001"
down_revision = "session_generation_001"
branch_labels = None
depends_on = None


def _key_columns():
    return (
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("credential_id", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
    )


def upgrade():
    op.create_table(
        "admin_passkeys",
        *_key_columns(),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
    )
    op.create_table(
        "contract_portal_passkeys",
        *_key_columns(),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("customer_id", UUID(as_uuid=True), nullable=False),
        sa.Column("principal_id", UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["org_id", "customer_id", "principal_id"],
            [
                "contract_portal_principals.org_id",
                "contract_portal_principals.customer_id",
                "contract_portal_principals.id",
            ],
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_contract_portal_passkeys_org_id", "contract_portal_passkeys", ["org_id"])


def downgrade():
    op.drop_table("contract_portal_passkeys")
    op.drop_table("admin_passkeys")
