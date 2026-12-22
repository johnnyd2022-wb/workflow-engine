"""Database models"""

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.entity_event_summary import EntityEventSummary
from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.execution_evidence import ExecutionEvidence
from app.core.db.models.execution_step import ExecutionStep, ExecutionStepStatus
from app.core.db.models.feature_subscription import FeatureSubscription
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.org_role import OrgRole
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import Process, ProcessCategory
from app.core.db.models.process_step_document import ProcessStepDocument
from app.core.db.models.process_version import ProcessVersion
from app.core.db.models.product_image import ProductImage
from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.db.models.step import Step
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from app.core.db.models.system_findings_cache import SystemFindingsCache
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.two_factor_backup_code import TwoFactorBackupCode
from app.core.db.models.user import User
from app.core.db.models.user_identity import UserIdentity

# inventory_items carries a composite FK to contract_material_receipts (plan 7.2b), so
# SQLAlchemy needs the contract models registered wherever the core models are loaded --
# scripts and tests that never build the Flask app included -- or mapper configuration
# raises NoReferencedTableError.
from app.features.contract_manufacturing import models as _contract_models  # noqa: E402, F401

__all__ = [
    "LotHold",
    "Site",
    "SiteStockReceipt",
    "SiteStockTransfer",
    "OrgRole",
    "OrgRoleSite",
    "StockLocation",
    "StockTransfer",
    "Stocktake",
    "StocktakeLine",
    "StocktakeResolution",
    "ExecutionEvidence",
    "ProcessStepDocument",
    "Organisation",
    "User",
    "UserIdentity",
    "AuditLog",
    "EntityEvent",
    "EntityEventSummary",
    "ProcessVersion",
    "ProductImage",
    "TrustedDevice",
    "TwoFactorBackupCode",
    "Process",
    "ProcessCategory",
    "Step",
    "Execution",
    "ExecutionStatus",
    "ExecutionStep",
    "ExecutionStepStatus",
    "InventoryItem",
    "InventoryType",
    "FeatureSubscription",
    "SystemFindingsCache",
]

# Register the module, not its class: CRMTask may itself be the first model imported.
from app.features.account_closure import models as _account_closure_models  # noqa: F401,E402
from app.features.billing import models as _billing_models  # noqa: F401,E402
from app.features.crm.models import crm_task as _crm_task_models  # noqa: F401,E402
from app.features.hub import models as _hub_models  # noqa: F401,E402
from app.features.mcp_oauth import models as _mcp_oauth_models  # noqa: F401,E402
from app.features.tastings import models as _tasting_models  # noqa: F401,E402
from app.features.xero_sync import models as _xero_sync_models  # noqa: F401,E402
