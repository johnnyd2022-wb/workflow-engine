"""Request schemas for organisation settings, people and custom roles."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints

from app.core.db.models.organisation import OrganisationStatus
from app.core.db.models.user import UserRole
from app.core.security.access_policy import PERMISSIONS
from app.utils.request_validation import CleanName, CleanText, JsonInput

OrgName = Annotated[CleanName, StringConstraints(max_length=255)]
PersonName = Annotated[CleanText, StringConstraints(max_length=255)]
RoleChoice = Annotated[CleanName, StringConstraints(max_length=64)]
EndDateText = Annotated[CleanText, StringConstraints(max_length=40)]
RoleName = Annotated[CleanName, StringConstraints(max_length=100)]
Permission = Annotated[CleanName, StringConstraints(max_length=max(map(len, PERMISSIONS)))]
SiteId = Annotated[str, StringConstraints(min_length=1, max_length=36)]


class UpdateOrganisationInput(JsonInput):
    name: OrgName | None = None
    status: OrganisationStatus | None = None


class CreateUserInput(JsonInput):
    email: OrgName
    first_name: PersonName | None = None
    last_name: PersonName | None = None
    password: str | None = None
    role: RoleChoice = UserRole.MEMBER.value
    role_mark: Annotated[str, StringConstraints(max_length=64)] | None = None
    access_expires_at: EndDateText | None = None


class SeenPersonInput(JsonInput):
    role: Annotated[str, StringConstraints(max_length=64)]
    access_expires_at: AwareDatetime | None = None


class UpdateUserInput(JsonInput):
    role: RoleChoice = UserRole.MEMBER.value
    role_mark: Annotated[str, StringConstraints(max_length=64)] | None = None
    is_active: bool | None = None
    access_expires_at: EndDateText | None = None
    seen: SeenPersonInput | None = None


class SeenRoleInput(JsonInput):
    """What the role form showed when it opened (``app/core/security/role_edits.py``)."""

    name: Annotated[str, StringConstraints(max_length=100)] | None = None
    description: Annotated[str, StringConstraints(max_length=500)] | None = None
    permissions: Annotated[list[Annotated[str, StringConstraints(max_length=100)]], Field(max_length=250)] | None = None
    site_access_mode: Literal["all", "selected"] | None = None
    site_ids: Annotated[list[SiteId], Field(max_length=250)] | None = None


class RoleInput(JsonInput):
    name: RoleName | None = None
    description: Annotated[CleanText, StringConstraints(max_length=500)] | None = None
    permissions: Annotated[list[Permission], Field(max_length=len(PERMISSIONS))] | None = None
    site_access_mode: Literal["all", "selected"] = "all"
    site_ids: Annotated[list[SiteId], Field(max_length=250)] = Field(default_factory=list)


class UpdateRoleInput(RoleInput):
    seen: SeenRoleInput | None = None


class CreateRoleInput(RoleInput):
    name: RoleName
    base_role: UserRole
