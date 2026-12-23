"""An organisation may trust Google as the second step for its own Workspace domain (S2S-GOOGLE-2FA).

Additive and empty for everyone, so every organisation keeps asking for a code. Downgrade drops the choice,
which asks for the code again."""

import sqlalchemy as sa
from alembic import op

revision = "google_second_factor_001"
down_revision = "demo_organisations_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("organisations", sa.Column("google_second_factor_domain", sa.String(253), nullable=True))


def downgrade():
    op.drop_column("organisations", "google_second_factor_domain")
