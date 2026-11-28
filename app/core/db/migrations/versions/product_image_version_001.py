"""Version product image URLs independently of the image row identity."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "product_image_version_001"
down_revision = "product_images_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "product_images",
        sa.Column(
            "version", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")
        ),
    )


def downgrade():
    op.drop_column("product_images", "version")
