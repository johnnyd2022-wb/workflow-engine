"""Invoices issued in Biz-E: the org's invoice settings (who invoices are from, and their numbering).

Spec .agents/specs/sales_without_xero.md. The invoices themselves are ``xero_invoices`` rows with
``source = 'bize'``, so every Sales report reads them as it reads Xero's.
"""

import uuid

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Column,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID

import app.features.crm.models.xero_invoice  # noqa: F401 -- registers the "xero_invoices" table
from app.core.db.models.models import Base
from app.core.db.models.tenant_mixin import TenantScoped
from app.core.utils.time import utc_now

# Numbering (founder question F2, assumption until answered): kept here so a change is one edit.
DEFAULT_NUMBER_PREFIX = "BZ-"
NUMBER_PADDING = 4
FIRST_NUMBER = 1
DEFAULT_CREDIT_NOTE_PREFIX = "CN-"  # F2: credit notes have their own sequence


def format_invoice_number(prefix: str, number: int) -> str:
    return f"{prefix}{number:0{NUMBER_PADDING}d}"


class SalesInvoiceSettings(TenantScoped, Base):
    """One row per org: who the invoices are from, and the next number to give."""

    __tablename__ = "sales_invoice_settings"
    __table_args__ = (
        UniqueConstraint("org_id", name="uq_sales_invoice_settings_org"),
        CheckConstraint("next_number >= 1", name="ck_sales_invoice_settings_next_number"),
        CheckConstraint("next_credit_note_number >= 1", name="ck_sales_invoice_settings_next_credit_note_number"),
        CheckConstraint(
            "default_due_days IS NULL OR default_due_days BETWEEN 0 AND 365",
            name="ck_sales_invoice_settings_due_days",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    legal_name = Column(String(255), nullable=True)
    trading_name = Column(String(255), nullable=True)
    # No default on purpose: the settings form makes the user choose (spec G2).
    gst_registered = Column(Boolean, nullable=True)
    gst_number = Column(String(20), nullable=True)
    address = Column(Text, nullable=True)
    email = Column(String(255), nullable=True)
    phone = Column(String(50), nullable=True)
    payment_instructions = Column(Text, nullable=True)
    footer_note = Column(Text, nullable=True)
    number_prefix = Column(
        String(10), nullable=False, default=DEFAULT_NUMBER_PREFIX, server_default=DEFAULT_NUMBER_PREFIX
    )
    next_number = Column(Integer, nullable=False, default=FIRST_NUMBER, server_default=str(FIRST_NUMBER))
    credit_note_prefix = Column(
        String(10), nullable=False, default=DEFAULT_CREDIT_NOTE_PREFIX, server_default=DEFAULT_CREDIT_NOTE_PREFIX
    )
    next_credit_note_number = Column(Integer, nullable=False, default=FIRST_NUMBER, server_default=str(FIRST_NUMBER))
    default_due_days = Column(Integer, nullable=True)
    logo = Column(LargeBinary, nullable=True)
    logo_mime = Column(String(20), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
