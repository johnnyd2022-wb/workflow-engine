"""Independent staff and contract portal passkeys. No changes to existing identities."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "site_passkeys_001"
down_revision = "cache_generations_004"
branch_labels = None
depends_on = None


def _key_columns(table):
    return (
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("credential_id", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("sign_count >= 0", name=f"ck_{table}_sign_count"),
        sa.CheckConstraint("octet_length(credential_id) BETWEEN 1 AND 1023", name=f"ck_{table}_credential_id"),
    )


def upgrade():
    op.create_table(
        "admin_identities",
        sa.Column("email", sa.String(255), primary_key=True),
        sa.Column("subject", sa.String(255)),
        sa.Column("session_generation", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "admin_passkeys",
        *_key_columns("admin_passkeys"),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
    )
    op.create_table(
        "contract_portal_passkeys",
        *_key_columns("contract_portal_passkeys"),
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
    op.drop_table("admin_identities")
