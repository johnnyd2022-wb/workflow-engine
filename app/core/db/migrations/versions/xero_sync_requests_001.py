"""The Xero sync queue and worker heartbeat (wb XERO-BG-SYNC, spec .agents/specs/xero_sync.md).

Web requests insert a ``queued`` row into ``xero_sync_requests``; the standalone worker
(``workflow xero worker``) claims rows with ``FOR UPDATE SKIP LOCKED``. The partial unique index makes
coalescing race-safe: at most one queued row per (org, kind, coalesce_key), so a second "Sync now" while
one is waiting gets the existing row back from ``INSERT ... ON CONFLICT DO NOTHING``.

``xero_sync_heartbeats`` is operational, not tenant data: one row per worker process.

Additive and reversible: two new tables, nothing existing changes. Downgrade drops only them.

Revision ID: xero_sync_requests_001
Revises: cache_generations_003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "xero_sync_requests_001"
down_revision = "cache_generations_003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "xero_sync_requests",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            UUID(as_uuid=True),
            sa.ForeignKey("organisations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("coalesce_key", sa.String(64), nullable=False, server_default=""),
        sa.Column("triggered_by", sa.String(50), nullable=False),
        sa.Column("requested_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("requested_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("not_before", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("sync_job_id", UUID(as_uuid=True), sa.ForeignKey("xero_sync_jobs.id", ondelete="SET NULL")),
        sa.Column("coalesced_into", UUID(as_uuid=True)),
        # The worker process running it (its heartbeat row): a running row whose worker stopped beating is
        # reclaimed by the next worker.
        sa.Column("worker_id", sa.String(64)),
        sa.Column("params", JSONB, nullable=False, server_default="{}"),
        sa.Column("result", JSONB),
        sa.Column("error_code", sa.String(40)),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "kind IN ('incremental', 'full', 'historical_purchases')", name="ck_xero_sync_requests_kind"
        ),
        sa.CheckConstraint("status IN ('queued', 'running', 'done', 'failed')", name="ck_xero_sync_requests_status"),
    )
    op.create_index("ix_xero_sync_requests_org_id", "xero_sync_requests", ["org_id"])
    op.create_index(
        "uq_xero_sync_requests_queued",
        "xero_sync_requests",
        ["org_id", "kind", "coalesce_key"],
        unique=True,
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_xero_sync_requests_claim",
        "xero_sync_requests",
        ["not_before"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_xero_sync_requests_org_requested", "xero_sync_requests", ["org_id", sa.text("requested_at DESC")]
    )

    op.create_table(
        "xero_sync_heartbeats",
        sa.Column("worker_id", sa.String(64), primary_key=True),
        sa.Column("hostname", sa.String(255), nullable=False),
        sa.Column("pid", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("beat_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    op.drop_table("xero_sync_heartbeats")
    op.drop_index("ix_xero_sync_requests_org_requested", table_name="xero_sync_requests")
    op.drop_index("ix_xero_sync_requests_claim", table_name="xero_sync_requests")
    op.drop_index("uq_xero_sync_requests_queued", table_name="xero_sync_requests")
    op.drop_index("ix_xero_sync_requests_org_id", table_name="xero_sync_requests")
    op.drop_table("xero_sync_requests")
