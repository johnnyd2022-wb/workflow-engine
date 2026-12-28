"""Database models owned by the Compliant product area."""

# Every change to a product's Customs setup is recorded from here on, whichever path makes it.
import app.features.compliant.product_setup_history  # noqa: E402, F401, I001 -- needs the models above
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.cca_transfers import CcaDeparture, CcaDestination
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.compliant.models.compliance_record import ComplianceRecord
from app.features.compliant.models.compliance_record_file import ComplianceRecordFile
from app.features.compliant.models.compliance_report import ComplianceReport
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.models.excise_credit_answer import ExciseCreditAnswer
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.models.food_registration import FoodRegistration, FoodRegistrationSite
from app.features.compliant.models.licensing import LicensingLogEntry, LiquorLicence, ManagerCertificate
from app.features.compliant.models.not_alcohol_product import NotAlcoholProduct
from app.features.compliant.models.verification import ComplianceVerification, ComplianceVerificationAction

__all__ = [
    "FoodRegistration",
    "FoodRegistrationSite",
    "CcaDeparture",
    "CcaDestination",
    "CustomsCoverage",
    "CustomsLicence",
    "AlcoholProductProfile",
    "ComplianceProfile",
    "ComplianceRecord",
    "ComplianceRecordFile",
    "ComplianceReport",
    "ComplianceVerification",
    "ComplianceVerificationAction",
    "ExciseCreditAnswer",
    "ExciseLeftOutRemoval",
    "ExciseLodgement",
    "ExciseRate",
    "LicensingLogEntry",
    "LiquorLicence",
    "ManagerCertificate",
    "NotAlcoholProduct",
]
