"""Costing facts (live-cogs 8.1a; spec .agents/specs/live-cogs.md, "Data model").

Facts only: every cost is computed on read from these rows (``engine.py``). Nothing here is
derived from anything else here.
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

# purchase_lines has a foreign key to xero_accounts: register that table in the metadata
# wherever these models are imported, not only where the CRM slice happens to be loaded.
from app.features.crm.models.xero_account import XeroAccount  # noqa: E402,F401

IN_KINDS = ("created", "added", "produced", "transfer_in", "reconciled_in")
OUT_KINDS = ("consumed",)
DIRECT_KINDS = ("created", "added")  # inflows a price fact can pay for


class CostFlow(TenantScoped, Base):
    """Every quantity into or out of a lot that cost cares about, in the lot's unit."""

    __tablename__ = "cost_flows"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_cost_flows_org_id"),
        UniqueConstraint("org_id", "source_key", name="uq_cost_flows_source_key"),
        ForeignKeyConstraint(
            ["org_id", "inventory_item_id"],
            ["inventory_items.org_id", "inventory_items.id"],
            name="fk_cost_flows_item",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "execution_id"],
            ["executions.org_id", "executions.id"],
            name="fk_cost_flows_execution",
            ondelete="CASCADE",
        ),
        # the step is this org's, and a step of that very execution
        ForeignKeyConstraint(
            ["org_id", "execution_id", "execution_step_id"],
            ["execution_steps.org_id", "execution_steps.execution_id", "execution_steps.id"],
            name="fk_cost_flows_execution_step",
            ondelete="CASCADE",
        ),
        CheckConstraint("quantity > 0", name="ck_cost_flows_quantity_positive"),
        CheckConstraint(
            "execution_step_id IS NULL OR execution_id IS NOT NULL", name="ck_cost_flows_step_needs_execution"
        ),
        CheckConstraint(
            "(direction = 'in' AND kind IN ('created','added','produced','transfer_in','reconciled_in'))"
            " OR (direction = 'out' AND kind = 'consumed')",
            name="ck_cost_flows_kind",
        ),
        CheckConstraint(
            "kind NOT IN ('produced','reconciled_in','consumed')"
            " OR (execution_id IS NOT NULL AND execution_step_id IS NOT NULL AND step_number IS NOT NULL)",
            name="ck_cost_flows_execution_kinds",
        ),
        Index("ix_cost_flows_item_direction", "org_id", "inventory_item_id", "direction"),
        Index("ix_cost_flows_execution_step", "org_id", "execution_id", "step_number"),
        Index("ix_cost_flows_execution_step_id", "execution_step_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_item_id = Column(UUID(as_uuid=True), nullable=False)
    direction = Column(String(3), nullable=False)
    kind = Column(String(20), nullable=False)
    quantity = Column(Numeric(18, 4), nullable=False)
    execution_id = Column(UUID(as_uuid=True), nullable=True)
    execution_step_id = Column(UUID(as_uuid=True), nullable=True)
    step_number = Column(Integer, nullable=True)
    source_output_id = Column(UUID(as_uuid=True), nullable=True)
    source_key = Column(String(200), nullable=False)
    write_reason = Column(String(50), nullable=False)
    reconstructed = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class LotCostEntry(TenantScoped, Base):
    """A cost with no purchase behind it: a typed price, or 'free'."""

    __tablename__ = "lot_cost_entries"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_lot_cost_entries_org_id"),
        ForeignKeyConstraint(
            ["org_id", "inventory_item_id"],
            ["inventory_items.org_id", "inventory_items.id"],
            name="fk_lot_cost_entries_item",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "cost_flow_id"],
            ["cost_flows.org_id", "cost_flows.id"],
            name="fk_lot_cost_entries_flow",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "created_by_user_id"],
            ["users.org_id", "users.id"],
            name="fk_lot_cost_entries_creator",
            ondelete="SET NULL (created_by_user_id)",
        ),
        CheckConstraint("kind IN ('manual','free')", name="ck_lot_cost_entries_kind"),
        CheckConstraint("amount >= 0", name="ck_lot_cost_entries_amount"),
        CheckConstraint("quantity > 0", name="ck_lot_cost_entries_quantity"),
        CheckConstraint("kind <> 'free' OR amount = 0", name="ck_lot_cost_entries_free_zero"),
        Index(
            "uq_lot_cost_entries_active_flow",
            "org_id",
            "inventory_item_id",
            "cost_flow_id",
            unique=True,
            postgresql_where=sa.text("is_active AND cost_flow_id IS NOT NULL"),
        ),
        Index(
            "uq_lot_cost_entries_active_whole_lot",
            "org_id",
            "inventory_item_id",
            unique=True,
            postgresql_where=sa.text("is_active AND cost_flow_id IS NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_item_id = Column(UUID(as_uuid=True), nullable=False)
    cost_flow_id = Column(UUID(as_uuid=True), nullable=True)
    kind = Column(String(10), nullable=False)
    amount = Column(Numeric(18, 4), nullable=False)
    quantity = Column(Numeric(18, 4), nullable=False)
    note = Column(String(500), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    created_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    deactivated_at = Column(DateTime(timezone=True), nullable=True)


class CostingSettings(TenantScoped, Base):
    """One row per org; absent means the defaults."""

    __tablename__ = "costing_settings"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_costing_settings_org_id"),
        UniqueConstraint("org_id", name="uq_costing_settings_org"),
        CheckConstraint("split_basis IN ('quantity','litres')", name="ck_costing_settings_split_basis"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    use_last_known_price = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    split_basis = Column(String(10), nullable=False, default="quantity", server_default="quantity")
    # 8.1h: opt-in. Off, every cost is exactly what it was before overheads existed.
    include_overheads = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    # 8.1b: purchases are fetched from start_date on, incrementally from purchases_cursor.
    start_date = Column(Date, nullable=True)
    purchases_cursor = Column(DateTime(timezone=True), nullable=True)
    purchases_tenant_id = Column(String(100), nullable=True)
    last_history_from = Column(Date, nullable=True)  # 8.1c-2: the last historical run, for "resume"
    last_history_to = Column(Date, nullable=True)
    base_currency = Column(String(3), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PurchaseDocument(TenantScoped, Base):
    """A purchase as the accounting system holds it (8.1b: Xero spend / receive money)."""

    __tablename__ = "purchase_documents"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_purchase_documents_org_id"),
        UniqueConstraint("org_id", "source", "external_id", name="uq_purchase_documents_external"),
        CheckConstraint("source IN ('xero_bank','xero_bill','xero_bill_credit')", name="ck_purchase_documents_source"),
        CheckConstraint("kind IN ('spend','refund')", name="ck_purchase_documents_kind"),
        CheckConstraint("status IN ('active','voided')", name="ck_purchase_documents_status"),
        CheckConstraint("fx_status IN ('ok','needs_rate')", name="ck_purchase_documents_fx"),
        Index("ix_purchase_documents_org_date", "org_id", "document_date"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source = Column(String(20), nullable=False)
    external_id = Column(String(100), nullable=False)
    xero_tenant_id = Column(String(100), nullable=True)
    kind = Column(String(10), nullable=False)
    payee_name = Column(String(255), nullable=True)
    xero_contact_id = Column(String(100), nullable=True)
    document_date = Column(Date, nullable=True)
    reference = Column(String(255), nullable=True)
    currency_code = Column(String(3), nullable=True)
    currency_rate = Column(Numeric(18, 8), nullable=True)
    fx_status = Column(String(12), nullable=False, default="ok", server_default="ok")
    status = Column(String(10), nullable=False)
    total_ex_tax = Column(Numeric(18, 4), nullable=True)
    total_tax = Column(Numeric(18, 4), nullable=True)
    bank_account_name = Column(String(255), nullable=True)
    is_reconciled = Column(Boolean, nullable=True)
    external_updated_at = Column(DateTime(timezone=True), nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PurchaseLine(TenantScoped, Base):
    """One line of a purchase, in base currency ex GST; refunds are negative."""

    __tablename__ = "purchase_lines"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_purchase_lines_org_id"),
        ForeignKeyConstraint(
            ["org_id", "document_id"],
            ["purchase_documents.org_id", "purchase_documents.id"],
            name="fk_purchase_lines_document",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "account_id"],
            ["xero_accounts.org_id", "xero_accounts.id"],
            name="fk_purchase_lines_account",
        ),
        CheckConstraint("treatment IN ('stock','not_stock','duty','overhead')", name="ck_purchase_lines_treatment"),
        CheckConstraint(
            "state IN ('open','partly_recorded','recorded','skipped','not_stock')", name="ck_purchase_lines_state"
        ),
        CheckConstraint(
            "review_reason IS NULL OR review_reason IN ('amount_changed','recoded','deleted_in_xero')",
            name="ck_purchase_lines_review",
        ),
        Index(
            "uq_purchase_lines_live_key",
            "org_id",
            "document_id",
            "line_key",
            unique=True,
            postgresql_where=sa.text("superseded_at IS NULL"),
        ),
        Index("ix_purchase_lines_org_account", "org_id", "account_id"),
        ForeignKeyConstraint(
            ["org_id", "treatment_rule_id"],
            ["purchase_rules.org_id", "purchase_rules.id"],
            name="fk_purchase_lines_rule",
            ondelete="SET NULL (treatment_rule_id)",
            use_alter=True,
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(UUID(as_uuid=True), nullable=False)
    account_id = Column(UUID(as_uuid=True), nullable=False)
    line_key = Column(String(120), nullable=False)
    position = Column(Integer, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    description = Column(String(4000), nullable=True)
    item_code = Column(String(100), nullable=True)
    quantity = Column(Numeric(18, 4), nullable=True)
    source_unit_amount = Column(Numeric(18, 6), nullable=True)  # as Xero sent it
    account_code = Column(String(50), nullable=True)
    account_name = Column(String(255), nullable=True)
    amount_ex_tax = Column(Numeric(18, 4), nullable=True)
    tax_amount = Column(Numeric(18, 4), nullable=True)
    treatment = Column(String(20), nullable=False)
    superseded_at = Column(DateTime(timezone=True), nullable=True)
    # 8.1c-1: what has been done with the line
    state = Column(String(20), nullable=False, default="open", server_default="open")
    not_stock_amount = Column(Numeric(18, 4), nullable=False, default=0, server_default="0")
    review_reason = Column(String(20), nullable=True)
    treatment_rule_id = Column(UUID(as_uuid=True), nullable=True)  # 8.1c-2: the rule that decided
    # 8.1h: the user marked this line as freight (landed cost on the same document's stock)
    freight = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PurchaseAllocation(TenantScoped, Base):
    """A purchase line paying for (part of) a lot's inflow; a negative one is a refund that
    lowers the lot's cost. Spec "8.1c-1 build contract"."""

    __tablename__ = "purchase_allocations"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_purchase_allocations_org_id"),
        UniqueConstraint("org_id", "purchase_line_id", "inventory_item_id", name="uq_purchase_allocations_line_lot"),
        ForeignKeyConstraint(
            ["org_id", "purchase_line_id"],
            ["purchase_lines.org_id", "purchase_lines.id"],
            name="fk_purchase_allocations_line",
        ),
        ForeignKeyConstraint(
            ["org_id", "inventory_item_id"],
            ["inventory_items.org_id", "inventory_items.id"],
            name="fk_purchase_allocations_item",
        ),
        ForeignKeyConstraint(
            ["org_id", "cost_flow_id"],
            ["cost_flows.org_id", "cost_flows.id"],
            name="fk_purchase_allocations_flow",
        ),
        CheckConstraint("status IN ('active','orphaned')", name="ck_purchase_allocations_status"),
        CheckConstraint(
            "(amount < 0 AND cost_flow_id IS NULL AND quantity = 0)"
            " OR (amount >= 0 AND cost_flow_id IS NOT NULL AND quantity > 0)",
            name="ck_purchase_allocations_shape",
        ),
        Index("ix_purchase_allocations_item", "org_id", "inventory_item_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    purchase_line_id = Column(UUID(as_uuid=True), nullable=False)
    inventory_item_id = Column(UUID(as_uuid=True), nullable=False)
    cost_flow_id = Column(UUID(as_uuid=True), nullable=True)
    amount = Column(Numeric(18, 4), nullable=False)
    quantity = Column(Numeric(18, 4), nullable=False)
    status = Column(String(10), nullable=False, default="active", server_default="active")
    orphaned_by = Column(String(10), nullable=True)  # void | gone | amount: why it was orphaned
    created_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PurchaseRule(TenantScoped, Base):
    """How to treat (and pre-fill) purchases matching a payee / description / account.
    Patterns are stored normalised. Spec "8.1c-2 build contract"."""

    __tablename__ = "purchase_rules"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_purchase_rules_org_id"),
        CheckConstraint(
            "account_code IS NOT NULL OR payee_pattern IS NOT NULL OR description_pattern IS NOT NULL",
            name="ck_purchase_rules_matcher",
        ),
        CheckConstraint("match_type IN ('exact','contains')", name="ck_purchase_rules_match_type"),
        CheckConstraint("treatment IN ('stock','not_stock','duty','overhead')", name="ck_purchase_rules_treatment"),
        CheckConstraint("template IS NULL OR treatment = 'stock'", name="ck_purchase_rules_template_stock"),
        Index(
            "uq_purchase_rules_matchers",
            "org_id",
            sa.text("coalesce(account_code, '')"),
            sa.text("coalesce(payee_pattern, '')"),
            sa.text("coalesce(description_pattern, '')"),
            "match_type",
            unique=True,
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_code = Column(String(50), nullable=True)
    payee_pattern = Column(String(255), nullable=True)
    payee_display = Column(String(255), nullable=True)  # as typed, for showing back
    description_pattern = Column(String(500), nullable=True)
    description_display = Column(String(500), nullable=True)
    match_type = Column(String(10), nullable=False, default="exact")
    treatment = Column(String(20), nullable=False)
    template = Column(JSONB(none_as_null=True), nullable=True)  # Python None is SQL NULL, not JSON null
    auto_record = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    is_active = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    created_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class OverheadRate(TenantScoped, Base):
    """A rate the org types for overheads absorbed into a batch (8.1h): per litre of finished
    product or per batch, from a date. Spec .agents/specs/live-cogs-overheads.md."""

    __tablename__ = "overhead_rates"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_overhead_rates_org_id"),
        ForeignKeyConstraint(
            ["org_id", "created_by_user_id"],
            ["users.org_id", "users.id"],
            name="fk_overhead_rates_creator",
            ondelete="SET NULL (created_by_user_id)",
        ),
        CheckConstraint("basis IN ('per_litre','per_batch')", name="ck_overhead_rates_basis"),
        CheckConstraint("amount >= 0", name="ck_overhead_rates_amount"),
        CheckConstraint("length(btrim(name)) BETWEEN 1 AND 80", name="ck_overhead_rates_name"),
        Index(
            "uq_overhead_rates_name_basis_date",
            "org_id",
            sa.text("lower(btrim(name))"),
            "basis",
            "effective_from",
            unique=True,
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(80), nullable=False)
    basis = Column(String(10), nullable=False)
    amount = Column(Numeric(18, 6), nullable=False)
    effective_from = Column(Date, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    created_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PaidForChoice(TenantScoped, Base):
    """Someone or something that pays for stock, on the short list a business sets up (wb LIVE-COGS-PAIDBY).
    Retired, never deleted: stock already marked with it still names it. See ``paid_for.py``."""

    __tablename__ = "paid_for_choices"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_paid_for_choices_org_id"),
        CheckConstraint("length(btrim(name)) BETWEEN 1 AND 60", name="ck_paid_for_choices_name"),
        Index(
            "uq_paid_for_choices_active_name",
            "org_id",
            sa.text("lower(btrim(name))"),
            unique=True,
            postgresql_where=sa.text("is_active"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(60), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class StockReceiptPayer(TenantScoped, Base):
    """Who paid for one delivery (a ``created`` or ``added`` cost flow). A note: it changes no cost."""

    __tablename__ = "stock_receipt_payers"
    __table_args__ = (
        UniqueConstraint("org_id", "cost_flow_id", name="uq_stock_receipt_payers_receipt"),
        ForeignKeyConstraint(
            ["org_id", "cost_flow_id"],
            ["cost_flows.org_id", "cost_flows.id"],
            name="fk_stock_receipt_payers_receipt",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "choice_id"],
            ["paid_for_choices.org_id", "paid_for_choices.id"],
            name="fk_stock_receipt_payers_choice",
        ),
        ForeignKeyConstraint(
            ["org_id", "recorded_by_user_id"],
            ["users.org_id", "users.id"],
            name="fk_stock_receipt_payers_recorder",
            ondelete="SET NULL (recorded_by_user_id)",
        ),
        Index("ix_stock_receipt_payers_choice", "org_id", "choice_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cost_flow_id = Column(UUID(as_uuid=True), nullable=False)
    choice_id = Column(UUID(as_uuid=True), nullable=False)
    recorded_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


SNAPSHOT_KINDS = ("month_end", "manual")
SNAPSHOT_TRIGGERS = ("xero_sync", "costing_read", "manual")
LINE_STATUSES = ("actual", "estimated", "partial", "unknown")
STOCK_CATEGORIES = ("raw", "in_production", "wip", "finished")
MOVEMENT_KINDS = (
    "purchase",
    "sale",
    "sample",
    "wastage",
    "variance",
    "transfer",
    "production_loss",
    "revaluation",
    "added_other",
    "rounding",
    "overhead_absorbed",  # 8.1h: overhead (a batch's rent and labour, freight) taken into stock
)


class StockValueSnapshot(TenantScoped, Base):
    """What the stock was worth at a cutoff (live-cogs 8.1g, "8.1g build contract").

    The quantities (its lines' ``quantity`` and ``quantity_basis``) are frozen when it is taken. A
    month-end snapshot's valuation is ``provisional`` until the month is closed (design review L1):
    reads re-price the frozen quantities with today's costs and write nothing. Closing writes the
    valuation once; from then on nothing here is updated, and later cost changes are shown beside it
    as "changes since close". A manual snapshot is closed when taken, unless an earlier month is still
    provisional: then it closes with that month.
    """

    __tablename__ = "stock_value_snapshots"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_stock_value_snapshots_org_id"),
        ForeignKeyConstraint(
            ["org_id", "taken_by_user_id"],
            ["users.org_id", "users.id"],
            name="fk_stock_value_snapshots_user",
            ondelete="SET NULL (taken_by_user_id)",
        ),
        ForeignKeyConstraint(
            ["org_id", "previous_snapshot_id"],
            ["stock_value_snapshots.org_id", "stock_value_snapshots.id"],
            name="fk_stock_value_snapshots_previous",
            ondelete="SET NULL (previous_snapshot_id)",
        ),
        ForeignKeyConstraint(
            ["org_id", "closed_by_user_id"],
            ["users.org_id", "users.id"],
            name="fk_stock_value_snapshots_closed_by",
            ondelete="SET NULL (closed_by_user_id)",
        ),
        CheckConstraint("kind IN ('month_end','manual')", name="ck_stock_value_snapshots_kind"),
        CheckConstraint("status IN ('provisional','closed')", name="ck_stock_value_snapshots_status"),
        CheckConstraint("trigger IN ('xero_sync','costing_read','manual')", name="ck_stock_value_snapshots_trigger"),
        CheckConstraint("quantity_basis IN ('exact','reconstructed')", name="ck_stock_value_snapshots_basis"),
        Index(
            "uq_stock_value_snapshots_month_end",
            "org_id",
            "as_of_date",
            unique=True,
            postgresql_where=sa.text("kind = 'month_end'"),
        ),
        Index("ix_stock_value_snapshots_cutoff", "org_id", "cutoff_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String(10), nullable=False)
    as_of_date = Column(Date, nullable=False)
    cutoff_at = Column(DateTime(timezone=True), nullable=False)
    taken_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    trigger = Column(String(15), nullable=False)
    taken_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    previous_snapshot_id = Column(UUID(as_uuid=True), nullable=True)
    quantity_basis = Column(String(15), nullable=False, default="exact", server_default="exact")
    currency = Column(String(3), nullable=True)
    total_value = Column(Numeric(18, 4), nullable=False, default=0)
    raw_value = Column(Numeric(18, 4), nullable=False, default=0)
    in_production_value = Column(Numeric(18, 4), nullable=False, default=0)
    wip_value = Column(Numeric(18, 4), nullable=False, default=0)
    finished_value = Column(Numeric(18, 4), nullable=False, default=0)
    actual_value = Column(Numeric(18, 4), nullable=False, default=0)
    estimated_value = Column(Numeric(18, 4), nullable=False, default=0)
    partial_value = Column(Numeric(18, 4), nullable=False, default=0)
    unknown_lots = Column(Integer, nullable=False, default=0)
    partial_lots = Column(Integer, nullable=False, default=0)
    lot_count = Column(Integer, nullable=False, default=0)
    purchases_value = Column(Numeric(18, 4), nullable=True)  # B for the window since the previous snapshot
    # provisional: valued on read from the frozen quantities; closed: the stored valuation is final
    status = Column(String(12), nullable=False, default="closed", server_default="closed")
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_by_user_id = Column(UUID(as_uuid=True), nullable=True)  # None: it closed itself
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class StockValueLine(TenantScoped, Base):
    """One lot, or one unfinished batch, in a snapshot, as it stood then (names kept as typed)."""

    __tablename__ = "stock_value_lines"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_stock_value_lines_org_id"),
        ForeignKeyConstraint(
            ["org_id", "snapshot_id"],
            ["stock_value_snapshots.org_id", "stock_value_snapshots.id"],
            name="fk_stock_value_lines_snapshot",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "inventory_item_id"],
            ["inventory_items.org_id", "inventory_items.id"],
            name="fk_stock_value_lines_item",
            ondelete="SET NULL (inventory_item_id)",
        ),
        ForeignKeyConstraint(
            ["org_id", "execution_id"],
            ["executions.org_id", "executions.id"],
            name="fk_stock_value_lines_execution",
            ondelete="SET NULL (execution_id)",
        ),
        CheckConstraint("line_type IN ('lot','in_production')", name="ck_stock_value_lines_type"),
        CheckConstraint("category IN ('raw','in_production','wip','finished')", name="ck_stock_value_lines_category"),
        CheckConstraint("status IN ('actual','estimated','partial','unknown')", name="ck_stock_value_lines_status"),
        Index("ix_stock_value_lines_snapshot", "org_id", "snapshot_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id = Column(UUID(as_uuid=True), nullable=False)
    line_type = Column(String(15), nullable=False)
    inventory_item_id = Column(UUID(as_uuid=True), nullable=True)
    execution_id = Column(UUID(as_uuid=True), nullable=True)
    name = Column(String(255), nullable=False)
    unit = Column(String(50), nullable=True)
    batch = Column(String(255), nullable=True)
    category = Column(String(15), nullable=False)
    quantity = Column(Numeric(18, 4), nullable=False, default=0)
    unit_cost = Column(Numeric(18, 6), nullable=True)  # null unless actual or estimated
    known_unit_cost = Column(Numeric(18, 6), nullable=True)  # the floor; null when nothing is costed
    value = Column(Numeric(18, 4), nullable=True)  # null when unknown: never 0
    status = Column(String(10), nullable=False)


class StockValueMovement(TenantScoped, Base):
    """A valued stock movement between two snapshots, written once with the later snapshot.

    ``value`` is its signed effect on stock value, so Σ value over a snapshot's movements is
    exactly closing minus opening.
    """

    __tablename__ = "stock_value_movements"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_stock_value_movements_org_id"),
        ForeignKeyConstraint(
            ["org_id", "snapshot_id"],
            ["stock_value_snapshots.org_id", "stock_value_snapshots.id"],
            name="fk_stock_value_movements_snapshot",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["org_id", "inventory_item_id"],
            ["inventory_items.org_id", "inventory_items.id"],
            name="fk_stock_value_movements_item",
            ondelete="SET NULL (inventory_item_id)",
        ),
        ForeignKeyConstraint(
            ["org_id", "execution_id"],
            ["executions.org_id", "executions.id"],
            name="fk_stock_value_movements_execution",
            ondelete="SET NULL (execution_id)",
        ),
        CheckConstraint(
            "kind IN ('purchase','sale','sample','wastage','variance','transfer','production_loss',"
            "'revaluation','added_other','rounding','overhead_absorbed')",
            name="ck_stock_value_movements_kind",
        ),
        Index("ix_stock_value_movements_snapshot", "org_id", "snapshot_id", "kind"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    snapshot_id = Column(UUID(as_uuid=True), nullable=False)
    kind = Column(String(20), nullable=False)
    inventory_item_id = Column(UUID(as_uuid=True), nullable=True)
    execution_id = Column(UUID(as_uuid=True), nullable=True)
    name = Column(String(255), nullable=True)
    quantity = Column(Numeric(18, 4), nullable=False, default=0)
    unit_cost = Column(Numeric(18, 6), nullable=True)
    value = Column(Numeric(18, 4), nullable=False)
