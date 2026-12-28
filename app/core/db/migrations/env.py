"""Alembic environment configuration"""

from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool, text
from alembic import context

# Import Base and models
from app.core.db.models.models import Base
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.process import Process
from app.core.db.models.step import Step
from app.core.db.models.execution import Execution
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.feature_subscription import FeatureSubscription
from app.core.db.models.core_task import CoreTask
from app.core.db.models.core_task_config import CoreTaskConfig
from app.core.db.models.task_board_lane import TaskBoardLane
from app.core.db.models.supplier import Supplier
from app.core.db.models.entity_event_summary import EntityEventSummary
from app.core.db.models.process_version import ProcessVersion
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.models.xero_oauth_token import XeroOAuthToken
from app.features.crm.models.xero_pending_connection import XeroPendingConnection  # noqa: F401
from app.features.crm.models.xero_contact import XeroContact
from app.features.contract_manufacturing.models.portal import (
    PortalApproval,
    PortalDocument,
    PortalInvite,
    PortalMessage,
    PortalPrincipal,
    PortalPublication,
    PortalSession,
)  # noqa: F401
from app.features.contract_manufacturing.models import (
    ContractCustomer,
    ContractOrder,
    ContractOrderLine,
    ContractOrderExecution,
)
from app.features.contract_manufacturing.models.material_receipt import ContractMaterialReceipt  # noqa: F401
from app.features.crm.models.sale_overlap import SaleOverlap  # noqa: F401
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.credited_sale_answer import CreditedSaleAnswer  # noqa: F401
from app.features.crm.models.sales_channel_site import SalesChannelSite  # noqa: F401
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.sales_invoice import SalesInvoiceSettings  # noqa: F401
from app.features.crm.models.sales_invoice_routing import SalesInvoiceRouting  # noqa: F401
from app.features.crm.models.sale_overlap import SaleOverlap  # noqa: F401
from app.features.crm.models.customer_link import CustomerLink  # noqa: F401
from app.features.crm.models.sales_invoice_item import SalesInvoiceItem  # noqa: F401
from app.features.recalls.models import Recall, RecallContact
from app.features.crm.models.xero_sync_job import XeroSyncJob
from app.features.xero_sync.models import XeroSyncHeartbeat, XeroSyncRequest  # noqa: F401
from app.features.passkeys.models import UserPasskey, WebAuthnChallenge, WebAuthnLoginChallenge  # noqa: F401
from app.features.passkeys.models.pending_login import PendingTwoFactorLogin  # noqa: F401
from app.admin_site.models import AdminAccessEvent  # noqa: F401
from app.features.session_revocation.models import RevokedAdminSession, RevokedSession  # noqa: F401
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.crm_note import CRMNote
from app.features.crm.models.crm_task import CRMTask
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.compliant.models.compliance_record import ComplianceRecord
from app.features.compliant.models.compliance_report import ComplianceReport
from app.features.compliant.models.customs_date_change import CustomsDateChange  # noqa: F401
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.food_registration import FoodRegistration, FoodRegistrationSite
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.not_alcohol_product import NotAlcoholProduct  # noqa: F401
from app.features.operational_cases.models.operational_case import OperationalCase
from app.features.operational_cases.models.operational_case_event import OperationalCaseEvent
from app.features.operational_cases.models.operational_case_link import OperationalCaseLink
from app.features.tastings import models as _tasting_models  # noqa: F401
from app.utils.backend_transport import postgres_options, postgres_url
from app.utils.config_loader import config
from app.features.planning.models import PlanningDemand
from app.features.planning.batch_models import PlanningBatch, PlanningWorkflowSetting
from app.features.planning.capacity_models import PlanningCapacitySetting
from app.features.planning.forecast_models import PlanningMaterialAssessment, PlanningMaterialBatchAssessment
from app.features.costing.models import (
    CostFlow,
    CostingSettings,
    LotCostEntry,
    OverheadRate,
    PaidForChoice,
    PurchaseAllocation,
    PurchaseDocument,
    PurchaseLine,
    PurchaseRule,
    StockValueLine,
    StockValueMovement,
    StockValueSnapshot,
    StockReceiptPayer,
)  # noqa: F401
from app.features.audit_pack.models.evidence_pack_link import EvidencePackLink  # noqa: F401
from app.features.crm.models.xero_account import XeroAccount  # noqa: F401
from app.features.mcp_oauth import models as _mcp_oauth_models  # noqa: F401
from app.features.hub import models as _hub_models  # noqa: F401

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config_obj = context.config

config_obj.attributes["sqlalchemy.url"] = postgres_url(config)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config_obj.config_file_name is not None:
    fileConfig(config_obj.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    # Get URL from attributes (bypasses ConfigParser interpolation)
    url = config_obj.attributes.get("sqlalchemy.url") or config_obj.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    # Create engine directly from URL to avoid ConfigParser issues
    from sqlalchemy import create_engine

    url = config_obj.attributes.get("sqlalchemy.url") or config_obj.get_main_option("sqlalchemy.url")
    connectable = create_engine(url, poolclass=pool.NullPool, connect_args=postgres_options(config))

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT set_config('app.migration_mode', '1', true)"))
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
