"""Record the actor on Hub notifications for visibility checks."""

import sqlalchemy as sa
from alembic import op

revision = "hub_003"
down_revision = "hub_002"
branch_labels = None
depends_on = None


def upgrade():
    # Older notifications have no reliable actor identity. Keep their rows, but hide them.
    op.add_column("hub_notifications", sa.Column("actor_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_hub_notifications_actor", "hub_notifications", "hub_members", ["actor_id"], ["id"], ondelete="CASCADE"
    )


def downgrade():
    op.drop_constraint("fk_hub_notifications_actor", "hub_notifications", type_="foreignkey")
    op.drop_column("hub_notifications", "actor_id")
