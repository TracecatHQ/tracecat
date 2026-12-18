"""API schemas for SCIM connection credentials and the SCIM 2.0 protocol (EE)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tracecat.authz.enums import ScimConnectionStatus
from tracecat.core.schemas import Schema

# =============================================================================
# Connection credentials
# =============================================================================


class ScimConnectionRead(Schema):
    """Status of an organization's SCIM connection. Never carries the token."""

    id: UUID
    organization_id: UUID
    preview: str
    status: ScimConnectionStatus
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ScimConnectionTokenRead(BaseModel):
    """A freshly issued token. The raw value is returned exactly once."""

    connection: ScimConnectionRead
    token: str


# =============================================================================
# Group mapping administration
# =============================================================================


class ExternalGroupRead(Schema):
    """A synced IdP group offered to an admin as a mapping source."""

    id: UUID
    external_id: str
    display_name: str
    member_count: int


class ScimDirectoryUserCounts(Schema):
    """Pushed users, split by the provider's active flag."""

    total: int
    active: int
    inactive: int


class ScimDirectoryGroupCounts(Schema):
    """Synced groups, and how many no mapping reads."""

    total: int
    unmapped: int


class ScimDirectorySummaryRead(Schema):
    """What the provider has pushed into this organization."""

    users: ScimDirectoryUserCounts
    groups: ScimDirectoryGroupCounts


class ExternalGroupMappingRead(Schema):
    """A mapping joined with both sides, so a list renders without refetching."""

    id: UUID
    external_group_id: UUID
    external_group_external_id: str
    external_group_display_name: str
    group_id: UUID
    group_name: str


class ExternalGroupMappingCreate(BaseModel):
    """Request to project an external group into a Tracecat group."""

    external_group_id: UUID
    group_id: UUID


class ScimReviewPerson(Schema):
    """One person a review lists, with the Tracecat groups the change touches."""

    user_id: UUID
    email: str
    groups: list[str] = Field(default_factory=list)


class ScimReviewPeople(Schema):
    """A counted list of people; ``items`` is a preview unless ``full`` was asked."""

    count: int
    items: list[ScimReviewPerson]


class ScimGroupTransitionRead(Schema):
    """The combined effect of every proposed change on one Tracecat group."""

    group_id: UUID
    group_name: str
    added_sources: list[str]
    removed_sources: list[str]
    gained: int
    lost: int
    # The IdP replaces the group's manual membership.
    takes_over: bool = False


class ScimActivationReviewRead(Schema):
    """Who a proposed activation or mapping change affects, by outcome."""

    # Active pushed users activation admits.
    joining: ScimReviewPeople
    # Inactive pushed users activation removes from the organization.
    leaving: ScimReviewPeople
    losing: ScimReviewPeople
    to_idp: ScimReviewPeople
    to_manual: ScimReviewPeople
    groups: list[ScimGroupTransitionRead]


class ScimMappingChangesRequest(BaseModel):
    """Mapping removals and additions to apply in one transaction."""

    create: list[ExternalGroupMappingCreate] = Field(
        default_factory=list, max_length=100
    )
    delete: list[UUID] = Field(default_factory=list, max_length=100)


class ScimReviewRequest(BaseModel):
    """Mapping additions and removals to preview without applying them."""

    mappings: list[ExternalGroupMappingCreate] = Field(
        default_factory=list, max_length=100
    )
    delete: list[UUID] = Field(default_factory=list, max_length=100)
    # Every person instead of a preview per list.
    full: bool = False


class ScimActivationRequest(BaseModel):
    """Mappings to install as the connection is activated."""

    # Matches the review cap: activation applies exactly what was reviewed.
    mappings: list[ExternalGroupMappingCreate] = Field(
        default_factory=list, max_length=100
    )


# =============================================================================
# SCIM 2.0 protocol
# =============================================================================


class ScimSchema(StrEnum):
    USER = "urn:ietf:params:scim:schemas:core:2.0:User"
    GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
    LIST_RESPONSE = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
    PATCH_OP = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
    ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
    SERVICE_PROVIDER_CONFIG = (
        "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
    )
    RESOURCE_TYPE = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"


SCIM_CONTENT_TYPE = "application/scim+json"

# Mirror the stored columns: external_user.external_id, external_group.external_id,
# external_group.display_name, user.first_name, and user.last_name are all String(255).
EXTERNAL_ID_MAX_LENGTH = 255
DISPLAY_NAME_MAX_LENGTH = 255
USER_NAME_PART_MAX_LENGTH = 255
# userName is stored as the account email, whose column is RFC 5321 sized.
USER_NAME_MAX_LENGTH = 320

# Providers send unknown attributes freely; rejecting them would fail otherwise
# valid provisioning requests, so every inbound resource ignores extras.
_ScimModelConfig = ConfigDict(populate_by_name=True, extra="ignore")


class ScimModel(BaseModel):
    """Base for SCIM wire models, which are camelCase by specification."""

    model_config = _ScimModelConfig


class ScimName(ScimModel):
    """A user's name components as pushed by the provider."""

    given_name: str | None = Field(
        default=None,
        alias="givenName",
        serialization_alias="givenName",
    )
    family_name: str | None = Field(
        default=None,
        alias="familyName",
        serialization_alias="familyName",
    )
    formatted: str | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def normalize_case_insensitive_keys(cls, data: object) -> object:
        """Accept RFC 7643 case-insensitive sub-attribute names on inbound payloads."""
        if not isinstance(data, dict):
            return data
        key_map = {
            "givenname": "givenName",
            "given_name": "given_name",
            "familyname": "familyName",
            "family_name": "family_name",
            "formatted": "formatted",
        }
        return {
            (key_map.get(k.lower(), k) if isinstance(k, str) else k): v
            for k, v in data.items()
        }


class ScimEmail(ScimModel):
    """One entry of a user's multi-valued email attribute."""

    value: str | None = Field(default=None)
    primary: bool | None = Field(default=None)
    type: str | None = Field(default=None)


class ScimMeta(ScimModel):
    """Resource metadata. Only the fields Okta reads are emitted."""

    resource_type: str = Field(alias="resourceType")
    created: datetime | None = Field(default=None)
    last_modified: datetime | None = Field(default=None, alias="lastModified")
    location: str | None = Field(default=None)


class ScimUserRequest(ScimModel):
    """An inbound User resource on POST or PUT.

    ``userName`` maps to ``User.email``. ``name.givenName`` and
    ``name.familyName`` (falling back to ``name.formatted`` or ``displayName``)
    map to ``User.first_name`` and ``User.last_name``.
    """

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.USER])  # ty: ignore[invalid-assignment]
    user_name: str = Field(alias="userName", max_length=USER_NAME_MAX_LENGTH)
    # Bounded by the stored column, so an oversized id is 400 invalidValue
    # rather than a database error the provider reads as 500.
    external_id: str | None = Field(
        default=None, alias="externalId", max_length=EXTERNAL_ID_MAX_LENGTH
    )
    active: bool = Field(default=True)
    name: ScimName | None = Field(default=None)
    display_name: str | None = Field(default=None, alias="displayName")
    emails: list[ScimEmail] = Field(default_factory=list)

    @field_validator("external_id", mode="before")
    @classmethod
    def blank_external_id_is_absent(cls, value: object) -> object:
        """Providers send ``""`` for an unset identifier; treat it as absent."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def check_fallback_identifier(self) -> Self:
        """Reject a userName too long to stand in for a missing externalId.

        ``create_user`` falls back to ``userName`` as the provider identifier,
        which is stored in a narrower column than the address itself.
        """
        if self.external_id is None and len(self.user_name) > EXTERNAL_ID_MAX_LENGTH:
            raise ValueError(
                "userName exceeds "
                f"{EXTERNAL_ID_MAX_LENGTH} characters and no externalId was supplied"
            )
        return self


class ScimUserResource(ScimModel):
    """A User resource as returned to the provider."""

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.USER])  # ty: ignore[invalid-assignment]
    id: str
    user_name: str = Field(alias="userName", serialization_alias="userName")
    external_id: str | None = Field(
        default=None, alias="externalId", serialization_alias="externalId"
    )
    active: bool = Field(default=True)
    name: ScimName | None = Field(default=None)
    display_name: str | None = Field(
        default=None, alias="displayName", serialization_alias="displayName"
    )
    emails: list[ScimEmail] = Field(default_factory=list)
    meta: ScimMeta | None = Field(default=None)


class ScimGroupMemberRef(ScimModel):
    """A member reference inside a Group resource."""

    value: str
    display: str | None = Field(default=None)


class ScimGroupRequest(ScimModel):
    """An inbound Group resource on POST or PUT."""

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.GROUP])  # ty: ignore[invalid-assignment]
    display_name: str = Field(alias="displayName", max_length=DISPLAY_NAME_MAX_LENGTH)
    external_id: str | None = Field(
        default=None, alias="externalId", max_length=EXTERNAL_ID_MAX_LENGTH
    )
    members: list[ScimGroupMemberRef] | None = Field(default=None)

    @field_validator("external_id", mode="before")
    @classmethod
    def blank_external_id_is_absent(cls, value: object) -> object:
        """Providers send ``""`` for an unset identifier; treat it as absent."""
        if isinstance(value, str) and not value.strip():
            return None
        return value


class ScimGroupResource(ScimModel):
    """A Group resource as returned to the provider."""

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.GROUP])  # ty: ignore[invalid-assignment]
    id: str
    display_name: str = Field(alias="displayName", serialization_alias="displayName")
    external_id: str | None = Field(
        default=None, alias="externalId", serialization_alias="externalId"
    )
    members: list[ScimGroupMemberRef] = Field(default_factory=list)
    meta: ScimMeta | None = Field(default=None)


class ScimListResponse(ScimModel):
    """The envelope every SCIM query returns, paginated 1-based."""

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.LIST_RESPONSE])  # ty: ignore[invalid-assignment]
    total_results: int = Field(alias="totalResults", serialization_alias="totalResults")
    start_index: int = Field(alias="startIndex", serialization_alias="startIndex")
    items_per_page: int = Field(
        alias="itemsPerPage", serialization_alias="itemsPerPage"
    )
    resources: list[dict[str, Any]] = Field(
        default_factory=list, alias="Resources", serialization_alias="Resources"
    )


class ScimPatchOperation(ScimModel):
    """One entry of a PatchOp ``Operations`` array.

    ``op`` is case-insensitive per RFC 7644; Azure sends ``Add`` where Okta
    sends ``add``.
    """

    op: Literal["add", "remove", "replace"]
    path: str | None = Field(default=None)
    value: Any = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _lowercase_op(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(op := data.get("op"), str):
            return {**data, "op": op.lower()}
        return data


class ScimPatchOp(ScimModel):
    """A PATCH request body."""

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.PATCH_OP])  # ty: ignore[invalid-assignment]
    operations: list[ScimPatchOperation] = Field(
        alias="Operations", serialization_alias="Operations", min_length=1
    )


class ScimError(ScimModel):
    """The error envelope. ``status`` is a string by specification."""

    schemas: list[str] = Field(default_factory=lambda: [ScimSchema.ERROR])  # ty: ignore[invalid-assignment]
    detail: str
    status: str
    scim_type: str | None = Field(
        default=None, alias="scimType", serialization_alias="scimType"
    )

    @classmethod
    def build(
        cls, *, status_code: int, detail: str, scim_type: str | None = None
    ) -> Self:
        return cls(detail=detail, status=str(status_code), scimType=scim_type)


ScimStartIndex = Annotated[int, Field(ge=1)]
ScimCount = Annotated[int, Field(ge=0, le=200)]
