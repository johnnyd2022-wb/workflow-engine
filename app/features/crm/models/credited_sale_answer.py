"""Whether the goods of a sale credited before it took any stock went out (WB CRM-MATCH-CREDITED-SALE)."""

import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Column, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now


class CreditedSaleAnswer(TenantScoped, Base):
    __tablename__ = "crm_credited_sale_answers"
    __table_args__ = (
        UniqueConstraint("org_id", "xero_invoice_id", "xero_line_key", name="uq_credited_sale_answer_line"),
        CheckConstraint(
            "units_not_sent >= 0 AND units_not_sent <= units_credited AND units_credited <= units_sold",
            name="ck_credited_sale_answer_units",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The sale line, by the keys its stock is recorded under (sales_fifo_allocations): Xero's own ids, or
    # "bize:<id>" for a biz-e invoice.
    xero_invoice_id = Column(String(100), nullable=False)
    xero_line_key = Column(String(160), nullable=False)
    # What the answer was given about, in stock units. If either has changed and no stock was taken, it is asked again.
    units_sold = Column(Numeric(18, 4), nullable=False)
    units_credited = Column(Numeric(18, 4), nullable=False)
    # The answer: 0 when everything went out, else the credited units.
    units_not_sent = Column(Numeric(18, 4), nullable=False)
    answered_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
