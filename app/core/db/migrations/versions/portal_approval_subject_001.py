"""S2S-PORTAL-REST: ask a contract customer to approve something that isn't a document, such as a sample.

An approval names a shared document or says in words what it is about, never both. One asked by
mistake can be withdrawn until it is answered. Existing approvals are untouched. Downgrade refuses
while any approval has no document, because the old table can't hold it."""

import sqlalchemy as sa
from alembic import op

revision = "portal_approval_subject_001"
down_revision = "contract_goods_owner_001"
branch_labels = None
depends_on = None

TABLE = "contract_portal_approvals"
GUARD = """CREATE OR REPLACE FUNCTION guard_portal_approval_final() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.responded_at IS NOT NULL OR OLD.withdrawn_at IS NOT NULL OR
     ROW(NEW.id,NEW.org_id,NEW.order_id,NEW.customer_id,NEW.document_id,NEW.prompt,NEW.requested_by,NEW.requested_at,NEW.subject)
     IS DISTINCT FROM
     ROW(OLD.id,OLD.org_id,OLD.order_id,OLD.customer_id,OLD.document_id,OLD.prompt,OLD.requested_by,OLD.requested_at,OLD.subject) THEN
    RAISE EXCEPTION 'Portal approval request or response is immutable';
  END IF;
  RETURN NEW;
END $$"""
# As portal_approvals_001 made it.
GUARD_BEFORE = """CREATE OR REPLACE FUNCTION guard_portal_approval_final() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.responded_at IS NOT NULL OR
     ROW(NEW.id,NEW.org_id,NEW.order_id,NEW.customer_id,NEW.document_id,NEW.prompt,NEW.requested_by,NEW.requested_at)
     IS DISTINCT FROM
     ROW(OLD.id,OLD.org_id,OLD.order_id,OLD.customer_id,OLD.document_id,OLD.prompt,OLD.requested_by,OLD.requested_at) THEN
    RAISE EXCEPTION 'Portal approval request or response is immutable';
  END IF;
  RETURN NEW;
END $$"""


def upgrade():
    op.add_column(TABLE, sa.Column("subject", sa.String(255), nullable=True))
    op.add_column(TABLE, sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column(TABLE, "document_id", nullable=True)
    op.create_check_constraint("ck_portal_approval_about", TABLE, "(document_id IS NULL) <> (subject IS NULL)")
    op.create_check_constraint(
        "ck_portal_approval_withdrawn", TABLE, "withdrawn_at IS NULL OR (responded_at IS NULL AND subject IS NOT NULL)"
    )
    op.execute(GUARD)


def downgrade():
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM contract_portal_approvals WHERE document_id IS NULL LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Some approvals have no document; downgrading would lose the customer's answers")
    op.execute(GUARD_BEFORE)
    op.drop_constraint("ck_portal_approval_withdrawn", TABLE, type_="check")
    op.drop_constraint("ck_portal_approval_about", TABLE, type_="check")
    op.alter_column(TABLE, "document_id", nullable=False)
    op.drop_column(TABLE, "withdrawn_at")
    op.drop_column(TABLE, "subject")
