"""Database models for Tracecat."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from fastapi_users.db import (
    SQLAlchemyBaseOAuthAccountTableUUID,
    SQLAlchemyBaseUserTableUUID,
)
from fastapi_users_db_sqlalchemy.access_token import SQLAlchemyBaseAccessTokenTableUUID
from numpy.typing import NDArray
from pgvector.sqlalchemy import Vector
from pydantic import GetCoreSchemaHandler, JsonValue
from pydantic_core import CoreSchema, core_schema, to_json
from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    Enum,
    FetchedValue,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Interval,
    LargeBinary,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Select,
    String,
    Text,
    UniqueConstraint,
    and_,
    cast,
    desc,
    exists,
    func,
    literal,
    null,
    select,
    text,
    type_coerce,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    QueryableAttribute,
    mapped_column,
    relationship,
)

from tracecat import config
from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.approvals.types import PersistedApprovalDecision
from tracecat.agent.catalog.enums import CatalogMatchSource, ReasoningLevel
from tracecat.agent.channels.enums import ChannelAccessPolicy
from tracecat.agent.control.enums import CommandState, CommandType
from tracecat.agent.provider_key.enums import ProviderKeyAuthMethod
from tracecat.agent.resources.enums import ResourceAccess
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.skill.types import StoredSkillResources
from tracecat.auth.schemas import UserRole
from tracecat.auth.secrets import get_signing_secret
from tracecat.authz.enums import ScimConnectionStatus, ScopeSource
from tracecat.cases.agent_invocations.types import CaseCommentAgentInvocationError
from tracecat.cases.durations.schemas import CaseDurationAnchorSelection
from tracecat.cases.enums import (
    CaseAgentSessionInteractionOperation,
    CaseCommentAgentInvocationStatus,
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseTaskStatus,
    CaseVerdict,
    CaseVersionField,
    CaseViewVisibility,
)
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.forms.enums import FormStatus
from tracecat.identifiers import (
    OrganizationID,
    OwnerID,
    WorkspaceID,
    action,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.integrations.enums import IntegrationStatus, MCPAuthType, OAuthGrantType
from tracecat.invitations.enums import InvitationStatus
from tracecat.managed_resources.enums import (
    ManagedReferenceKind,
    ManagedRolloutKind,
    ManagedRolloutStatus,
    ManagedTargetStatus,
)
from tracecat.notifications.enums import (
    NotificationResourceType,
    SubscriptionReason,
    SubscriptionState,
)
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.tables.enums import RowChangeOperation, TableSchemaEventType
from tracecat.tiers.types import EntitlementsDict
from tracecat.triggers.enums import (
    ProvisioningStatus,
    SubscriptionStatus,
    TriggerStatus,
)
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workspaces.schemas import WorkspaceSettings

_UNSET = object()

CASE_PRIORITY_ENUM = Enum(CasePriority, name="casepriority")
CASE_SEVERITY_ENUM = Enum(CaseSeverity, name="caseseverity")
CASE_STATUS_ENUM = Enum(CaseStatus, name="casestatus")
CASE_VERDICT_ENUM = Enum(CaseVerdict, name="caseverdict")
CASE_TASK_STATUS_ENUM = Enum(CaseTaskStatus, name="casetaskstatus")
CASE_VERSION_FIELD_ENUM = Enum(CaseVersionField, name="caseversionfield")


class InteractionStatus(StrEnum):
    """Status of a legacy workflow interaction row."""

    IDLE = "idle"
    PENDING = "pending"
    ERROR = "error"
    TIMED_OUT = "timed_out"
    COMPLETED = "completed"


class InteractionType(StrEnum):
    """Type of a legacy workflow interaction row."""

    APPROVAL = "approval"
    RESPONSE = "response"


INTERACTION_STATUS_ENUM = Enum(InteractionStatus, name="interactionstatus")
APPROVAL_STATUS_ENUM = Enum(ApprovalStatus, name="approvalstatus")
INVITATION_STATUS_ENUM = Enum(InvitationStatus, name="invitationstatus")
# Keep the existing lowercase VARCHAR storage compatible with deployed writers.
SCIM_CONNECTION_STATUS_ENUM = Enum(
    ScimConnectionStatus,
    name="scimconnectionstatus",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [status.value for status in enum],
    validate_strings=True,
)
# Managed resource enums store lowercase VARCHAR values, so new members need no
# migration.
MANAGED_TARGET_STATUS_ENUM = Enum(
    ManagedTargetStatus,
    name="managedtargetstatus",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
MANAGED_ROLLOUT_KIND_ENUM = Enum(
    ManagedRolloutKind,
    name="managedrolloutkind",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
MANAGED_ROLLOUT_STATUS_ENUM = Enum(
    ManagedRolloutStatus,
    name="managedrolloutstatus",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
MANAGED_REFERENCE_KIND_ENUM = Enum(
    ManagedReferenceKind,
    name="managedreferencekind",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
CASE_VIEW_VISIBILITY_ENUM = Enum(
    CaseViewVisibility,
    name="caseviewvisibility",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
NOTIFICATION_RESOURCE_TYPE_ENUM = Enum(
    NotificationResourceType,
    name="notificationresourcetype",
    native_enum=False,
    length=32,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
SUBSCRIPTION_STATE_ENUM = Enum(
    SubscriptionState,
    name="subscriptionstate",
    native_enum=False,
    length=16,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
SUBSCRIPTION_REASON_ENUM = Enum(
    SubscriptionReason,
    name="subscriptionreason",
    native_enum=False,
    length=16,
    values_callable=lambda enum: [member.value for member in enum],
    validate_strings=True,
)
# Naming convention for constraints so Alembic can generate deterministic names
# See: https://alembic.sqlalchemy.org/en/latest/naming.html
NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base for all SQLAlchemy models."""

    __abstract__ = True
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    """Mixin for timestamp columns using SQLAlchemy mapped_column."""

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SoftDeleteMixin:
    """Columns-only soft-delete contract.

    NULL means the row is live; set means the row is a soft-deleted tombstone.
    UUID lookups of tombstoned rows remain valid. Global ORM SELECT filtering
    lives in ``tracecat.db.soft_delete``.
    """

    deleted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        default=None,
        doc=(
            "Soft-delete timestamp; NULL means live, set means a tombstone "
            "that remains addressable by UUID."
        ),
    )


class InvitationMixin:
    """Mixin for invitation columns shared between workspace and organization invitations."""

    email: Mapped[str] = mapped_column(String(255), doc="Email address of the invitee")
    status: Mapped[InvitationStatus] = mapped_column(
        INVITATION_STATUS_ENUM, default=InvitationStatus.PENDING, index=True
    )
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        doc="User who created the invitation",
    )
    token: Mapped[str] = mapped_column(
        String(64), unique=True, doc="Unique token for magic link acceptance"
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), doc="When the invitation expires"
    )
    accepted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), doc="When the invitation was accepted"
    )


class RecordModel(TimestampMixin, Base):
    """Base class for all record models - provides surrogate key and timestamps."""

    __abstract__ = True
    __serialization_exclude__ = {"surrogate_id"}

    surrogate_id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)

    def __repr__(self) -> str:
        """Return a string representation showing all mapped attributes."""
        attrs = {
            column.key: value
            for column in self.__mapper__.columns
            if (value := getattr(self, column.key, _UNSET)) is not _UNSET
        }
        return f"{self.__class__.__name__}({to_json(attrs, indent=2).decode()})"

    def __eq__(self, __value: object) -> bool:
        return (
            isinstance(__value, self.__class__)
            and self.surrogate_id == __value.surrogate_id
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert the model instance to a dictionary.

        This serializes the model's column attributes only. Subclasses can override
        this method to include related objects in the output if needed.
        """
        return _to_dict(self)

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        _handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        """Make this SQLAlchemy model usable as a Pydantic field."""

        def validate(value: Any) -> RecordModel:
            if not isinstance(value, cls):
                raise TypeError(
                    f"Expected {cls.__name__} instance, got {type(value)!r}"
                )
            return value

        return core_schema.no_info_plain_validator_function(
            validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                _to_dict,
                when_used="always",  # use "always" if you also want model_dump(mode="python") to convert
            ),
        )


class Organization(Base, TimestampMixin):
    """An organization in the platform."""

    __tablename__ = "organization"
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String, index=True)
    slug: Mapped[str] = mapped_column(String, unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Relationships
    members: Mapped[list[User]] = relationship(
        "User",
        secondary="organization_membership",
        back_populates="organizations",
        viewonly=True,
        lazy="select",
    )
    organization_tier: Mapped[OrganizationTier | None] = relationship(
        "OrganizationTier",
        back_populates="organization",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    domains: Mapped[list[OrganizationDomain]] = relationship(
        "OrganizationDomain",
        back_populates="organization",
        cascade="all, delete-orphan",
        lazy="select",
    )


class OrganizationDomain(Base, TimestampMixin):
    """A verified or assigned domain owned by an organization."""

    __tablename__ = "organization_domain"
    __table_args__ = (
        # Active domains must be globally unique across all organizations.
        Index(
            "ix_org_domain_normalized_domain_active_unique",
            "normalized_domain",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
        ),
        # At most one active primary domain per organization.
        Index(
            "ix_org_domain_org_primary_active_unique",
            "organization_id",
            unique=True,
            postgresql_where=text("is_active IS TRUE AND is_primary IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        index=True,
    )
    domain: Mapped[str] = mapped_column(String(255))
    normalized_domain: Mapped[str] = mapped_column(String(255), index=True)
    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
    )
    verified_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    verification_method: Mapped[str] = mapped_column(
        String(64),
        default="platform_admin",
        server_default=text("'platform_admin'"),
    )
    verification_token: Mapped[str | None] = mapped_column(String(255))
    verification_record_name: Mapped[str | None] = mapped_column(String(255))

    organization: Mapped[Organization] = relationship(
        "Organization",
        back_populates="domains",
    )


class OrganizationModel(RecordModel):
    """Base class for organization-scoped resources.

    Used for resources that belong to an organization (e.g., Workspace, OrganizationSecret).
    The organization_id is a foreign key to the organization table.

    Default ondelete is RESTRICT to prevent accidental data loss when deleting
    organizations. Override in subclasses to use CASCADE where appropriate.
    """

    __abstract__ = True

    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="RESTRICT"),
        nullable=False,
    )


class PlatformModel(RecordModel):
    """Base class for platform-owned resources (not scoped to any org)."""

    __abstract__ = True


class WorkspaceModel(RecordModel):
    """Base class for workspace-owned resources.

    Used for resources that belong to a specific workspace (e.g., Workflow, Case, Secret).
    """

    __abstract__ = True

    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )


def _to_dict(instance: RecordModel) -> dict[str, Any]:
    return {
        column.key: value
        for column in instance.__mapper__.columns
        if column.key not in instance.__class__.__serialization_exclude__
        and (value := getattr(instance, column.key, _UNSET)) is not _UNSET
    }


class OAuthAccount(SQLAlchemyBaseOAuthAccountTableUUID, Base):
    __tablename__ = "oauth_account"
    __table_args__ = (Index("ix_oauth_account_user_id", "user_id"),)

    if TYPE_CHECKING:
        id: Mapped[uuid.UUID]
        user_id: Mapped[uuid.UUID]
        oauth_name: Mapped[str]
        access_token: Mapped[str]
        expires_at: Mapped[int | None]
        refresh_token: Mapped[str | None]
        account_id: Mapped[str]
        account_email: Mapped[str]

    user: Mapped[User] = relationship(back_populates="oauth_accounts")


class Ownership(Base):
    """Table to map resources to owners.

    - Organization owns all workspaces
    - One specific user owns the organization
    - Workspaces own all resources (e.g. workflows, secrets) except itself

    Three types of owners:
    - User
    - Workspace
    - Organization (given by a  uuid.uuid4 sentinel value created on database creation)
    """

    __tablename__ = "ownership"

    resource_id: Mapped[str] = mapped_column(String, nullable=False, primary_key=True)
    resource_type: Mapped[str] = mapped_column(String, nullable=False)
    owner_id: Mapped[OwnerID] = mapped_column(UUID, nullable=False)
    owner_type: Mapped[str] = mapped_column(String, nullable=False)


class Workspace(OrganizationModel):
    """A workspace belonging to an organization."""

    __tablename__ = "workspace"
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="RESTRICT"),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
    )
    name: Mapped[str] = mapped_column(String, index=True, nullable=False)
    default_agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey(
            "agent_preset.id",
            name="fk_workspace_default_agent_preset_id_agent_preset",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
    )
    slack_udf_channel_bot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey(
            "agent_channel_bot.id",
            name="fk_workspace_slack_udf_channel_bot_id_agent_channel_bot",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
        doc="Slack channel bot providing SLACK_BOT_TOKEN for default-env Slack UDFs.",
    )
    last_case_number: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
        doc="Last allocated workspace-scoped case number.",
    )
    settings: Mapped[WorkspaceSettings] = mapped_column(
        JSONB,
        default=WorkspaceSettings(workflow_unlimited_timeout_enabled=True),
        nullable=True,
    )
    members: Mapped[list[User]] = relationship(
        "User",
        secondary=lambda: Membership.__table__,
        primaryjoin="Workspace.id == Membership.workspace_id",
        secondaryjoin="Membership.user_id == User.id",
        viewonly=True,
        back_populates="workspaces",
    )
    workflows: Mapped[list[Workflow]] = relationship(
        "Workflow",
        back_populates="workspace",
        cascade="all, delete",
    )
    cases: Mapped[list[Case]] = relationship(
        "Case",
        back_populates="workspace",
        cascade="all, delete",
    )
    secrets: Mapped[list[Secret]] = relationship(
        "Secret",
        back_populates="workspace",
        cascade="all, delete",
    )
    variables: Mapped[list[WorkspaceVariable]] = relationship(
        "WorkspaceVariable",
        back_populates="workspace",
        cascade="all, delete",
    )
    workflow_tags: Mapped[list[WorkflowTag]] = relationship(
        "WorkflowTag",
        back_populates="workspace",
        cascade="all, delete",
    )
    case_tags: Mapped[list[CaseTag]] = relationship(
        "CaseTag",
        back_populates="workspace",
        cascade="all, delete",
    )
    agent_presets: Mapped[list[AgentPreset]] = relationship(
        "AgentPreset",
        back_populates="workspace",
        foreign_keys="AgentPreset.workspace_id",
        cascade="all, delete",
    )
    agent_folders: Mapped[list[AgentFolder]] = relationship(
        "AgentFolder",
        back_populates="workspace",
        cascade="all, delete",
    )
    agent_tags: Mapped[list[AgentTag]] = relationship(
        "AgentTag",
        back_populates="workspace",
        cascade="all, delete",
    )
    skill_folders: Mapped[list[SkillFolder]] = relationship(
        "SkillFolder",
        back_populates="workspace",
        cascade="all, delete",
    )
    table_folders: Mapped[list[TableFolder]] = relationship(
        "TableFolder",
        back_populates="workspace",
        cascade="all, delete",
    )
    skill_tags: Mapped[list[SkillTag]] = relationship(
        "SkillTag",
        back_populates="workspace",
        cascade="all, delete",
    )
    skills: Mapped[list[Skill]] = relationship(
        "Skill",
        back_populates="workspace",
        cascade="all, delete",
    )
    skill_blobs: Mapped[list[SkillBlob]] = relationship(
        "SkillBlob",
        back_populates="workspace",
        cascade="all, delete",
    )
    case_dropdown_definitions: Mapped[list[CaseDropdownDefinition]] = relationship(
        "CaseDropdownDefinition",
        back_populates="workspace",
        cascade="all, delete-orphan",
    )
    case_duration_definitions: Mapped[list[CaseDurationDefinition]] = relationship(
        "CaseDurationDefinition",
        back_populates="workspace",
        cascade="all, delete-orphan",
    )
    folders: Mapped[list[WorkflowFolder]] = relationship(
        "WorkflowFolder",
        back_populates="workspace",
        cascade="all, delete",
    )
    integrations: Mapped[list[OAuthIntegration]] = relationship(
        "OAuthIntegration",
        back_populates="workspace",
        cascade="all, delete",
    )
    oauth_providers: Mapped[list[WorkspaceOAuthProvider]] = relationship(
        "WorkspaceOAuthProvider",
        back_populates="workspace",
        cascade="all, delete",
    )
    sync_resource_mappings: Mapped[list[WorkspaceSyncResourceMapping]] = relationship(
        "WorkspaceSyncResourceMapping",
        back_populates="workspace",
        cascade="all, delete",
    )


class WorkspaceSyncOperation(WorkspaceModel):
    """Durable Git sync state; large prepared artifacts live in object storage."""

    __tablename__ = "workspace_sync_operation"
    __table_args__ = (
        Index(
            "ix_workspace_sync_operation_workspace_created",
            "workspace_id",
            "actor_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, unique=True, index=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(UUID)
    direction: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(32))
    stage: Mapped[str] = mapped_column(String(32))
    # Pydantic contracts validate these JSON documents at every read/write boundary.
    inputs: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)
    actor: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)
    summary: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB)
    result: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB)
    artifact_key: Mapped[str | None] = mapped_column(Text)
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0)


class WorkspaceSyncResourceMapping(WorkspaceModel):
    """Maps portable sync source identities to workspace-local resource UUIDs."""

    __tablename__ = "workspace_sync_resource_mapping"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider",
            "resource_type",
            "source_id",
            name="uq_workspace_sync_mapping_source",
        ),
        UniqueConstraint(
            "workspace_id",
            "provider",
            "resource_type",
            "local_id",
            name="uq_workspace_sync_mapping_local",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    provider: Mapped[str] = mapped_column(
        String(32), default="github", server_default=text("'github'"), nullable=False
    )
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String, nullable=False)
    source_path: Mapped[str | None] = mapped_column(String, nullable=True)
    local_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)

    workspace: Mapped[Workspace] = relationship(back_populates="sync_resource_mappings")


class ManagedResource(WorkspaceModel):
    """A resource in a target workspace that a managed rollout owns.

    This does not reuse ``workspace_sync_resource_mapping``. That table is keyed
    per workspace and provider and is shared with the customer's own Git sync.
    Managed rollouts keep their own rows so neither flow adopts the other's.
    """

    __tablename__ = "managed_resource"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "resource_type",
            "local_id",
            name="uq_managed_resource_local",
        ),
        UniqueConstraint(
            "workspace_id",
            "resource_type",
            "source_id",
            name="uq_managed_resource_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    local_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    source_id: Mapped[str] = mapped_column(String, nullable=False)
    source_path: Mapped[str] = mapped_column(String, nullable=False)
    deployed_tag: Mapped[str] = mapped_column(String(255), nullable=False)
    deployed_commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    deployed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    rollout_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("managed_rollout.id", ondelete="SET NULL"),
        nullable=True,
        doc="The rollout that last wrote this resource.",
    )


class ManagedTarget(WorkspaceModel):
    """A customer workspace assigned to receive the managed resource package."""

    __tablename__ = "managed_target"
    __table_args__ = (
        UniqueConstraint("workspace_id", name="uq_managed_target_workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    pinned_tag: Mapped[str] = mapped_column(String(255), nullable=False)
    assigned_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    last_rollout_status: Mapped[ManagedTargetStatus] = mapped_column(
        MANAGED_TARGET_STATUS_ENUM,
        default=ManagedTargetStatus.PENDING,
        server_default=text("'pending'"),
        nullable=False,
    )
    last_applied_tag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_rollout_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class ManagedReferenceMatch(WorkspaceModel):
    """Maps a source-side reference to its resolution in a target workspace."""

    __tablename__ = "managed_reference_match"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "reference_kind",
            "source_key",
            name="uq_managed_reference_match_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    reference_kind: Mapped[ManagedReferenceKind] = mapped_column(
        MANAGED_REFERENCE_KIND_ENUM, nullable=False
    )
    # Source model catalog entry UUID or MCP integration UUID as text, or a
    # source secret store name.
    source_key: Mapped[str] = mapped_column(String, nullable=False)
    # Target workspace's model catalog entry, MCP integration or secret store id.
    # No FK because the referenced table depends on reference_kind. NULL leaves
    # the reference unlinked.
    resolved_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)


class ManagedRollout(WorkspaceModel):
    """One preview-then-apply of a tag, or an unassign, for one target.

    The preview is stored so apply can check it still describes the target:
    ``state_fingerprint`` hashes the target's managed rows and conflicting
    names at preview time.
    """

    __tablename__ = "managed_rollout"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    target_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("managed_target.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[ManagedRolloutKind] = mapped_column(
        MANAGED_ROLLOUT_KIND_ENUM, nullable=False
    )
    status: Mapped[ManagedRolloutStatus] = mapped_column(
        MANAGED_ROLLOUT_STATUS_ENUM,
        default=ManagedRolloutStatus.PREVIEWING,
        nullable=False,
    )
    tag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    preview: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    state_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    applied_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class ManagedPresetSkillBinding(WorkspaceModel):
    """A skill binding on a managed preset that the package owns.

    Bindings on a managed preset without a row here were added by the
    customer. Rollouts replace only the package's bindings.
    """

    __tablename__ = "managed_preset_skill_binding"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "preset_id",
            "skill_id",
            name="uq_managed_preset_skill_binding",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    preset_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("agent_preset.id", ondelete="CASCADE"), nullable=False
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("skill.id", ondelete="CASCADE"), nullable=False
    )


class ManagedDetachedCopy(WorkspaceModel):
    """A customer-owned copy made by detaching a managed resource.

    It records where the copy came from so the UI can say "detached from X".
    The copy itself is an ordinary resource and is never managed.
    """

    __tablename__ = "managed_detached_copy"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "resource_type",
            "local_id",
            name="uq_managed_detached_copy_local",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    local_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    original_local_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    original_source_id: Mapped[str] = mapped_column(String, nullable=False)
    original_name: Mapped[str] = mapped_column(String, nullable=False)
    detached_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )


class User(SQLAlchemyBaseUserTableUUID, Base):
    __tablename__ = "user"
    __table_args__ = (
        # Email lookups are case-insensitive; enforce the same uniqueness.
        Index("ix_user_email_lower", text("lower(email)"), unique=True),
    )

    first_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="userrole"), nullable=False, default=UserRole.BASIC
    )
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    # Relationships
    oauth_accounts: Mapped[list[OAuthAccount]] = relationship(
        "OAuthAccount",
        back_populates="user",
        cascade="all, delete",
        lazy="select",
        passive_deletes=True,
    )
    workspaces: Mapped[list[Workspace]] = relationship(
        "Workspace",
        back_populates="members",
        lazy="select",
        secondary=lambda: Membership.__table__,
        primaryjoin="User.id == Membership.user_id",
        secondaryjoin="Membership.workspace_id == Workspace.id",
        viewonly=True,
    )
    assigned_cases: Mapped[list[Case]] = relationship(
        "Case",
        back_populates="assignee",
        lazy="select",
    )
    access_tokens: Mapped[list[AccessToken]] = relationship(
        "AccessToken",
        back_populates="user",
        lazy="select",
        passive_deletes=True,
    )
    chats: Mapped[list[Chat]] = relationship(
        "Chat",
        back_populates="user",
        lazy="select",
        passive_deletes=True,
    )
    role_assignments: Mapped[list[UserRoleAssignment]] = relationship(
        "UserRoleAssignment",
        back_populates="user",
        foreign_keys="UserRoleAssignment.user_id",
        lazy="select",
        passive_deletes=True,
    )
    organizations: Mapped[list[Organization]] = relationship(
        "Organization",
        secondary="organization_membership",
        viewonly=True,
        back_populates="members",
        lazy="select",
    )


class AccessToken(SQLAlchemyBaseAccessTokenTableUUID, Base):
    __tablename__ = "access_token"
    __table_args__ = (Index("ix_access_token_user_id", "user_id"),)

    if TYPE_CHECKING:
        token: Mapped[str]
        created_at: Mapped[datetime]
        user_id: Mapped[uuid.UUID]

    id: Mapped[uuid.UUID] = mapped_column(UUID, unique=True, default=uuid.uuid4)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    mfa_verified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="When this session completed a security key or recovery code challenge",
    )
    step_up_verified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="When this session last verified a security key for step-up checks",
    )
    user: Mapped[User] = relationship(back_populates="access_tokens")


class WebAuthnCredential(Base, TimestampMixin):
    """A FIDO2/WebAuthn credential (security key or passkey) registered by a user."""

    __tablename__ = "webauthn_credential"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, unique=True
    )
    public_key: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, doc="COSE-encoded credential public key"
    )
    sign_count: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        doc="WebAuthn signature counter, an unsigned 32-bit value",
    )
    aaguid: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    transports: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    backup_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    backup_state: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class MfaRecoveryCode(Base, TimestampMixin):
    """A single-use MFA recovery code. Only a salted Argon2 hash is stored."""

    __tablename__ = "mfa_recovery_code"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    lookup: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        doc="Public lookup ID at the start of the code; selects the hash to check",
    )
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class SAMLRequestData(Base):
    """Stores SAML request data for validating responses.

    This replaces the disk cache to support distributed environments like Fargate.
    """

    __tablename__ = "saml_request_data"

    id: Mapped[str] = mapped_column(
        String,
        primary_key=True,
    )
    relay_state: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class BaseSecret(Base):
    """Base attributes shared across organization and workspace secrets."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    type: Mapped[str] = mapped_column(String(255), nullable=False, default="custom")
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encrypted_keys: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    environment: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default=DEFAULT_SECRETS_ENVIRONMENT,
    )
    tags: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(id={self.id}, name={self.name}, environment={self.environment})"


class OrganizationSecret(OrganizationModel, BaseSecret):
    __tablename__ = "organization_secret"
    __table_args__ = (UniqueConstraint("organization_id", "name", "environment"),)


class PlatformSecret(PlatformModel, BaseSecret):
    """Platform-level secrets."""

    __tablename__ = "platform_secret"
    __table_args__ = (UniqueConstraint("name", "environment"),)


class Secret(WorkspaceModel, BaseSecret):
    """Workspace secrets.

    ``source`` is ``local`` for values encrypted in ``encrypted_keys`` and
    ``aws_secrets_manager`` for references resolved at runtime from an
    organization-owned store. AWS-backed rows never carry remote values in
    ``encrypted_keys``; ``remote_key_mapping`` only declares output key names.
    """

    __tablename__ = "secret"
    __table_args__ = (
        UniqueConstraint("name", "environment", "workspace_id"),
        # A reference can only exist while its workspace authorization exists.
        ForeignKeyConstraint(
            ["workspace_id", "store_id"],
            [
                "workspace_secret_store_authorization.workspace_id",
                "workspace_secret_store_authorization.store_id",
            ],
            ondelete="RESTRICT",
            name="fk_secret_store_authorization",
        ),
    )

    source: Mapped[str] = mapped_column(
        String(64), nullable=False, default="local", server_default=text("'local'")
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("organization_secret_store.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    remote_reference: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    remote_key_mapping: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )

    workspace: Mapped[Workspace] = relationship(back_populates="secrets")
    store: Mapped[OrganizationSecretStore | None] = relationship(
        "OrganizationSecretStore", back_populates="secrets"
    )


class OrganizationSecretStore(OrganizationModel):
    """Organization-owned external secret store.

    ``encrypted_access_token`` holds the store's access token, for providers
    that need one (Bitwarden Secrets Manager, Azure Key Vault's client
    secret). It is write-only: the API only reports whether it is set.
    """

    __tablename__ = "organization_secret_store"
    __table_args__ = (
        # Matches the name the creating migration used.
        UniqueConstraint(
            "organization_id",
            "name",
            name="uq_organization_secret_store_organization_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    provider: Mapped[str] = mapped_column(
        String(64), nullable=False, default="aws_secrets_manager"
    )
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    all_workspaces: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    encrypted_access_token: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )

    secrets: Mapped[list[Secret]] = relationship(
        "Secret", back_populates="store", passive_deletes="all"
    )
    authorizations: Mapped[list[WorkspaceSecretStoreAuthorization]] = relationship(
        "WorkspaceSecretStoreAuthorization",
        back_populates="store",
        cascade="all, delete-orphan",
    )


class WorkspaceSecretStoreAuthorization(OrganizationModel):
    """Grants a workspace permission to reference an organization secret store."""

    __tablename__ = "workspace_secret_store_authorization"
    __table_args__ = (UniqueConstraint("workspace_id", "store_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    store_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("organization_secret_store.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    store: Mapped[OrganizationSecretStore] = relationship(
        "OrganizationSecretStore", back_populates="authorizations"
    )


class WorkspaceVariable(WorkspaceModel):
    __tablename__ = "workspace_variable"
    __table_args__ = (UniqueConstraint("name", "environment", "workspace_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    values: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=True)
    environment: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default=DEFAULT_SECRETS_ENVIRONMENT,
    )
    tags: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)

    workspace: Mapped[Workspace] = relationship(back_populates="variables")


class WorkspaceTunnel(WorkspaceModel):
    """Workspace-owned private network tunnel to a customer-managed provider."""

    __tablename__ = "workspace_tunnel"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name"),
        # Native tunnels have no Pangolin settings; Pangolin tunnels need all three.
        CheckConstraint(
            "provider <> 'pangolin' OR (endpoint IS NOT NULL AND client_id IS NOT "
            "NULL AND encrypted_client_secret IS NOT NULL)",
            name="pangolin_settings",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(63), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    provider: Mapped[str] = mapped_column(
        String(64), nullable=False, default="pangolin", server_default="pangolin"
    )
    # Pangolin connection settings. Native tunnels have none.
    endpoint: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    client_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encrypted_client_secret: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    encrypted_gateway_key: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    managed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    pangolin_site_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pangolin_client_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pangolin_resource_ids: Mapped[dict[str, int] | None] = mapped_column(
        JSONB, nullable=True
    )
    allowed_targets: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # Native tunnels: the site agent's one-time enrollment code (as a SHA-256
    # hash) and the only certificate serials the tunnel server accepts.
    enroll_code_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True
    )
    enroll_code_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    cert_serial: Mapped[str | None] = mapped_column(String(40), nullable=True)
    previous_cert_serial: Mapped[str | None] = mapped_column(String(40), nullable=True)


class TunnelCA(TimestampMixin, Base):
    """The installation's tunnel certificate authority. At most one row.

    The API creates it on first use and signs every agent and tunnel server
    certificate with it. The private key is encrypted with the database
    encryption key.
    """

    __tablename__ = "tunnel_ca"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    cert_pem: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_private_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class WorkloadIdentitySigningKey(TimestampMixin, Base):
    """Platform-wide RS256 signing keys for Tracecat's workload identity OIDC issuer.

    Keys move through ``staged`` -> ``active`` -> ``retiring`` -> ``retired`` so
    providers can cache a new public JWK before cutover and verify in-flight
    assertions after it. Private keys are wrapped and published rows are
    MAC-authenticated under the API-only workload identity keyring, and all key
    material is cleared on retirement.
    """

    __tablename__ = "workload_identity_signing_key"
    __table_args__ = (
        CheckConstraint(
            "(status = 'retired') = (encrypted_private_key IS NULL)",
            name="private_key_cleared_on_retire",
        ),
        CheckConstraint(
            "(status = 'retired') = (public_jwk IS NULL)",
            name="public_jwk_cleared_on_retire",
        ),
        CheckConstraint(
            "(status = 'retired') = (integrity_mac IS NULL)",
            name="integrity_mac_cleared_on_retire",
        ),
        Index(
            "uq_workload_identity_signing_key_active",
            "status",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "uq_workload_identity_signing_key_staged",
            "status",
            unique=True,
            postgresql_where=text("status = 'staged'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    kid: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    public_jwk: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    encrypted_private_key: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    integrity_mac: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    activated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    retired_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class TunnelServerStatus(TimestampMixin, Base):
    """What the API reads from the tunnel server's latest status report. At most one row.

    Shared by every API replica, so site status reads the same everywhere.
    """

    __tablename__ = "tunnel_server_status"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    reported_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    install_sh_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    online_tunnel_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID), nullable=False, default=list
    )
    """Tunnels whose agents the latest report listed as connected."""


class WorkflowDefinition(WorkspaceModel):
    """A workflow definition.

    This is the underlying representation/snapshot of a workflow in the system, which
    can directly execute in the runner.

    Shoulds
    -------
    1. Be convertible into a Workspace Workflow + Acitons
    2. Be convertible into a YAML DSL
    3. Be able to be versioned

    Shouldn'ts
    ----------
    1. Have any stateful information

    Relationships
    -------------
    - 1 Workflow to many WorkflowDefinitions

    """

    __tablename__ = "workflow_definition"
    __table_args__ = (
        # Serves the hot definition lookup (workspace_id, workflow_id) ordered
        # or filtered by version, plus workspace-scoped scans and RLS predicates.
        Index(
            "ix_workflow_definition_workspace_id_workflow_id_version",
            "workspace_id",
            "workflow_id",
            "version",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
    )
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=True, default=dict)
    alias: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True, doc="Workflow alias at commit time"
    )
    registry_lock: Mapped[dict[str, str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc=(
            "Frozen registry versions at commit time. "
            "Maps repository origin to version string."
        ),
    )

    workflow: Mapped[Workflow] = relationship(back_populates="definitions")


class WorkflowFolder(WorkspaceModel):
    """Folder for organizing workflows.

    Uses materialized path pattern for hierarchical structure.
    Path format: "/parent/child/" where each segment is the folder name.
    Root folders have path "/foldername/".
    """

    __tablename__ = "workflow_folder"
    __table_args__ = (
        UniqueConstraint(
            "path", "workspace_id", name="uq_workflow_folder_path_workspace"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(
        String, index=True, nullable=False, doc="Full materialized path: /parent/child/"
    )

    workspace: Mapped[Workspace] = relationship(back_populates="folders")
    workflows: Mapped[list[Workflow]] = relationship(
        "Workflow", back_populates="folder", cascade="all, delete-orphan"
    )

    @property
    def parent_path(self) -> str:
        """Get the parent path of this folder."""
        if self.path == "/":
            return "/"

        # Remove trailing slash, split by slashes, remove the last segment, join back
        path_parts = self.path.rstrip("/").split("/")
        if len(path_parts) <= 2:  # Root level folder like "/folder/"
            return "/"

        return "/".join(path_parts[:-1]) + "/"

    @property
    def is_root(self) -> bool:
        """Check if this is a root-level folder."""
        return self.path.count("/") <= 2  # "/foldername/" has two slashes


class WorkflowTagLink(Base):
    """Link table for workflows and workflow tags."""

    __tablename__ = "workflow_tag_link"
    __table_args__ = (PrimaryKeyConstraint("tag_id", "workflow_id"),)

    tag_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("workflow_tag.id", ondelete="CASCADE"),
        nullable=False,
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


class Workflow(WorkspaceModel):
    """The workflow state.

    Notes
    -----
    - This table serves as the source of truth for the workflow regardless of operating
     mode (headless or not)
    - Workflow controls (status, scheduels, etc.) are stored and modified here
    - Workflow definitions are executable instances (snapshots) of the workflow

    Relationships
    -------------
    - 1 Workflow to many WorkflowDefinitions
    """

    __tablename__ = "workflow"
    __table_args__ = (
        UniqueConstraint(
            "alias", "workspace_id", name="uq_workflow_alias_workspace_id"
        ),
        # Target of the trigger bindings' same-workspace foreign key.
        UniqueConstraint("id", "workspace_id"),
        Index(
            "ix_workflow_workspace_folder_created_at_id",
            "workspace_id",
            "folder_id",
            desc("created_at"),
            desc("id"),
        ),
        Index(
            "ix_workflow_workspace_created_at_id",
            "workspace_id",
            desc("created_at"),
            desc("id"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="offline", nullable=False)
    version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    entrypoint: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="ID of the node directly connected to the trigger.",
    )
    expects: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="Input schema for the workflow",
    )
    expects_order: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Author's key order for expects; JSONB does not keep object key order",
    )
    returns: Mapped[Any | None] = mapped_column(
        JSONB, nullable=True, doc="Workflow return values"
    )
    trigger_position_x: Mapped[float] = mapped_column(
        Float,
        default=0.0,
        nullable=False,
        doc="Trigger node X position",
    )
    trigger_position_y: Mapped[float] = mapped_column(
        Float,
        default=0.0,
        nullable=False,
        doc="Trigger node Y position",
    )
    graph_version: Mapped[int] = mapped_column(
        Integer,
        default=1,
        nullable=False,
        doc="Graph version for optimistic concurrency control. Incremented on each graph mutation.",
    )
    viewport_x: Mapped[float] = mapped_column(
        Float,
        default=0.0,
        nullable=False,
        doc="Viewport X position",
    )
    viewport_y: Mapped[float] = mapped_column(
        Float,
        default=0.0,
        nullable=False,
        doc="Viewport Y position",
    )
    viewport_zoom: Mapped[float] = mapped_column(
        Float,
        default=1.0,
        nullable=False,
        doc="Viewport zoom level",
    )
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="Workflow configuration",
    )
    alias: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True, doc="Alias for the workflow"
    )
    git_sync_branch: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Shared preferred branch for workflow publish operations",
    )
    error_handler: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Workflow alias or ID for the workflow to run when this fails.",
    )
    icon_url: Mapped[str | None] = mapped_column(String, nullable=True)
    registry_lock: Mapped[dict[str, str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc=(
            "Maps repository origin to pinned version string. "
            "Example: {'tracecat_registry': '1.2.3', 'git+ssh://...': '0.5.0'}"
        ),
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow_folder.id", ondelete="CASCADE"),
        nullable=True,
    )

    workspace: Mapped[Workspace] = relationship(back_populates="workflows")
    folder: Mapped[WorkflowFolder | None] = relationship(back_populates="workflows")
    actions: Mapped[list[Action]] = relationship(
        "Action",
        back_populates="workflow",
        cascade="all, delete",
        lazy="selectin",
    )
    definitions: Mapped[list[WorkflowDefinition]] = relationship(
        "WorkflowDefinition",
        back_populates="workflow",
        cascade="all, delete",
    )
    webhook: Mapped[Webhook] = relationship(
        "Webhook",
        back_populates="workflow",
        cascade="all, delete",
        lazy="selectin",
        uselist=False,
    )
    case_trigger: Mapped[CaseTrigger] = relationship(
        "CaseTrigger",
        back_populates="workflow",
        cascade="all, delete",
        lazy="selectin",
        uselist=False,
    )
    schedules: Mapped[list[Schedule]] = relationship(
        "Schedule",
        back_populates="workflow",
        cascade="all, delete",
        lazy="selectin",
    )
    tags: Mapped[list[WorkflowTag]] = relationship(
        "WorkflowTag",
        secondary=WorkflowTagLink.__table__,
        back_populates="workflows",
    )


class WebhookApiKey(WorkspaceModel):
    __tablename__ = "webhook_api_key"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    webhook_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("webhook.id", ondelete="CASCADE"),
        nullable=True,
        unique=True,
    )
    hashed: Mapped[str] = mapped_column(String(128), nullable=False)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    preview: Mapped[str] = mapped_column(String(16), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)

    webhook: Mapped[Webhook | None] = relationship(back_populates="api_key")


class ServiceAccount(OrganizationModel):
    """A machine identity scoped to an organization or workspace."""

    __tablename__ = "service_account"
    __table_args__ = (
        CheckConstraint(
            "workspace_id IS NULL OR organization_id IS NOT NULL",
            name="service_account_workspace_requires_org",
        ),
        # Column-list SET NULL so removing the owner never nulls organization_id.
        ForeignKeyConstraint(
            ["organization_id", "owner_user_id"],
            [
                "organization_membership.organization_id",
                "organization_membership.user_id",
            ],
            name="fk_service_account_owner_org_membership",
            ondelete="SET NULL (owner_user_id)",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    disabled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    scopes: Mapped[list[Scope]] = relationship(
        "Scope",
        secondary="service_account_scope",
        lazy="select",
    )
    api_keys: Mapped[list[ServiceAccountApiKey]] = relationship(
        "ServiceAccountApiKey",
        back_populates="service_account",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class ServiceAccountApiKey(RecordModel):
    """Credential material for a service account."""

    __tablename__ = "service_account_api_key"
    __table_args__ = (
        Index(
            "ix_service_account_api_key_active_unique",
            "service_account_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    service_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("service_account.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    key_id: Mapped[str] = mapped_column(
        String(32), nullable=False, unique=True, index=True
    )
    hashed: Mapped[str] = mapped_column(String(128), nullable=False)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    preview: Mapped[str] = mapped_column(String(32), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )

    service_account: Mapped[ServiceAccount] = relationship(
        "ServiceAccount",
        back_populates="api_keys",
    )


class MCPPersonalAccessToken(RecordModel):
    """Credential material for MCP-only personal access tokens."""

    __tablename__ = "mcp_personal_access_token"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    workspace_id: Mapped[WorkspaceID | None] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    key_id: Mapped[str] = mapped_column(
        String(32), nullable=False, unique=True, index=True
    )
    hashed: Mapped[str] = mapped_column(String(128), nullable=False)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    preview: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )


class MCPClientConnection(RecordModel):
    """Latest MCP connection per user, credential, MCP client and IP address.

    Rows are upserted on MCP ``initialize``; individual sessions and tool calls
    are not stored.
    """

    __tablename__ = "mcp_client_connection"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "user_id",
            "credential_type",
            "credential_id",
            "client_name",
            "ip_address",
            name="uq_mcp_client_connection_identity",
        ),
        Index(
            "ix_mcp_client_connection_organization_id_user_id",
            "organization_id",
            "user_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[WorkspaceID | None] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        doc="Workspace of the MCP token. NULL for organization-wide OAuth connections.",
    )
    credential_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        doc="'mcp_token' or 'oauth_client'",
    )
    credential_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="MCP token key_id or OAuth client_id",
    )
    credential_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Registered OAuth client name. NULL for MCP tokens.",
    )
    client_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="MCP client name from the initialize request. Empty when not reported.",
    )
    client_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    ip_address: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        doc="Client IP address. Empty when it could not be resolved.",
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )


class ScimConnection(RecordModel):
    """Bearer credential the identity provider uses to reach the SCIM endpoints.

    One connection per organization. It carries no scopes column: the authority
    is fixed in code by what the SCIM paths write, not configured per row.
    """

    __tablename__ = "scim_connection"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    key_id: Mapped[str] = mapped_column(
        String(32), nullable=False, unique=True, index=True
    )
    hashed: Mapped[str] = mapped_column(String(128), nullable=False)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    preview: Mapped[str] = mapped_column(String(32), nullable=False)
    # Pending until an admin reviews what arrived; nothing is admitted before.
    status: Mapped[ScimConnectionStatus] = mapped_column(
        SCIM_CONNECTION_STATUS_ENUM,
        nullable=False,
        default=ScimConnectionStatus.PENDING,
        server_default=ScimConnectionStatus.PENDING,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )


class Webhook(WorkspaceModel):
    """A workflow's webhook, and the settings of its ``webhook`` trigger.

    The webhook router reads this row. ``trigger_id`` links the ``trigger``
    row that shows it in the Triggers tab; a webhook gets one when it is first
    turned on, and keeps it when it goes offline. Never-used webhooks have
    none, so the column stays nullable. Deleting the trigger leaves the
    webhook (the key nulls only ``trigger_id``). A database trigger deletes
    the ``trigger`` row when the webhook goes, including by cascade from its
    workflow, and copies status changes to it.
    """

    __tablename__ = "webhook"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="SET NULL (trigger_id)",
        ),
        Index("uq_webhook_trigger_id", "trigger_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(String(16), default="offline", nullable=False)
    methods: Mapped[list[str]] = mapped_column(
        JSONB,
        default=lambda: ["POST"],
        nullable=False,
        server_default=text("'[\"POST\"]'::jsonb"),
    )
    filters: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=True)
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    allowlisted_cidrs: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    include_headers: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        server_default=text("false"),
    )
    awaitable: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
        server_default=text("true"),
        doc="Wait mode. On: the webhook starts its own workflow only, and"
        " /wait and /draft work. Off: it may start any number of targets.",
    )
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)

    workflow: Mapped[Workflow] = relationship(back_populates="webhook")
    api_key: Mapped[WebhookApiKey | None] = relationship(
        "WebhookApiKey",
        back_populates="webhook",
        cascade="all, delete-orphan",
        uselist=False,
        lazy="selectin",
    )

    @property
    def secret(self) -> str:
        # Using legacy format to prevent webhook url changes
        id_part = f"wh-{self.id.hex}"
        return hashlib.sha256(f"{id_part}{get_signing_secret()}".encode()).hexdigest()

    @property
    def url(self) -> str:
        short_wf_id = WorkflowUUID.make_short(self.workflow_id)
        return f"{config.TRACECAT__PUBLIC_API_URL}/webhooks/{short_wf_id}/{self.secret}"

    @property
    def normalized_methods(self) -> tuple[str, ...]:
        return tuple(m.lower() for m in self.methods)

    @property
    def has_active_api_key(self) -> bool:
        return self.api_key is not None and self.api_key.revoked_at is None

    @property
    def api_key_preview(self) -> str | None:
        return self.api_key.preview if self.api_key else None

    @property
    def api_key_created_at(self) -> datetime | None:
        return self.api_key.created_at if self.api_key else None

    @property
    def api_key_last_used_at(self) -> datetime | None:
        return self.api_key.last_used_at if self.api_key else None

    @property
    def api_key_revoked_at(self) -> datetime | None:
        return self.api_key.revoked_at if self.api_key else None


class CaseTrigger(WorkspaceModel):
    """A workflow's case trigger, and the settings of its ``case_trigger``
    trigger. A case trigger made in the Triggers tab with no workflow of its
    own has no ``workflow_id``; its trigger row is made with it.

    The case trigger outbox and dispatcher read this row. ``trigger_id``
    links the ``trigger`` row that shows it in the Triggers tab; a case
    trigger gets one when it is first turned on, and keeps it when it goes
    offline. Never-used case triggers have none, so the column stays
    nullable. Deleting the trigger leaves the case trigger (the key nulls only
    ``trigger_id``). A database trigger deletes the ``trigger`` row when the
    case trigger goes, including by cascade from its workflow, and copies
    status changes to it.
    """

    __tablename__ = "case_trigger"
    __table_args__ = (
        UniqueConstraint("workflow_id"),
        # Case writes check for an online trigger in their workspace.
        Index(
            "ix_case_trigger_online_workspace_id",
            "workspace_id",
            postgresql_where=text("status = 'online'"),
        ),
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="SET NULL (trigger_id)",
        ),
        Index("uq_case_trigger_trigger_id", "trigger_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(String(16), default="offline", nullable=False)
    event_types: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    tag_filters: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
        # NULL for a case trigger made in the Triggers tab with no workflow of
        # its own; Postgres lets the unique key hold many.
        nullable=True,
        unique=True,
    )
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)

    workflow: Mapped[Workflow] = relationship(back_populates="case_trigger")


class Form(WorkspaceModel):
    """Form configuration for a workflow. One form per workflow.

    Deliberately has no relationship on ``Workflow``: ``layout`` can carry
    inline images and must not load with every workflow.
    """

    __tablename__ = "form"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("workflow.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    status: Mapped[str] = mapped_column(
        String(16), default=FormStatus.OFFLINE.value, nullable=False
    )
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    success_message: Mapped[str | None] = mapped_column(String, nullable=True)
    layout: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Ordered layout entries. Null renders every input in schema order.",
    )


class FormSubmission(WorkspaceModel):
    """One submission of a form, with the answers that started the run."""

    __tablename__ = "form_submission"
    __table_args__ = (
        Index(
            "ix_form_submission_form_created",
            "workspace_id",
            "form_id",
            "created_at",
            "surrogate_id",
        ),
        Index(
            "ix_form_submission_user_created",
            "submitted_by_user_id",
            "created_at",
            "surrogate_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    form_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("form.id", ondelete="CASCADE"), nullable=False
    )
    submitted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    submitted_by_service_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("service_account.id", ondelete="SET NULL"), nullable=True
    )
    answers: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=False,
        doc="Normalized trigger inputs the run was started with",
    )
    visible_fields: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        nullable=False,
        doc="Names of the fields the requester saw when submitting",
    )
    definition_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Workflow definition version the submission ran against",
    )
    wf_exec_id: Mapped[str] = mapped_column(String, nullable=False)


class FormView(WorkspaceModel):
    """A user's view of a form. Views in the same few minutes count once."""

    __tablename__ = "form_view"
    __table_args__ = (
        # Concurrent views in one window insert one row.
        UniqueConstraint(
            "workspace_id",
            "form_id",
            "user_id",
            "window_start",
            name="uq_form_view_form_user_window",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    form_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("form.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    window_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        doc="Start of the dedupe window the view falls in",
    )


class FormFile(WorkspaceModel):
    """A file uploaded to a form's ``file`` field.

    Not the shared ``File`` table: case attachments deduplicate by content
    hash and share blobs. A form file owns its blob, stored under
    ``forms/{workspace_id}/{form_id}/{id}``. ``submission_id`` is null until a
    submission claims the file.
    """

    __tablename__ = "form_file"
    __table_args__ = (
        # Pending counts and expiry.
        Index(
            "ix_form_file_form_submission_created",
            "workspace_id",
            "form_id",
            "submission_id",
            "created_at",
        ),
        Index("ix_form_file_submission_id", "submission_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    form_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("form.id", ondelete="CASCADE"), nullable=False
    )
    submission_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("form_submission.id", ondelete="CASCADE"), nullable=True
    )
    field: Mapped[str] = mapped_column(
        String, nullable=False, doc="Name of the form field the file was uploaded to"
    )
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_by_service_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("service_account.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc=(
            "Filename as uploaded. Data only, never part of a storage path. Its "
            "length limit is configurable, so validation enforces it, not the column."
        ),
    )
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False, doc="Size in bytes")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class EventSource(SoftDeleteMixin, WorkspaceModel):
    """A configured inbound feed of events, such as a customer's SNS topic.

    ``kind`` says how events arrive and are verified; ``config`` holds that
    kind's settings, validated per kind in the service. For ``aws_sns`` it is
    ``{"topic_arn": ...}``, the only topic the source accepts. Several triggers
    can read one source, so a feed needs one subscription however many
    triggers use it.

    ``provisioning_status`` and ``provisioning_error`` track the lifecycle of
    platform-managed external resources (such as managed SNS topics), while
    ``deleted_at`` (via ``SoftDeleteMixin``) enables asynchronous teardown for
    managed kinds. Bring-your-own ``aws_sns`` sources always stay ``ready`` and
    are hard-deleted immediately.
    """

    __tablename__ = "event_source"
    __table_args__ = (
        # Target of the composite keys that keep children in this workspace.
        UniqueConstraint("id", "workspace_id"),
        # One source per SNS topic per workspace.
        Index(
            "uq_event_source_aws_sns_topic",
            "workspace_id",
            text("(config ->> 'topic_arn')"),
            unique=True,
            postgresql_where=text("kind = 'aws_sns'"),
        ),
        # Reconciler work queue: only sources needing provisioning or teardown.
        Index(
            "ix_event_source_provisioning_work",
            "provisioning_status",
            "updated_at",
            postgresql_where=text("provisioning_status IN ('pending', 'deleting')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
        nullable=False,
        doc="The kind's settings, e.g. the pinned topic of an SNS source",
    )
    status: Mapped[str] = mapped_column(
        String(16), default=TriggerStatus.OFFLINE.value, nullable=False
    )
    provisioning_status: Mapped[str] = mapped_column(
        String(16),
        default=ProvisioningStatus.READY.value,
        server_default=ProvisioningStatus.READY.value,
        nullable=False,
        doc=(
            "Lifecycle state of any platform-managed external resource "
            "(pending, ready, failed, deleting). Bring-your-own sources stay ready."
        ),
    )
    provisioning_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
        doc="Last error from provisioning or tearing down an external resource.",
    )
    subscription_status: Mapped[str] = mapped_column(
        String(16), default=SubscriptionStatus.PENDING.value, nullable=False
    )
    subscription_ref: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
        doc="The provider's subscription ID, e.g. the SNS subscription ARN",
    )
    endpoint_token: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        doc=(
            "Random token in the endpoint URL handed to the customer. "
            "Set once at creation; the URL must not change after that."
        ),
    )


TRIGGER_BINDING_TARGET_CHECK = (
    "(target_type = 'workflow' AND workflow_id IS NOT NULL"
    " AND agent_preset_id IS NULL AND instruction IS NULL"
    " AND target_trigger_id IS NULL)"
    " OR (target_type = 'agent' AND agent_preset_id IS NOT NULL"
    " AND workflow_id IS NULL AND instruction IS NOT NULL"
    " AND target_trigger_id IS NULL)"
    " OR (target_type NOT IN ('workflow', 'agent')"
    " AND target_type ~ '^[a-z][a-z0-9_]{0,15}$'"
    " AND target_trigger_id IS NOT NULL AND target_trigger_id <> trigger_id"
    " AND workflow_id IS NULL AND agent_preset_id IS NULL AND instruction IS NULL)"
)
"""``trigger_binding``'s target shape. A built-in target names a workflow or
an agent preset; any other target type names another trigger in the
workspace, which an installed trigger extension dispatches."""


class Trigger(WorkspaceModel):
    """A rule over events. v1 fires once per matching event.

    The generic header. ``kind`` says what the trigger matches and never
    changes after create. A kind with settings keeps them in its own detail
    table, one row per trigger (``object_storage_trigger`` for
    ``object_storage``); the service writes header and detail together.
    """

    __tablename__ = "trigger"
    __table_args__ = (
        # Target of the composite keys that keep detail rows and bindings in
        # this workspace.
        UniqueConstraint("id", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=TriggerStatus.OFFLINE.value, nullable=False
    )


class ObjectStorageTrigger(Base):
    """Settings of an ``object_storage`` trigger: which source, which keys.

    One row per trigger of that kind, deleted with it. The dispatcher finds a
    source's triggers here and joins ``trigger`` for the online ones.
    """

    __tablename__ = "object_storage_trigger"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        # A trigger never reads another workspace's source. No cascade: a
        # source with triggers is not deleted out from under them. NO ACTION
        # (not RESTRICT) so a workspace delete, which cascades to both rows in
        # one statement, still passes.
        ForeignKeyConstraint(
            ["source_id", "workspace_id"],
            ["event_source.id", "event_source.workspace_id"],
        ),
        Index("ix_object_storage_trigger_source_id", "source_id"),
    )

    trigger_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    key_prefix: Mapped[str] = mapped_column(
        String(1024),
        default="",
        server_default="",
        nullable=False,
        doc="Only object keys starting with this match. Empty matches every key.",
    )


class TableTrigger(Base):
    """Settings of a ``table`` trigger: which table, which changes, which rows.

    One row per trigger of that kind, deleted with it. Deleting the table
    deletes this row, and a database trigger then deletes the ``trigger``
    row, so no trigger is left without settings. ``filter`` names user
    columns by their ID, not their name: a renamed column stays matched, and
    a dropped one never matches a column created later under its name.
    """

    __tablename__ = "table_trigger"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        # A table trigger never names another workspace's table.
        ForeignKeyConstraint(
            ["table_id", "workspace_id"],
            ["tables.id", "tables.workspace_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("cardinality(operations) > 0", name="operations"),
        Index("ix_table_trigger_table_id", "table_id"),
    )

    trigger_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    table_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    operations: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)),
        nullable=False,
        doc="The row changes it fires on: insert, update or both",
    )
    filter: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="A filter tree over the row (tracecat.query.filters), with user"
        " columns named by ID. Null matches every row.",
    )


class TriggerBinding(WorkspaceModel):
    """Links a trigger to one target: a workflow, an agent preset, or (for a
    trigger extension's target type) another trigger.

    The target's version is read when a run starts: the workflow's published
    definition, or the preset's current version. An agent binding carries the
    instruction its runs start with; agents take no input schema.
    """

    __tablename__ = "trigger_binding"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        # A binding never targets another workspace's workflow or preset.
        ForeignKeyConstraint(
            ["workflow_id", "workspace_id"],
            ["workflow.id", "workflow.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["agent_preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            ondelete="CASCADE",
        ),
        # A binding to another trigger (a trigger extension's target type).
        ForeignKeyConstraint(
            ["target_trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(TRIGGER_BINDING_TARGET_CHECK, name="target"),
        # A second binding to the same target would start it twice per event.
        UniqueConstraint("trigger_id", "workflow_id"),
        UniqueConstraint("trigger_id", "agent_preset_id"),
        Index(
            "uq_trigger_binding_trigger_id_target_trigger_id",
            "trigger_id",
            "target_trigger_id",
            unique=True,
        ),
        Index("ix_trigger_binding_workflow_id", "workflow_id"),
        Index("ix_trigger_binding_agent_preset_id", "agent_preset_id"),
        Index(
            "ix_trigger_binding_target_trigger_id",
            "target_trigger_id",
            postgresql_where=text("target_trigger_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    trigger_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_trigger_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="The trigger this binding feeds, for a trigger extension's target type",
    )
    status: Mapped[str] = mapped_column(
        String(16), default=TriggerStatus.ONLINE.value, nullable=False
    )


class TriggerExtensionConfig(Base):
    """Per-trigger settings owned by an installed trigger extension."""

    __tablename__ = "trigger_extension_config"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        Index("ix_trigger_extension_config_workspace_id_kind", "workspace_id", "kind"),
    )

    trigger_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    extension_name: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TriggerEmissionReceipt(Base):
    """Idempotent receipt per ``(trigger_id, emission_key)`` queued by an extension."""

    __tablename__ = "trigger_emission_receipt"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("trigger_id", "emission_key"),
        Index(
            "ix_trigger_emission_receipt_workspace_id_created_at",
            "workspace_id",
            "created_at",
        ),
        Index(
            "ix_trigger_emission_receipt_workspace_trigger_created_at",
            "workspace_id",
            "trigger_id",
            "created_at",
        ),
        Index(
            "ix_trigger_emission_receipt_created_at",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    trigger_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    emission_key: Mapped[str] = mapped_column(String(128), nullable=False)
    fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    generation: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


TRIGGER_DISPATCH_OUTCOME_STATUS_CHECK = "status = 'dropped'"


class TriggerDispatchOutcome(Base):
    """Durable drop record for one ``event_outbox`` row (per-binding or row-level).

    Drop-only table written via ``INSERT ... ON CONFLICT DO NOTHING`` in the
    same transaction that deletes or stops an ``event_outbox`` row after a
    permanent drop, entitlement miss, missing handler, or attempt-cap /
    lease-expiry stop. Clean deliveries and in-flight retries write zero rows
    here (retries rely on idempotent starts with the original
    ``occurrence_key``). Row-level drops without a specific binding (missing
    handler, permanent matcher failure, or lease-expired cap stop) persist with
    ``binding_id IS NULL``.

    Growth & retention: only terminal drops and attempt-cap stops write rows
    here. Rows are reclaimed on workspace deletion via ``workspace_id``
    ``ON DELETE CASCADE`` and indexed by ``(workspace_id, created_at)`` for a
    follow-up scheduled retention/pruning job.
    """

    __tablename__ = "trigger_dispatch_outcome"
    __table_args__ = (
        CheckConstraint(TRIGGER_DISPATCH_OUTCOME_STATUS_CHECK, name="status"),
        CheckConstraint("attempts >= 1", name="attempts_positive"),
        Index(
            "uq_trigger_dispatch_outcome_outbox_id_binding_id",
            "outbox_id",
            "binding_id",
            unique=True,
            postgresql_where=text("binding_id IS NOT NULL"),
        ),
        Index(
            "uq_trigger_dispatch_outcome_outbox_id_row_level",
            "outbox_id",
            unique=True,
            postgresql_where=text("binding_id IS NULL"),
        ),
        Index(
            "ix_trigger_dispatch_outcome_workspace_id_created_at",
            "workspace_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    outbox_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    binding_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    occurrence_key: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default="dropped", server_default="dropped", nullable=False
    )
    attempts: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class EventOutbox(Base):
    """One received event (one object) that still has to start its targets.

    Ingest writes the row and answers the sender only after the commit. The
    dispatcher claims a row by moving ``next_attempt_at`` ahead (a lease),
    starts its targets with fixed run IDs, and deletes the row once every
    start is accepted.

    ``next_attempt_at`` is when the row is next ready. New rows default to
    now. NULL means the row stopped retrying: it hit the attempt cap and stays
    with its ``attempts`` and ``last_error`` for inspection. The readiness
    filter ``next_attempt_at <= now()`` skips such rows by itself.

    An event arrives either through a source (``source_id``; object storage)
    or for one trigger (``trigger_id``; webhooks and table triggers, which
    have no source). A check requires exactly one of the two. A table row
    change that matches several triggers is one row per matched trigger.
    Duplicates from a source are caught per source by
    ``(source_id, occurrence_key)``. ``kind`` is the trigger kind the event
    is for.
    """

    __tablename__ = "event_outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "workspace_id"],
            ["event_source.id", "event_source.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "num_nonnulls(source_id, trigger_id) = 1",
            name="source_or_trigger",
        ),
        # A redelivered message hits this and is not queued twice. Per source,
        # because two sources (in one workspace or two) may see the same object.
        UniqueConstraint("source_id", "occurrence_key"),
        # Each workspace's ready rows, oldest first.
        Index("ix_event_outbox_dispatch", "workspace_id", "next_attempt_at", "id"),
        # Deleting a trigger finds its rows.
        Index(
            "ix_event_outbox_trigger_id",
            "trigger_id",
            postgresql_where=text("trigger_id IS NOT NULL"),
        ),
        # An event queued for a trigger is queued once per occurrence.
        Index(
            "uq_event_outbox_trigger_id_occurrence_key",
            "trigger_id",
            "occurrence_key",
            unique=True,
            postgresql_where=text("trigger_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    occurrence_key: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        doc="sha256 hex of the event's identity (bucket, key, version, sequencer)",
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=True
    )
    attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    chain: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID),
        nullable=False,
        default=list,
        server_default="{}",
        doc=(
            "IDs of the triggers whose runs led to this event, oldest first "
            "(tracecat.triggers.chain). Empty for an event from outside Tracecat."
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class Schedule(WorkspaceModel):
    """A workflow schedule, and the settings of its ``schedule`` trigger.

    The Temporal schedule reads this row. ``trigger_id`` links the
    ``trigger`` row that shows it in the Triggers tab; the schedule service
    writes both together, and deleting the trigger deletes the schedule. A
    database trigger deletes the ``trigger`` row when the schedule goes,
    including by cascade from its workflow. Null only for rows the previous
    release wrote during a rollout; a later release backfills those and makes
    the column NOT NULL.
    """

    __tablename__ = "schedule"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            ondelete="CASCADE",
        ),
        Index("uq_schedule_trigger_id", "trigger_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    status: Mapped[Literal["online", "offline"]] = mapped_column(
        String(16), default="online", nullable=False
    )
    cron: Mapped[str | None] = mapped_column(String, nullable=True)
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=True)
    every: Mapped[timedelta | None] = mapped_column(Interval(), nullable=True)
    offset: Mapped[timedelta | None] = mapped_column(
        Interval(),
        nullable=True,
        doc="ISO 8601 duration string",
    )
    start_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="ISO 8601 datetime string",
    )
    end_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="ISO 8601 datetime string",
    )
    timeout: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        doc="The maximum number of seconds to wait for the workflow to complete",
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)

    workflow: Mapped[Workflow] = relationship(back_populates="schedules")


class Action(WorkspaceModel):
    """The workspace action state."""

    __tablename__ = "action"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    type: Mapped[str] = mapped_column(
        String, nullable=False, doc="The action type, i.e. UDF key"
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="offline", nullable=False)
    inputs: Mapped[str] = mapped_column(
        String,
        default="",
        nullable=False,
        doc=(
            "YAML string containing input configuration. The default value is an empty "
            "string, which is `null` in YAML flow style."
        ),
    )
    control_flow: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
    )
    is_interactive: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        doc="Whether the action is interactive",
    )
    interaction: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="The interaction configuration for the action",
    )
    environment: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Override environment for this action's execution",
    )
    position_x: Mapped[float] = mapped_column(
        Float,
        default=0.0,
        nullable=False,
        doc="Node X position in workflow canvas",
    )
    position_y: Mapped[float] = mapped_column(
        Float,
        default=0.0,
        nullable=False,
        doc="Node Y position in workflow canvas",
    )
    upstream_edges: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        default=list,
        nullable=False,
        doc="List of incoming edges: [{'source_id': 'act-xxx', 'source_handle': 'success'}]",
    )
    locked_execution_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Past execution whose result draft runs reuse instead of running",
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    workflow: Mapped[Workflow] = relationship(back_populates="actions")

    @property
    def ref(self) -> str:
        """Slugified title of the action. Used for references."""
        return action.ref(self.title)


class BaseRegistryRepository(Base):
    """Shared fields for registry repositories."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True
    )
    origin: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc=(
            "Tells you where the template action was created from. Can use this to "
            "track the hierarchy of templates."
        ),
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    commit_sha: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="The SHA of the last commit that was synced from the repository",
    )


class RegistryRepository(OrganizationModel, BaseRegistryRepository):
    """A repository of templates and actions."""

    __tablename__ = "registry_repository"
    __table_args__ = (UniqueConstraint("organization_id", "origin"),)

    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("registry_version.id", ondelete="SET NULL"),
        doc="The active registry version for this repository.",
    )
    actions: Mapped[list[RegistryAction]] = relationship(
        "RegistryAction",
        back_populates="repository",
        cascade="all, delete",
        lazy="selectin",
    )
    versions: Mapped[list[RegistryVersion]] = relationship(
        "RegistryVersion",
        back_populates="repository",
        cascade="all, delete",
        foreign_keys="[RegistryVersion.repository_id]",
    )
    current_version: Mapped[RegistryVersion | None] = relationship(
        "RegistryVersion",
        foreign_keys=[current_version_id],
        uselist=False,
    )


class PlatformRegistryRepository(PlatformModel, BaseRegistryRepository):
    """A platform-owned repository of templates and actions."""

    __tablename__ = "platform_registry_repository"
    __table_args__ = (UniqueConstraint("origin"),)

    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("platform_registry_version.id", ondelete="SET NULL"),
        doc="The active platform registry version for this repository.",
    )
    actions: Mapped[list[PlatformRegistryAction]] = relationship(
        "PlatformRegistryAction",
        back_populates="repository",
        cascade="all, delete",
        lazy="selectin",
    )
    versions: Mapped[list[PlatformRegistryVersion]] = relationship(
        "PlatformRegistryVersion",
        back_populates="repository",
        cascade="all, delete",
        foreign_keys="[PlatformRegistryVersion.repository_id]",
    )
    current_version: Mapped[PlatformRegistryVersion | None] = relationship(
        "PlatformRegistryVersion",
        foreign_keys=[current_version_id],
        uselist=False,
    )


class BaseRegistryAction(Base):
    """Shared fields for registry actions."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(String, nullable=False)
    namespace: Mapped[str] = mapped_column(String, nullable=False)
    origin: Mapped[str] = mapped_column(String, nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False)
    default_title: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="The default title of the action"
    )
    display_group: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="The presentation group of the action"
    )
    doc_url: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Link to documentation"
    )
    author: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Author of the action"
    )
    deprecated: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Marks action as deprecated along with message",
    )
    secrets: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="The secrets required by the action",
    )
    interface: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=True, doc="The interface of the action"
    )
    implementation: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="The action's implementation",
    )
    options: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="The action's options",
    )

    @property
    def action(self) -> str:
        return f"{self.namespace}.{self.name}"


class RegistryAction(OrganizationModel, BaseRegistryAction):
    """A registry action."""

    __tablename__ = "registry_action"
    __table_args__ = (UniqueConstraint("organization_id", "namespace", "name"),)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("registry_repository.id", ondelete="CASCADE"),
        nullable=True,
    )

    repository: Mapped[RegistryRepository] = relationship(back_populates="actions")


class PlatformRegistryAction(PlatformModel, BaseRegistryAction):
    """A platform registry action."""

    __tablename__ = "platform_registry_action"
    __table_args__ = (UniqueConstraint("namespace", "name"),)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("platform_registry_repository.id", ondelete="CASCADE"),
        nullable=True,
    )

    repository: Mapped[PlatformRegistryRepository] = relationship(
        back_populates="actions"
    )


class BaseRegistryVersion(Base):
    """Shared fields for registry versions."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    version: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Version string, e.g., '1.0.0', 'tracecat_core@1.2.3'",
    )
    commit_sha: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Git commit SHA if applicable",
    )
    manifest: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        doc="Frozen action definitions",
    )
    tarball_uri: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="S3 URI to the compressed tarball venv for action execution",
    )


class RegistryVersion(OrganizationModel, BaseRegistryVersion):
    """An immutable versioned snapshot of a registry repository."""

    __tablename__ = "registry_version"
    __table_args__ = (UniqueConstraint("organization_id", "repository_id", "version"),)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("registry_repository.id", ondelete="CASCADE"),
        nullable=False,
    )

    repository: Mapped[RegistryRepository] = relationship(
        back_populates="versions",
        foreign_keys=[repository_id],
    )
    index_entries: Mapped[list[RegistryIndex]] = relationship(
        "RegistryIndex",
        back_populates="registry_version",
        cascade="all, delete",
        lazy="selectin",
    )


class PlatformRegistryVersion(PlatformModel, BaseRegistryVersion):
    """A platform-owned versioned snapshot of a registry repository."""

    __tablename__ = "platform_registry_version"
    __table_args__ = (
        UniqueConstraint("id"),
        UniqueConstraint("repository_id", "version"),
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("platform_registry_repository.id", ondelete="CASCADE"),
        nullable=False,
    )

    repository: Mapped[PlatformRegistryRepository] = relationship(
        back_populates="versions",
        foreign_keys=[repository_id],
    )
    index_entries: Mapped[list[PlatformRegistryIndex]] = relationship(
        "PlatformRegistryIndex",
        back_populates="registry_version",
        cascade="all, delete",
        lazy="selectin",
    )


class BaseRegistryIndex(Base):
    """Shared fields for registry indexes."""

    __abstract__ = True

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    namespace: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Action type: 'udf' or 'template'",
    )
    description: Mapped[str] = mapped_column(String, nullable=False)
    default_title: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Default title of the action"
    )
    display_group: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Presentation group of the action"
    )
    doc_url: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Link to documentation"
    )
    author: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Author of the action"
    )
    deprecated: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Deprecation message if deprecated"
    )
    secrets: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Secrets required by the action",
    )
    interface: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=True,
        doc="Action interface (expects/returns schema)",
    )
    options: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="Action options",
    )

    @property
    def action(self) -> str:
        return f"{self.namespace}.{self.name}"


class RegistryIndex(OrganizationModel, BaseRegistryIndex):
    """Index of actions from a RegistryVersion manifest for fast lookups."""

    __tablename__ = "registry_index"
    __table_args__ = (UniqueConstraint("registry_version_id", "namespace", "name"),)
    registry_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("registry_version.id", ondelete="CASCADE"),
        nullable=False,
    )

    registry_version: Mapped[RegistryVersion] = relationship(
        back_populates="index_entries"
    )


class PlatformRegistryIndex(PlatformModel, BaseRegistryIndex):
    """Platform index of actions from a registry manifest."""

    __tablename__ = "platform_registry_index"
    __table_args__ = (
        UniqueConstraint("id"),
        UniqueConstraint("registry_version_id", "namespace", "name"),
    )
    registry_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("platform_registry_version.id", ondelete="CASCADE"),
        nullable=False,
    )

    registry_version: Mapped[PlatformRegistryVersion] = relationship(
        back_populates="index_entries"
    )


class OrganizationSetting(OrganizationModel):
    """An organization setting."""

    __tablename__ = "organization_settings"
    __table_args__ = (UniqueConstraint("organization_id", "key"),)
    # Override to CASCADE - settings are meaningless without the org
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    key: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="A unique key that identifies the setting",
    )
    value: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    value_type: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="The data type of the setting value",
    )
    is_encrypted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        doc="Whether the setting is encrypted",
    )


class PlatformSetting(Base, TimestampMixin):
    """A platform-level setting (not scoped to any organization)."""

    __tablename__ = "platform_settings"
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String, unique=True, index=True)
    value: Mapped[bytes] = mapped_column(LargeBinary)
    value_type: Mapped[str] = mapped_column(String)
    is_encrypted: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )


class Table(WorkspaceModel):
    """Metadata for lookup tables."""

    __tablename__ = "tables"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name"),
        # Target of the composite key that keeps table triggers in the
        # table's workspace.
        UniqueConstraint("id", "workspace_id"),
        Index("ix_tables_workspace_folder", "workspace_id", "folder_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("table_folder.id", ondelete="SET NULL"),
        nullable=True,
        doc="Folder used only to organize the table; table names stay workspace-unique",
    )
    folder: Mapped[TableFolder | None] = relationship(back_populates="tables")
    audit_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        doc=(
            "The table's row history setting. Row writes record their changes "
            "in table_row_change only while this is on and the deployment-wide "
            "TRACECAT__TABLE_ROW_AUDIT_ENABLED switch is on too."
        ),
    )

    columns: Mapped[list[TableColumn]] = relationship(
        "TableColumn",
        back_populates="table",
        cascade="all, delete",
        lazy="selectin",
    )


class TableFolder(WorkspaceModel):
    """Folder for organizing workspace tables.

    Uses materialized path pattern for hierarchical structure.
    Path format: "/parent/child/" where each segment is the folder name.
    """

    __tablename__ = "table_folder"
    __table_args__ = (
        UniqueConstraint("path", "workspace_id", name="uq_table_folder_path_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(
        String, index=True, nullable=False, doc="Full materialized path: /parent/child/"
    )

    workspace: Mapped[Workspace] = relationship(back_populates="table_folders")
    tables: Mapped[list[Table]] = relationship("Table", back_populates="folder")


class TableColumn(TimestampMixin, Base):
    """Column definitions for tables."""

    __tablename__ = "table_column"
    __table_args__ = (UniqueConstraint("table_id", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        unique=True,
        index=True,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    type: Mapped[str] = mapped_column(
        String, nullable=False, doc="SQL type like 'TEXT', 'INTEGER', etc."
    )
    nullable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    default: Mapped[Any | None] = mapped_column(JSONB, nullable=True)

    options: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Relationship back to the table
    table: Mapped[Table] = relationship(
        "Table",
        back_populates="columns",
        lazy="selectin",
    )


class TableSchemaEvent(Base):
    """One change to a table's schema: the table itself or one of its columns.

    Written in the same transaction as the change. Rows are only ever
    inserted. ``table_id`` has no foreign key, so a deleted table keeps its
    history. Row values are never stored here.
    """

    __tablename__ = "table_schema_event"
    __table_args__ = (
        CheckConstraint(
            "type IN ("
            + ", ".join(f"'{event_type.value}'" for event_type in TableSchemaEventType)
            + ")",
            name="type",
        ),
        # Leads with workspace_id, so a workspace delete's cascade uses it.
        Index(
            "ix_table_schema_event_workspace_table_seq",
            "workspace_id",
            "table_id",
            "seq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="The table changed. No foreign key, so it outlives the table.",
    )
    type: Mapped[TableSchemaEventType] = mapped_column(String, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        doc="Definitions or old and new values; the shape depends on ``type``.",
    )
    change_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Who made the change and how. No foreign key, like case events.",
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    seq: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        nullable=False,
        doc=(
            "Write order. Events list by it, since two events can share a "
            "timestamp and a wall clock can step back."
        ),
    )


class CaseFields(TimestampMixin, Base):
    """A table of fields for a case."""

    __tablename__ = "case_field"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_case_field_workspace"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        unique=True,
        index=True,
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    schema: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)


class CaseTagLink(Base):
    """Link table for cases and case tags."""

    __tablename__ = "case_tag_link"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_tag.id", ondelete="CASCADE"),
        primary_key=True,
    )


class CaseTag(WorkspaceModel):
    """A tag for organizing and filtering cases."""

    __tablename__ = "case_tag"
    __table_args__ = (
        UniqueConstraint("name", "workspace_id", name="uq_case_tag_name_workspace"),
        UniqueConstraint("ref", "workspace_id", name="uq_case_tag_ref_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ref: Mapped[str] = mapped_column(String, nullable=False, index=True)
    color: Mapped[str | None] = mapped_column(String, nullable=True)

    workspace: Mapped[Workspace] = relationship(back_populates="case_tags")
    cases: Mapped[list[Case]] = relationship(
        "Case",
        back_populates="tags",
        secondary=CaseTagLink.__table__,
    )


class CaseTransferJob(WorkspaceModel):
    """One case export or import run; the bundle itself lives in object storage."""

    __tablename__ = "case_transfer_job"
    __table_args__ = (
        Index(
            "ix_case_transfer_job_workspace_kind_created",
            "workspace_id",
            "kind",
            "created_at",
            "id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    # Pydantic contracts validate these JSON documents at every read/write boundary.
    actor: Mapped[dict[str, JsonValue]] = mapped_column(JSONB, nullable=False)
    params: Mapped[dict[str, JsonValue]] = mapped_column(JSONB, nullable=False)
    progress: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB)
    result: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    artifact_key: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))


class CaseView(WorkspaceModel):
    """A saved, named case search with its sort order and visible columns.

    ``query`` holds validated ``CaseCriteria``. It may use values the server
    resolves on every run, such as relative date windows and ``"me"``.
    """

    __tablename__ = "case_view"
    __table_args__ = (
        Index("ix_case_view_workspace_visibility", "workspace_id", "visibility"),
        Index("ix_case_view_workspace_owner", "workspace_id", "owner_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        doc="The user who created the view. Deleting the user deletes their "
        "personal views and sets this to null on their shared ones.",
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    visibility: Mapped[CaseViewVisibility] = mapped_column(
        CASE_VIEW_VISIBILITY_ENUM, nullable=False
    )
    query: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    query_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        doc="Shape version of ``query``, for migrating stored queries on read.",
    )
    order_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sort: Mapped[str | None] = mapped_column(String(4), nullable=True)
    columns: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    layout: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        doc="A ``CaseListLayout`` value, or null to use the viewer's own layout.",
    )


class CaseViewPin(WorkspaceModel):
    """One user's choice to show a case view in their sidebar.

    A pin names either a saved view (``view_id``) or a built-in view
    (``builtin_view_id``), never both.
    """

    __tablename__ = "case_view_pin"
    __table_args__ = (
        UniqueConstraint("user_id", "view_id", name="uq_case_view_pin_user_view"),
        # Built-in IDs repeat across workspaces, so the workspace is part of
        # the key.
        UniqueConstraint(
            "workspace_id",
            "user_id",
            "builtin_view_id",
            name="uq_case_view_pin_user_builtin",
        ),
        CheckConstraint(
            "(view_id IS NULL) <> (builtin_view_id IS NULL)", name="one_target"
        ),
        Index("ix_case_view_pin_workspace_user", "workspace_id", "user_id"),
        # Deleting a view cascades to its pins; this keeps that lookup indexed.
        Index("ix_case_view_pin_view_id", "view_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    view_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("case_view.id", ondelete="CASCADE"), nullable=True
    )
    builtin_view_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class AgentSessionView(WorkspaceModel):
    """A saved, named search of agent sessions with its sort order and visible columns.

    ``query`` holds the validated view query. It may use values the server or
    UI resolves on every run, such as relative date windows and ``"me"``.
    """

    __tablename__ = "agent_session_view"
    __table_args__ = (
        Index(
            "ix_agent_session_view_workspace_visibility", "workspace_id", "visibility"
        ),
        Index("ix_agent_session_view_workspace_owner", "workspace_id", "owner_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        doc="The user who created the view. Deleting the user deletes their "
        "personal views and sets this to null on their shared ones.",
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    visibility: Mapped[str] = mapped_column(
        String(32), nullable=False, doc="A ``ViewVisibility`` value."
    )
    query: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    query_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        doc="Shape version of ``query``, for migrating stored queries on read.",
    )
    order_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sort: Mapped[str | None] = mapped_column(String(4), nullable=True)
    columns: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)


class AgentSessionViewPin(WorkspaceModel):
    """One user's choice to show a view of agent sessions in their sidebar.

    A pin names either a saved view (``view_id``) or a built-in view
    (``builtin_view_id``), never both.
    """

    __tablename__ = "agent_session_view_pin"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "view_id", name="uq_agent_session_view_pin_user_view"
        ),
        # Built-in IDs repeat across workspaces, so the workspace is part of
        # the key.
        UniqueConstraint(
            "workspace_id",
            "user_id",
            "builtin_view_id",
            name="uq_agent_session_view_pin_user_builtin",
        ),
        CheckConstraint(
            "(view_id IS NULL) <> (builtin_view_id IS NULL)", name="one_target"
        ),
        Index("ix_agent_session_view_pin_workspace_user", "workspace_id", "user_id"),
        # Deleting a view cascades to its pins; this keeps that lookup indexed.
        Index("ix_agent_session_view_pin_view_id", "view_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    view_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("agent_session_view.id", ondelete="CASCADE"), nullable=True
    )
    builtin_view_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class WorkflowRunView(WorkspaceModel):
    """A saved, named search of workflow runs with its sort order and visible columns.

    ``query`` holds the validated view query. It may use values the server or
    UI resolves on every run, such as relative date windows and ``"me"``.
    """

    __tablename__ = "workflow_run_view"
    __table_args__ = (
        Index(
            "ix_workflow_run_view_workspace_visibility", "workspace_id", "visibility"
        ),
        Index("ix_workflow_run_view_workspace_owner", "workspace_id", "owner_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        doc="The user who created the view. Deleting the user deletes their "
        "personal views and sets this to null on their shared ones.",
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    visibility: Mapped[str] = mapped_column(
        String(32), nullable=False, doc="A ``ViewVisibility`` value."
    )
    query: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    query_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        doc="Shape version of ``query``, for migrating stored queries on read.",
    )
    order_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sort: Mapped[str | None] = mapped_column(String(4), nullable=True)
    columns: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)


class WorkflowRunViewPin(WorkspaceModel):
    """One user's choice to show a view of workflow runs in their sidebar.

    A pin names either a saved view (``view_id``) or a built-in view
    (``builtin_view_id``), never both.
    """

    __tablename__ = "workflow_run_view_pin"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "view_id", name="uq_workflow_run_view_pin_user_view"
        ),
        # Built-in IDs repeat across workspaces, so the workspace is part of
        # the key.
        UniqueConstraint(
            "workspace_id",
            "user_id",
            "builtin_view_id",
            name="uq_workflow_run_view_pin_user_builtin",
        ),
        CheckConstraint(
            "(view_id IS NULL) <> (builtin_view_id IS NULL)", name="one_target"
        ),
        Index("ix_workflow_run_view_pin_workspace_user", "workspace_id", "user_id"),
        # Deleting a view cascades to its pins; this keeps that lookup indexed.
        Index("ix_workflow_run_view_pin_view_id", "view_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    view_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("workflow_run_view.id", ondelete="CASCADE"), nullable=True
    )
    builtin_view_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class NotificationSubscription(WorkspaceModel):
    """One user's subscription to, or mute of, one resource.

    ``resource_type`` + ``resource_id`` is a polymorphic reference with no
    foreign key, so rows outlive a deleted resource until the features that
    auto-subscribe users also remove them on delete. A ``muted`` row records
    an opt-out, so auto-join cannot subscribe the user again.
    """

    __tablename__ = "notification_subscription"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "resource_type",
            "resource_id",
            "user_id",
            name="uq_notification_subscription_resource_user",
        ),
        # Fan-out reads a resource's subscribers.
        Index(
            "ix_notification_subscription_subscribed",
            "workspace_id",
            "resource_type",
            "resource_id",
            postgresql_where=text("state = 'subscribed'"),
        ),
        # Deleting a user cascades to their rows.
        Index("ix_notification_subscription_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    resource_type: Mapped[NotificationResourceType] = mapped_column(
        NOTIFICATION_RESOURCE_TYPE_ENUM, nullable=False
    )
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    state: Mapped[SubscriptionState] = mapped_column(
        SUBSCRIPTION_STATE_ENUM, nullable=False
    )
    reason: Mapped[SubscriptionReason] = mapped_column(
        SUBSCRIPTION_REASON_ENUM, nullable=False
    )


class NotificationOutbox(Base):
    """One notification event waiting for fan-out.

    The producer writes the row in the transaction of its own change, so a
    notification exists exactly when the change committed. The dispatcher
    claims a row by moving ``next_attempt_at`` ahead (a lease), writes one
    ``notification`` row per recipient and deletes this row in one
    transaction. ``next_attempt_at`` NULL means the row stopped retrying and
    waits for inspection with its ``attempts`` and ``last_error``.
    """

    __tablename__ = "notification_outbox"
    __table_args__ = (
        # Ready rows, oldest first; parked rows (NULL) drop out.
        Index(
            "ix_notification_outbox_ready",
            "next_attempt_at",
            "id",
            postgresql_where=text("next_attempt_at IS NOT NULL"),
        ),
        # A workspace delete cascades to its rows.
        Index("ix_notification_outbox_workspace_id", "workspace_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(
        String(64), nullable=False, doc="Registered notification type key."
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    actor_type: Mapped[ChangeActorType] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    actor_via: Mapped[ChangeVia | None] = mapped_column(String(16), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=True
    )
    attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class Notification(WorkspaceModel):
    """One inbox item for one user.

    Holds a snapshot of the rendered text, so the inbox never joins another
    workspace table and reads across workspaces under a user-keyed RLS policy.
    Every copy of one event shares ``event_id``.
    """

    __tablename__ = "notification"
    __table_args__ = (
        UniqueConstraint("event_id", "user_id", name="uq_notification_event_user"),
        # The inbox list, newest first.
        Index(
            "ix_notification_user_created_at_id",
            "user_id",
            desc("created_at"),
            desc("id"),
        ),
        # The unread count.
        Index(
            "ix_notification_user_unread",
            "user_id",
            postgresql_where=text("read_at IS NULL AND archived_at IS NULL"),
        ),
        # A workspace delete cascades to its rows.
        Index("ix_notification_workspace_id", "workspace_id"),
    )

    # One row per recipient per event and no retention: 32 bits could run out.
    surrogate_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[NotificationResourceType | None] = mapped_column(
        NOTIFICATION_RESOURCE_TYPE_ENUM, nullable=True
    )
    resource_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    actor_type: Mapped[ChangeActorType] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    actor_via: Mapped[ChangeVia | None] = mapped_column(String(16), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="The sender's name at fan-out, so the inbox shows who sent it.",
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    link: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class NotificationPreference(OrganizationModel):
    """One user's on/off switch for one notification type.

    A missing row means the type's default. Preferences belong to the
    organization, so they apply in every workspace.
    """

    __tablename__ = "notification_preference"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "user_id",
            "type",
            name="uq_notification_preference_user_type",
        ),
        # Deleting a user cascades to their rows.
        Index("ix_notification_preference_user_id", "user_id"),
    )

    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(
        String(64), nullable=False, doc="Registered notification type key."
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)


class CaseDropdownDefinition(WorkspaceModel):
    """A workspace-scoped custom dropdown definition for cases."""

    __tablename__ = "case_dropdown_definition"
    __table_args__ = (
        UniqueConstraint(
            "ref",
            "workspace_id",
            name="uq_case_dropdown_definition_ref_workspace",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    ref: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    is_ordered: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        doc="Whether options have a meaningful order (enables sorting)",
    )
    icon_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, doc="Lucide icon name for display"
    )
    position: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, doc="Display order among dropdowns"
    )
    required_on_closure: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        doc="Whether this dropdown must have a value when closing/resolving a case",
    )

    workspace: Mapped[Workspace] = relationship(
        back_populates="case_dropdown_definitions"
    )
    options: Mapped[list[CaseDropdownOption]] = relationship(
        "CaseDropdownOption",
        back_populates="definition",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="CaseDropdownOption.position",
    )


class CaseDropdownOption(Base):
    """An option within a case dropdown definition."""

    __tablename__ = "case_dropdown_option"
    __table_args__ = (
        UniqueConstraint(
            "ref",
            "definition_id",
            name="uq_case_dropdown_option_ref_definition",
        ),
        Index(
            "ix_case_dropdown_option_definition_id_position",
            "definition_id",
            "position",
        ),
    )

    surrogate_id: Mapped[int] = mapped_column(
        Integer,
        Identity(),
        primary_key=True,
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    definition_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_dropdown_definition.id", ondelete="CASCADE"),
        nullable=False,
    )
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    ref: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    icon_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, doc="Lucide icon name"
    )
    color: Mapped[str | None] = mapped_column(
        String(50), nullable=True, doc="Display color"
    )
    position: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, doc="Display order within dropdown"
    )

    definition: Mapped[CaseDropdownDefinition] = relationship(back_populates="options")


class CaseDropdownValue(Base):
    """Per-case selected value for a custom dropdown (single-select)."""

    __tablename__ = "case_dropdown_value"
    __table_args__ = (
        UniqueConstraint(
            "case_id",
            "definition_id",
            name="uq_case_dropdown_value_case_definition",
        ),
    )

    surrogate_id: Mapped[int] = mapped_column(
        Integer,
        Identity(),
        primary_key=True,
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
    )
    definition_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_dropdown_definition.id", ondelete="CASCADE"),
        nullable=False,
    )
    option_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("case_dropdown_option.id", ondelete="SET NULL"),
        nullable=True,
    )

    case: Mapped[Case] = relationship(back_populates="dropdown_values")
    definition: Mapped[CaseDropdownDefinition] = relationship(lazy="selectin")
    option: Mapped[CaseDropdownOption | None] = relationship(lazy="selectin")


class CaseDurationDefinition(WorkspaceModel):
    """Workspace-defined case duration metric anchored on case events.

    Each side (start and end) has event columns (``<side>_event_type``,
    ``_timestamp_path``, ``_field_filters`` and ``_selection``) and a change
    anchor column (``<side>_anchor``, a versioned JSON document). An event
    anchor fills the event columns. A change anchor converted from an event
    anchor is stored in the document, next to that event anchor. A change
    anchor built as one is stored in the document, next to placeholder event
    columns that no event matches, so older app versions can read the row.
    Every side has an event type. See ``tracecat.cases.durations.storage``.
    """

    __tablename__ = "case_duration_definition"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "name",
            name="uq_case_duration_definition_workspace_name",
        ),
        # A side's change anchor document, when present, is a JSON object.
        CheckConstraint(
            "start_anchor IS NULL OR jsonb_typeof(start_anchor) = 'object'",
            name="start_anchor_stored",
        ),
        CheckConstraint(
            "end_anchor IS NULL OR jsonb_typeof(end_anchor) = 'object'",
            name="end_anchor_stored",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    start_event_type: Mapped[CaseEventType] = mapped_column(nullable=False)
    start_timestamp_path: Mapped[str] = mapped_column(
        String(255), default="created_at", nullable=False
    )
    start_field_filters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    start_selection: Mapped[CaseDurationAnchorSelection] = mapped_column(
        default=CaseDurationAnchorSelection.FIRST, nullable=False
    )
    end_event_type: Mapped[CaseEventType] = mapped_column(nullable=False)
    end_timestamp_path: Mapped[str] = mapped_column(
        String(255), default="created_at", nullable=False
    )
    end_field_filters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    end_selection: Mapped[CaseDurationAnchorSelection] = mapped_column(
        default=CaseDurationAnchorSelection.FIRST, nullable=False
    )
    # Change anchors match only cases with change-line history; the
    # background worker's backfill writes it for older cases' events.
    start_anchor: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        doc="The start's change anchor as a versioned document, if it is one.",
    )
    end_anchor: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        doc="The end's change anchor as a versioned document, if it is one.",
    )

    workspace: Mapped[Workspace] = relationship(
        back_populates="case_duration_definitions"
    )


class CaseDuration(WorkspaceModel):
    """Stored duration values for a case tied to a duration definition.

    No code reads or writes this table: durations are computed from case
    events when read. The table is kept only until a later contract migration
    drops it. Its foreign keys cascade on case and definition deletes in the
    database, so it needs no ORM relationships.
    """

    __tablename__ = "case_duration"
    __table_args__ = (
        UniqueConstraint(
            "case_id",
            "definition_id",
            name="uq_case_duration_case_definition",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
    )
    definition_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_duration_definition.id", ondelete="CASCADE"),
        nullable=False,
    )
    start_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("case_event.id", ondelete="SET NULL"),
        nullable=True,
    )
    end_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("case_event.id", ondelete="SET NULL"),
        nullable=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    duration: Mapped[timedelta | None] = mapped_column(Interval(), nullable=True)


class CaseTableRow(WorkspaceModel):
    """Link table rows to cases."""

    __tablename__ = "case_table_row"
    __table_args__ = (
        UniqueConstraint(
            "case_id", "table_id", "row_id", name="uq_case_table_row_link"
        ),
        Index("ix_case_table_row_case_id", "case_id"),
        Index("ix_case_table_row_table_id", "table_id"),
        Index("ix_case_table_row_row_id", "row_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
    )
    table_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    row_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)

    case: Mapped[Case] = relationship(
        "Case",
        back_populates="table_rows",
        lazy="selectin",
    )


class CaseTriageSettings(WorkspaceModel):
    """Per-workspace settings for agentic case triage. One row per workspace."""

    __tablename__ = "case_triage_settings"
    __table_args__ = (
        UniqueConstraint("workspace_id", name="uq_case_triage_settings_workspace"),
        CheckConstraint(
            "malicious_min_confidence_bps BETWEEN 5000 AND 10000",
            name="malicious_min_confidence_bps_range",
        ),
        CheckConstraint(
            "benign_min_confidence_bps BETWEEN 5000 AND 10000",
            name="benign_min_confidence_bps_range",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("agent_preset.id", ondelete="SET NULL"), nullable=True
    )
    """Preset that triages new cases. Triage is off while this is null."""
    require_payload: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    retriage_on_payload_change: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    search_past_cases: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    """Whether the agent may search the workspace's past triaged cases."""
    search_knowledge_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    """Whether the agent may search the workspace's knowledge entries."""
    auto_close_rules: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """``[{"verdict": ..., "min_confidence_bps": ...}]``; empty disables auto-close."""
    prompt_template: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Template of a run's opening message; null uses the default in code."""
    malicious_min_confidence_bps: Mapped[int] = mapped_column(
        Integer, nullable=False, default=9000, server_default=text("9000")
    )
    """A malicious pick at this confidence or higher is saved as
    ``true_positive``; below it, as ``suspicious``."""
    benign_min_confidence_bps: Mapped[int] = mapped_column(
        Integer, nullable=False, default=9000, server_default=text("9000")
    )
    """A benign pick at this confidence or higher is saved as ``benign``;
    below it, as ``unknown``."""
    needs_review_verdicts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: ["suspicious", "unknown"],
        server_default=text("""'["suspicious", "unknown"]'::jsonb"""),
    )
    """Saved verdicts an analyst must look at; never auto-closed."""


class CaseTriage(WorkspaceModel):
    """Triage state and the agent's verdict for one case. One row per case."""

    __tablename__ = "case_triage"
    __table_args__ = (
        UniqueConstraint("case_id", name="uq_case_triage_case"),
        CheckConstraint(
            "p_malicious_bps IS NULL OR p_malicious_bps BETWEEN 0 AND 10000",
            name="p_malicious_bps_range",
        ),
        CheckConstraint(
            "confidence_bps IS NULL OR confidence_bps BETWEEN 0 AND 10000",
            name="confidence_bps_range",
        ),
        Index("ix_case_triage_workspace_status", "workspace_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("case.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    run_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("agent_preset.id", ondelete="SET NULL"), nullable=True
    )
    agent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("agent_session.id", ondelete="SET NULL"), nullable=True
    )
    """Agent session of the latest run."""
    answer_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("agent_session.id", ondelete="SET NULL"), nullable=True
    )
    """Agent session of the run whose final answer the verdict came from."""
    triage_verdict: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """Case verdict the last accepted final answer was saved as, from the
    agent's pick and the workspace's cut-offs at the time; ``case.verdict``
    may differ after an analyst override. Null until a run gives a valid
    answer."""
    triage_class: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """The agent's own pick in that answer: ``malicious`` or ``benign``.
    Accuracy is scored on this, so a cut-off never changes it."""
    needs_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    """Whether the saved verdict was in the workspace's needs-review set when
    the run ended. Later settings changes do not rewrite it."""
    verdict_mapping: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    """The settings the saved verdict was mapped with:
    ``{"malicious_min_confidence_bps", "benign_min_confidence_bps",
    "needs_review_verdicts"}``."""
    closed_outside_auto_close: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    """The case was closed or resolved while the answer's run was in flight,
    not by a person directly and not by an auto-close rule."""
    p_malicious_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The agent's probability that the case is malicious, in basis points."""
    confidence_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Probability the triage verdict is right: ``p_malicious_bps``, or its
    complement for a benign verdict."""
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    """The agent's short summary of what it found."""
    recommended_actions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """``[{"title": ..., "rationale": ...}]``: next steps the agent suggests.
    Text only; nothing runs them."""
    injection_signals: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """Prompt-injection patterns seen in the case context or a tool result
    of the run the answer comes from; empty when none fired."""
    entities: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """``[{"type", "value", "role", "source", "tool_call_id", "part", "path"}]``:
    the hosts, users, indicators and so on involved, each with where the
    value was read from."""
    verdict_supported: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    """Whether a cited call that read an outside system backs the verdict."""
    case_writes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    """What triage last wrote to the case's description, severity and
    priority, so a later run replaces its own text but never a person's."""
    reopened: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    """A later run found the case malicious after triage had closed it as
    benign, and it was opened again."""
    correction_turns: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    """Times the latest run was sent back to correct its final answer."""
    answer_rejected: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    """The latest run failed because its final answer was missing or invalid."""
    auto_closed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    """When the latest agent run started; every run overwrites it."""
    completed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    first_started_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    """When the first agent run started. Set once."""
    first_verdict_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    """When the first final answer was accepted. Set once."""


class CaseTriageToolCall(WorkspaceModel):
    """One tool call the triage agent made, stored as it happened.

    Written by the trusted MCP server around the call itself, for any tool,
    with no model involvement. ``arguments`` and ``result`` are untrusted
    data: they are shown to analysts and never put back into a model prompt
    unescaped.
    """

    __tablename__ = "case_triage_tool_call"
    __table_args__ = (
        UniqueConstraint(
            "agent_session_id", "seq", name="uq_case_triage_tool_call_session_seq"
        ),
        Index("ix_case_triage_tool_call_case", "workspace_id", "case_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("case.id", ondelete="CASCADE"), nullable=False
    )
    agent_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("agent_session.id", ondelete="CASCADE"), nullable=False
    )
    """The run the call belongs to."""
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    """Order of the call within its run, from 1, by when it started. The
    agent cites a call by this number."""
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    """Canonical name: a registry action (``tools.x.y``), an internal tool
    (``internal.x.y``) or a user MCP tool (``mcp__server__tool``)."""
    arguments: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    arguments_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    result: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    """The capped result: any JSON value, or a string for text."""
    result_columns: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """Column names of a table result in the order the tool returned them;
    a stored JSON object does not keep its key order."""
    result_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    result_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    result_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Rows of a table result, else characters of the result as returned."""
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    injection_signals: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """Prompt-injection patterns seen in the call's result."""
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    subagent_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """The harness's id of the subagent that made the call; null for the
    run's own calls."""
    subagent_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    parent_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """``seq`` of the call that started the subagent, once that call has
    finished and named it."""


class KnowledgeEntry(WorkspaceModel):
    """Something the workspace knows that helps judge an alert or request.

    A fact about the environment or a recurring pattern, read by agents as a
    lead to verify. Built-in entries come from the content pack and are
    read-only.
    """

    __tablename__ = "knowledge_entry"
    __table_args__ = (
        UniqueConstraint("workspace_id", "slug", name="uq_knowledge_entry_slug"),
        Index("ix_knowledge_entry_search_tsv", "search_tsv", postgresql_using="gin"),
        # Entity values alone, so a search is one indexed overlap test.
        Index(
            "ix_knowledge_entry_entity_values",
            text("(jsonb_path_query_array(entities, '$[*].value'::jsonpath))"),
            postgresql_using="gin",
        ),
        Index(
            "ix_knowledge_entry_classification",
            "classification",
            postgresql_using="gin",
            postgresql_ops={"classification": "jsonb_path_ops"},
        ),
        # Parent ATT&CK techniques, so a parent ID finds its sub-techniques.
        Index(
            "ix_knowledge_entry_attack_parents",
            text(
                "(regexp_replace(coalesce(classification -> 'attack', '[]'::jsonb)"
                "::text, '\\.\\d{3}', '', 'g')::jsonb)"
            ),
            postgresql_using="gin",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    slug: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    """Markdown."""
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    signal: Mapped[str] = mapped_column(String(32), nullable=False)
    entities: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """``{type, value}`` objects in canonical form; see ``knowledge.entities``."""
    alternatives: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """Other explanations to rule out."""
    classification: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    """Framework IDs by framework: ``attack``, ``d3fend``, ``cve``."""
    log_source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    level: Mapped[str | None] = mapped_column(String(32), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", server_default=text("'active'")
    )
    reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Attribution for entries derived from external rules (for example SigmaHQ)."""
    icon: Mapped[str | None] = mapped_column(String(255), nullable=True)
    icon_color: Mapped[str | None] = mapped_column(String(7), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    search_tsv = Column(
        TSVECTOR,
        Computed(
            "to_tsvector('pg_catalog.simple', "
            "coalesce(title, '') || ' ' || coalesce(body, '')) || "
            "jsonb_to_tsvector('pg_catalog.simple', alternatives, '[\"string\"]')",
            persisted=True,
        ),
    )


class CaseHypothesis(WorkspaceModel):
    """One hypothesis about a case: the agent's, or one an analyst asked about."""

    __tablename__ = "case_hypothesis"
    __table_args__ = (
        Index("ix_case_hypothesis_case", "workspace_id", "case_id", "created_at"),
        Index(
            "ix_case_hypothesis_knowledge_entry", "workspace_id", "knowledge_entry_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("case.id", ondelete="CASCADE"), nullable=False
    )
    agent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("agent_session.id", ondelete="SET NULL"), nullable=True
    )
    """The run whose final answer wrote or last answered it."""
    position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    """Order in the final answer."""
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False, default="")
    """An analyst's own wording of what would be true; empty for the agent's."""
    explanation: Mapped[str] = mapped_column(Text, nullable=False, default="")
    """The agent's one-line reason for the status."""
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    mitre_tactic: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mitre_technique: Mapped[str | None] = mapped_column(String(16), nullable=True)
    knowledge_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("knowledge_entry.id", ondelete="SET NULL"), nullable=True
    )
    """Optional knowledge entry this hypothesis follows."""
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    """The analyst who wrote it; null for agent hypotheses."""

    tool_calls: Mapped[list[CaseHypothesisToolCall]] = relationship(
        "CaseHypothesisToolCall",
        back_populates="hypothesis",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="CaseHypothesisToolCall.position",
    )


class CaseHypothesisToolCall(WorkspaceModel):
    """A tool call the agent's final answer cites for or against a hypothesis.

    The display hints are the model's; every one was checked against the
    stored call before it was saved.
    """

    __tablename__ = "case_hypothesis_tool_call"
    __table_args__ = (
        UniqueConstraint(
            "hypothesis_id", "tool_call_id", name="uq_case_hypothesis_tool_call"
        ),
        Index("ix_case_hypothesis_tool_call_tool_call", "tool_call_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    hypothesis_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("case_hypothesis.id", ondelete="CASCADE"), nullable=False
    )
    tool_call_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("case_triage_tool_call.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    stance: Mapped[str] = mapped_column(String(32), nullable=False)
    input_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    """Path into the call's stored arguments of its query or input."""
    input_label: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """Short name for that input, such as ``KQL`` or ``IOC``."""
    result_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    question: Mapped[str] = mapped_column(
        String(200), nullable=False, default="", server_default=""
    )
    """What the call was run to find out, written by the agent with its
    final answer, after the call, not before it."""
    highlights: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    """Paths into the call's stored result of the rows or fields that mattered."""

    hypothesis: Mapped[CaseHypothesis] = relationship(
        "CaseHypothesis", back_populates="tool_calls"
    )


class CaseSearchWord(Base):
    """A word seen in a workspace's case text, for typo-tolerant search.

    Written only by the trg_case_search_words trigger. Rows are insert-only and
    may repeat a word; there is no unique constraint so concurrent case writes
    never wait on each other. Like the case search indexes, its indexes are
    owned by revision e4fd31674ae9 because one needs pg_trgm.
    """

    __tablename__ = "case_search_word"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    word: Mapped[str] = mapped_column(Text, nullable=False)


class Case(WorkspaceModel):
    """A case represents an incident or issue that needs to be tracked and resolved."""

    __tablename__ = "case"
    __mapper_args__ = {
        "exclude_properties": [
            "summary_tsv",
            "description_tsv",
            "summary_words",
            "description_words",
            "summary_lexemes",
            "description_lexemes",
        ]
    }
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "case_number",
            name="uq_case_workspace_case_number",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index("ix_case_cursor_pagination", "workspace_id", "created_at", "id"),
        Index(
            "ix_case_workspace_updated_at_id",
            "workspace_id",
            desc("updated_at"),
            desc("id"),
        ),
        Index(
            "ix_case_workspace_status_updated_at_id",
            "workspace_id",
            "status",
            desc("updated_at"),
            desc("id"),
        ),
        Index(
            "ix_case_workspace_status_created_at_id",
            "workspace_id",
            "status",
            desc("created_at"),
            desc("id"),
        ),
        # Target of the agent resource bindings' same-workspace foreign key.
        UniqueConstraint("id", "workspace_id"),
        # Leads with parent_id so it also serves the ON DELETE SET NULL lookup
        # when a parent case is deleted.
        Index(
            "ix_case_parent_id",
            "parent_id",
            "created_at",
            "id",
            postgresql_where=text("parent_id IS NOT NULL"),
        ),
        CheckConstraint(
            "parent_id IS NULL OR parent_id <> id",
            name="parent_not_self",
        ),
        # Serves undoing an import, which deletes the cases one job created.
        Index(
            "ix_case_import_job_id",
            "import_job_id",
            postgresql_where=text("import_job_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_number: Mapped[int] = mapped_column(
        Integer,
        server_default=FetchedValue(),
        nullable=False,
        doc="Workspace-scoped case number for human-readable IDs like CASE-1234",
    )
    summary: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(String(5000), nullable=False)
    # Search vectors are maintained by the trg_case_search_vectors trigger and
    # read only by search SQL. They are table columns, not mapped attributes
    # (see __mapper_args__), so loading or serializing a Case never fetches them
    # and ORM writes never name them: the trigger is their only writer.
    summary_tsv = Column(TSVECTOR, nullable=True)
    description_tsv = Column(TSVECTOR, nullable=True)
    # Distinct lowercase words for typo search, maintained the same way by the
    # trg_case_search_words trigger.
    summary_words = Column(ARRAY(Text), nullable=True)
    description_words = Column(ARRAY(Text), nullable=True)
    # Position-free words of a field over the search byte budget, maintained by
    # the trg_case_search_words_oversized trigger (revision 67d28dfaff15).
    summary_lexemes = Column(TSVECTOR, nullable=True)
    description_lexemes = Column(TSVECTOR, nullable=True)
    priority: Mapped[CasePriority] = mapped_column(
        CASE_PRIORITY_ENUM,
        nullable=False,
    )
    severity: Mapped[CaseSeverity] = mapped_column(
        CASE_SEVERITY_ENUM,
        nullable=False,
    )
    status: Mapped[CaseStatus] = mapped_column(
        CASE_STATUS_ENUM,
        default=CaseStatus.NEW,
        nullable=False,
    )
    verdict: Mapped[CaseVerdict | None] = mapped_column(
        CASE_VERDICT_ENUM,
        nullable=True,
        doc="OCSF incident verdict; null until a verdict is set.",
    )
    payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Additional data payload for the case",
    )
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        doc="The ID of the user who is assigned to the case.",
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        # use_alter: the referenced unique index on case.id is created after
        # CREATE TABLE, so the self-referential FK must be added afterwards.
        ForeignKey("case.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
        doc="Parent case ID when this case is grouped as a sub-case.",
    )
    import_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Import job that created the case. Null for cases created here.",
    )
    source_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="ID the case had in the instance it was exported from.",
    )
    comments: Mapped[list[CaseComment]] = relationship(
        "CaseComment",
        back_populates="case",
        cascade="all, delete",
    )
    # A case's events outlive it: there is no foreign key, and deleting a case
    # neither deletes nor detaches them.
    events: Mapped[list[CaseEvent]] = relationship(
        "CaseEvent",
        back_populates="case",
        primaryjoin="Case.id == foreign(CaseEvent.case_id)",
        passive_deletes="all",
    )
    versions: Mapped[list[CaseVersion]] = relationship(
        "CaseVersion",
        back_populates="case",
        cascade="all, delete-orphan",
        lazy="raise",
        passive_deletes=True,
    )
    attachments: Mapped[list[CaseAttachment]] = relationship(
        "CaseAttachment",
        back_populates="case",
        cascade="all, delete",
    )
    table_rows: Mapped[list[CaseTableRow]] = relationship(
        "CaseTableRow",
        back_populates="case",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    assignee: Mapped[User | None] = relationship(
        "User",
        back_populates="assigned_cases",
        lazy="selectin",
    )
    workspace: Mapped[Workspace] = relationship("Workspace", back_populates="cases")
    tags: Mapped[list[CaseTag]] = relationship(
        "CaseTag",
        secondary=CaseTagLink.__table__,
        back_populates="cases",
        lazy="selectin",
    )
    tasks: Mapped[list[CaseTask]] = relationship(
        "CaseTask",
        back_populates="case",
        cascade="all, delete",
    )
    dropdown_values: Mapped[list[CaseDropdownValue]] = relationship(
        "CaseDropdownValue",
        back_populates="case",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    @property
    def short_id(self) -> str:
        return f"CASE-{self.case_number:04d}"


class CaseVersion(WorkspaceModel):
    """Immutable snapshot of one versioned case text field."""

    __tablename__ = "case_version"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "case_id",
            "field",
            "version",
            name="uq_case_version_workspace_case_field_version",
        ),
        CheckConstraint("version > 0", name="version_positive"),
        Index(
            "ix_case_version_case_timeline",
            "workspace_id",
            "case_id",
            "created_at",
            "surrogate_id",
        ),
        Index(
            "ix_case_version_case_field_timeline",
            "workspace_id",
            "case_id",
            "field",
            "created_at",
            "surrogate_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    field: Mapped[CaseVersionField] = mapped_column(
        CASE_VERSION_FIELD_ENUM,
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    case: Mapped[Case] = relationship("Case", back_populates="versions")


class CaseComment(WorkspaceModel):
    """A comment on a case."""

    __tablename__ = "case_comment"
    __table_args__ = (
        UniqueConstraint("case_id", "id"),
        ForeignKeyConstraint(
            ["case_id", "parent_id"],
            ["case_comment.case_id", "case_comment.id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "parent_id IS NULL OR parent_id <> id",
            name="case_comment_parent_not_self",
        ),
        Index(
            "ix_case_comment_case_id_created_at_surrogate_id",
            "case_id",
            "created_at",
            "surrogate_id",
        ),
        Index(
            "ix_case_comment_case_id_parent_id_created_at_surrogate_id",
            "case_id",
            "parent_id",
            "created_at",
            "surrogate_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    content: Mapped[str] = mapped_column(String(25000), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="The ID of the user who made the comment. If null, the comment is system generated.",
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Workflow ID snapshot captured when the comment was created.",
    )
    workflow_title: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Workflow title snapshot captured when the comment was created.",
    )
    workflow_alias: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Workflow alias snapshot captured when the comment was created.",
    )
    workflow_action_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Registry action the comment ran instead of a workflow, if any.",
    )
    workflow_wf_exec_id: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Workflow execution ID started from this comment, if any.",
    )
    workflow_status: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        doc="Fallback workflow status for workflow-backed comments.",
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="The ID of the parent comment. If null, the comment is a top-level comment.",
    )
    last_edited_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="Timestamp for soft deletion when a thread starter still has replies.",
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
    )

    case: Mapped[Case] = relationship("Case", back_populates="comments")

    @hybrid_property
    def is_deleted(self) -> bool:
        """Check if comment is soft deleted."""
        return self.deleted_at is not None


class CaseCommentMention(WorkspaceModel):
    """A parsed @mention target extracted from a case comment.

    Immutable event-record semantics: rows are written once at comment
    creation time and never mutated by comment edits.
    """

    __tablename__ = "case_comment_mention"
    __table_args__ = (UniqueConstraint("comment_id", "target_type", "target_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    comment_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_comment.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    target_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        doc='Polymorphic target kind: "agent" (an agent preset) or "user".',
    )
    target_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="Polymorphic target identifier; no FK since target_type varies.",
    )
    label: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="Display label snapshot captured at write time.",
    )


class CaseCommentAgentInvocation(WorkspaceModel):
    """Lifecycle record for an agent invoked from a case-comment mention."""

    __tablename__ = "case_comment_agent_invocation"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    mention_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_comment_mention.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        doc="Mention that triggered this invocation.",
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="Agent session created for this invocation.",
    )
    reply_comment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("case_comment.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="Case comment containing the agent's final reply.",
    )
    preset_name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        doc="Agent preset name captured when the invocation was created.",
    )
    preset_slug: Mapped[str] = mapped_column(
        String(160),
        nullable=False,
        doc="Agent preset slug captured when the invocation was created.",
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default=CaseCommentAgentInvocationStatus.PENDING.value,
        nullable=False,
        index=True,
    )
    error: Mapped[CaseCommentAgentInvocationError | None] = mapped_column(
        JSONB,
        nullable=True,
    )


class CaseEvent(WorkspaceModel):
    """A activity record for a case.

    Uses a tagged union pattern where the 'type' field indicates the kind of activity,
    and the 'data' field contains variant-specific information for that activity type.
    """

    __tablename__ = "case_event"
    __table_args__ = (
        Index(
            "ix_case_event_anchor_lookup",
            "workspace_id",
            "case_id",
            "type",
            "created_at",
            "surrogate_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    type: Mapped[CaseEventType] = mapped_column(nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="Variant-specific data for this event type",
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="The ID of the user who made the event. If null, the event is system generated.",
    )
    change_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc=(
            "The change set (who, on whose behalf, through what) this event "
            "belongs to. Null for events recorded before change sets existed. "
            "No foreign key, so writing an event costs no extra index lookup."
        ),
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc=(
            "The case. No foreign key: a deleted case's events are kept, ending "
            "with its case deleted event."
        ),
    )

    case: Mapped[Case | None] = relationship(
        "Case",
        back_populates="events",
        primaryjoin="Case.id == foreign(CaseEvent.case_id)",
    )


class CaseResponseExecution(WorkspaceModel):
    """A response execution's case association and reconciliation cursor."""

    __tablename__ = "case_response_execution"
    __table_args__ = (
        UniqueConstraint("workspace_id", "execution_id"),
        Index(
            "ix_case_response_execution_due",
            "next_check_at",
            "surrogate_id",
            postgresql_where=text("next_check_at IS NOT NULL"),
        ),
    )

    execution_id: Mapped[str] = mapped_column(String, nullable=False)
    case_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    next_check_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))


class CaseEventChange(Base):
    """One field a case event changed, with its value before and after.

    Written in the same flush as its event and never updated, so a case can be
    rebuilt from its lines at any point in time, even after it is deleted.
    There are no foreign keys to the case, event or change set, so a write
    costs no extra lookups and lines outlive what they describe.

    Field keys:

    - ``status``, ``priority``, ``severity``, ``verdict``, ``assignee``,
      ``summary``, ``description``, ``payload``, ``parent``: fixed fields.
    - ``case``: the whole case (a snapshot), new on create and old on delete.
      Creating a case also writes, with ``old`` null, a line per fixed field
      above that the creator gave a value (not ``status``, ``payload`` or
      ``parent``, nor one that is null, empty or ``unknown``) and per custom
      field the creator passed, so a later change to one supersedes it.
    - ``field:<ref>``: a custom field.
    - ``dropdown:<definition_id>``: a dropdown's option ID. Keyed by ID, not
      ref, so the key survives a rename of the definition.
    - ``tag:<tag_id>``: whether the tag is on the case (true or false). Keyed
      by ID, not ref, so the key survives a rename of the tag.
    - ``sub_case:<case_id>``: whether that case is a sub-case of this one.
    - ``comment:<comment_id>``: the comment's text; null before it is created
      and after it is deleted.
    - ``attachment:<attachment_id>``: the file's name, type and size.
    - ``row:<table_id>:<row_id>``: whether the table row is linked.
    - ``task:<task_id>``: the whole task, new on create and old on delete.
    - ``task:<task_id>:<attr>``: one task attribute (``status``, ``priority``,
      ``assignee``, ``workflow``, ``title``, ``description``,
      ``response_action_id`` or ``default_trigger_values``).
    - ``duration:<duration_id>``: a stored duration record edited by hand.
      Historical: written by versions that stored durations, no longer
      written.

    Values larger than 64 KB are stored as a truncation stub (see
    ``tracecat.change_sets.values.cap_value``).
    """

    __tablename__ = "case_event_change"
    __table_args__ = (
        Index(
            "ix_case_event_change_case_field_created",
            "case_id",
            "field_key",
            "created_at",
        ),
        # One field across a workspace's cases, e.g. every change to a
        # custom field or a dropdown.
        Index(
            "ix_case_event_change_workspace_field_created",
            "workspace_id",
            "field_key",
            "created_at",
        ),
        Index(
            "ix_case_event_change_created_at_brin",
            "created_at",
            postgresql_using="brin",
        ),
        # Whether an event has lines, for the change line backfill.
        Index("ix_case_event_change_case_event", "case_id", "event_id"),
        # Overrides, newest first: only override lines.
        Index(
            "ix_case_event_change_override",
            "workspace_id",
            "created_at",
            postgresql_where=text("is_override"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    case_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID, nullable=False, doc="The case event that made this change."
    )
    change_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="The change set (who and how) of the event."
    )
    field_key: Mapped[str] = mapped_column(Text, nullable=False)
    old_value: Mapped[Any] = mapped_column(
        JSONB(none_as_null=True), nullable=True, doc="Null when there was no value."
    )
    new_value: Mapped[Any] = mapped_column(
        JSONB(none_as_null=True), nullable=True, doc="Null when there is no value."
    )
    supersedes_change_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc=(
            "For a person's direct change, the line it replaced: the latest "
            "line of the same case and field from another change set. Null "
            "for automated changes, for the ``case`` key, and when the field "
            "had no earlier line. No foreign key."
        ),
    )
    is_override: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        doc=(
            "Whether the line it supersedes is automated (an agent's, or made "
            "via a workflow), which makes this line an override. Set when the "
            "line is written."
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.statement_timestamp(),
        nullable=False,
        doc=(
            "Start of the statement that wrote the line, so a field's lines "
            "order correctly even within one transaction."
        ),
    )


class ChangeSet(WorkspaceModel):
    """The receipt for the changes one transaction made: who made them and why.

    Each change line (a case event, a table row change, a table schema event
    or a workflow event) points at one change set. Rows are only ever inserted, never
    updated.
    """

    __tablename__ = "change_set"
    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('user', 'agent', 'service_account', 'system')",
            name="actor_type",
        ),
        CheckConstraint("via IN ('workflow', 'mcp')", name="via"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    actor_type: Mapped[ChangeActorType] = mapped_column(
        String,
        nullable=False,
        doc="Who made the changes: user, agent, service_account or system.",
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc=(
            "The actor's ID: user, agent session or service account. Null for "
            "system and for agents with no Tracecat session (MCP clients). No "
            "foreign key, so it outlives a deleted session or account."
        ),
    )
    on_behalf_of_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="For an agent, the person whose authority it acted under, if any.",
    )
    via: Mapped[ChangeVia | None] = mapped_column(
        String,
        nullable=True,
        doc="How the actor made the changes: workflow, mcp, or null for directly.",
    )
    wf_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Workflow whose action made the changes, for changes made via a workflow.",
    )
    wf_exec_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc=(
            "Execution of the run behind the changes: the run that made them via "
            "a workflow, or the run that started an agent's session."
        ),
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Agent preset of that session when the change was made.",
    )
    agent_preset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Agent preset version of that session when the change was made.",
    )
    tool_call_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="The agent's tool call that made the change, if known.",
    )
    trigger_chain: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID),
        nullable=False,
        default=list,
        server_default="{}",
        doc="IDs of the triggers that led to the change, oldest first.",
    )


class TableRowChange(Base):
    """One change to one workspace table row: an insert, an update or a delete.

    Written by the same statement as the row write, so a line commits or rolls
    back with its row. ``new`` holds the whole visible row for an insert,
    ``old`` the whole visible row for a delete, and both hold only the changed
    columns for an update. A value whose JSON is over 64 KB is stored as
    ``{"truncated": true, "sha256": ..., "bytes": ...}``.

    Partitioned by month on ``created_at``: the migration creates the first
    partitions and a daily background job adds and drops them. The only
    foreign key is to the workspace, so deleting a workspace deletes its
    history; the history outlives its row and its table until retention drops
    it.
    """

    __tablename__ = "table_row_change"
    __table_args__ = (
        CheckConstraint(
            "operation IN ('insert', 'update', 'delete')", name="operation"
        ),
        # A row's history, newest first. Leads with the workspace for its
        # foreign key's cascade.
        Index(
            "ix_table_row_change_row",
            "workspace_id",
            "table_id",
            "row_id",
            "created_at",
        ),
        Index(
            "ix_table_row_change_created_at_brin",
            "created_at",
            postgresql_using="brin",
        ),
        # Overrides, newest first: only override lines.
        Index(
            "ix_table_row_change_override",
            "workspace_id",
            "created_at",
            postgresql_where=text("is_override"),
        ),
        {"postgresql_partition_by": "RANGE (created_at)"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, primary_key=True, server_default=text("gen_random_uuid()")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        primary_key=True,
        server_default=func.now(),
        doc=(
            "When the line was written, after the write took its row locks, so "
            "a write that waited for another on the same row is later than it."
        ),
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    table_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    row_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    operation: Mapped[RowChangeOperation] = mapped_column(String, nullable=False)
    old: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    new: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    change_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="The change set naming who made the change."
    )
    supersedes_change_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc=(
            "For a person's direct change, the line it replaced. Each column "
            "the change touched has a latest earlier line from another change "
            "set that touched it; this is the most recent automated one of "
            "those, else the most recent. Null for automated changes, and "
            "when there was no such line. No foreign key."
        ),
    )
    is_override: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        doc=(
            "Whether the line it supersedes is automated (an agent's, or made "
            "via a workflow), which makes this line an override. Set when the "
            "line is written."
        ),
    )


class WorkflowEvent(Base):
    """One thing someone did to a workflow: created, updated, published or
    deleted it, or viewed one of its runs.

    Written in the same transaction as the change, with its change set. Rows
    are only ever inserted. ``workflow_id`` has no foreign key, so a deleted
    workflow keeps its history. Runs are read from Temporal, not stored here.
    """

    __tablename__ = "workflow_event"
    __table_args__ = (
        # Leads with workspace_id, so a workspace delete's cascade uses it.
        Index(
            "ix_workflow_event_workspace_workflow_created_at_seq",
            "workspace_id",
            "workflow_id",
            "created_at",
            "seq",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="The workflow. No foreign key, so it outlives the workflow.",
    )
    type: Mapped[WorkflowEventType] = mapped_column(String, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        doc="What happened; the shape depends on ``type``.",
    )
    change_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc=(
            "The ``change_set.id`` of the transaction that wrote this event: "
            "who did it, on whose behalf, and through what. No foreign key, "
            "like case events."
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    seq: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        nullable=False,
        doc="Write order: the tiebreak between events with one timestamp.",
    )


class CaseTriggerOutbox(WorkspaceModel):
    """A committed case event that still has to start its case-triggered runs.

    Rows are written in the case transaction and deleted by the background
    worker's case trigger dispatcher once Temporal has accepted every start.
    """

    __tablename__ = "case_trigger_outbox"
    __table_args__ = (
        # The previous dispatch order; kept for the previous app version during
        # rollout and dropped in a later release.
        Index("ix_case_trigger_outbox_dispatch_order", "updated_at", "surrogate_id"),
        # The dispatcher takes each workspace's least recently attempted rows
        # in turn.
        Index(
            "ix_case_trigger_outbox_workspace_dispatch_order",
            "workspace_id",
            "updated_at",
            "surrogate_id",
            # Lets the retry-delay check read the index alone.
            postgresql_include=["created_at"],
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case_event.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    extras: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Fields for an explicitly selected comment workflow or the writer's trigger chain, if any",
    )


class ResponseAction(WorkspaceModel):
    """A workflow or registry action that case tasks and comment commands may run."""

    __tablename__ = "response_action"
    __table_args__ = (
        UniqueConstraint("workspace_id", "workflow_id"),
        UniqueConstraint("workspace_id", "action_name"),
        UniqueConstraint("workspace_id", "ref"),
        CheckConstraint(
            "(kind = 'workflow' AND workflow_id IS NOT NULL AND action_name IS NULL)"
            " OR (kind = 'action' AND action_name IS NOT NULL AND workflow_id IS NULL)"
            " OR (kind = 'agent' AND agent_preset_id IS NOT NULL"
            " AND workflow_id IS NULL AND action_name IS NULL)",
            name="kind_target",
        ),
        CheckConstraint(
            "num_nonnulls(revert_workflow_id, revert_action_name,"
            " revert_agent_preset_id) <= 1",
            name="revert_target",
        ),
        CheckConstraint(
            "num_nonnulls(check_workflow_id, check_action_name,"
            " check_agent_preset_id) <= 1",
            name="check_target",
        ),
        # An agent target has a prompt, and nothing else does
        CheckConstraint(
            "(agent_preset_id IS NULL) = (prompt IS NULL)", name="agent_prompt"
        ),
        CheckConstraint(
            "(revert_agent_preset_id IS NULL) = (revert_prompt IS NULL)",
            name="revert_agent_prompt",
        ),
        CheckConstraint(
            "(check_agent_preset_id IS NULL) = (check_prompt IS NULL)",
            name="check_agent_prompt",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    ref: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        # Names a row written by an app version from before refs
        server_default=text("('ra_' || replace(gen_random_uuid()::text, '-', ''))"),
        doc="Slug that callers name it by.",
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    action_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id"),
        nullable=True,
        index=True,
        doc="The agent that runs it, when it is an agent.",
    )
    prompt: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="What the agent is asked to do; may hold TRIGGER expressions.",
    )
    title: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Display title. Defaults to the action's registry title when added.",
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    icon: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Custom icon of a workflow: `lucide:<name>` or `logo:<icon key>`.",
    )
    icon_color: Mapped[str | None] = mapped_column(
        String(7), nullable=True, doc="Hex color of a lucide custom icon."
    )
    args: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Default arguments for an action; may hold TRIGGER expressions.",
    )
    classification: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
        doc=(
            "Security framework IDs it maps to, a sorted list per framework, "
            'such as {"defend": ["D3-NI"]}.'
        ),
    )

    revert_workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="The workflow that undoes a run of this one, when it is a workflow.",
    )
    revert_action_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="The registry action that undoes a run of this one, when it is an action.",
    )
    revert_args: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True, doc="Arguments that workflow or action is called with."
    )
    revert_agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id"),
        nullable=True,
        index=True,
        doc="The agent that undoes a run of this one, when it is an agent.",
    )
    revert_prompt: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="What that agent is asked to do.",
    )
    check_workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="The workflow that checks a run of this one before it starts, when it is a workflow.",
    )
    check_action_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="The registry action that checks a run of this one before it starts, when it is an action.",
    )
    check_args: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True, doc="Arguments that workflow or action is called with."
    )
    check_agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id"),
        nullable=True,
        index=True,
        doc="The agent that checks a run of this one before it starts, when it is an agent.",
    )
    check_prompt: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="What that agent is asked to do.",
    )

    workflow: Mapped[Workflow | None] = relationship(
        "Workflow", lazy="selectin", foreign_keys=[workflow_id]
    )


class ResponseActionRevert(WorkspaceModel):
    """One attempt to revert a run of a response action.

    Unique on the reverted run and attempt, so only one attempt starts at a
    time. The highest attempt is the run's current revert.
    """

    __tablename__ = "response_action_revert"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "wf_exec_id",
            "run_id",
            "attempt",
            name="uq_response_action_revert_run_attempt",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    wf_exec_id: Mapped[str] = mapped_column(
        String, nullable=False, doc="The run that is reverted."
    )
    run_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Its Temporal run ID. A reset gives the run a new one.",
    )
    attempt: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        doc="1 for the first revert of the run, then one more per retry.",
    )
    revert_wf_exec_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        index=True,
        doc="The run that reverts it. Null until that run has started.",
    )


class ResponseActionCheck(WorkspaceModel):
    """A run that checks a run of a response action."""

    __tablename__ = "response_action_check"
    __table_args__ = (UniqueConstraint("workspace_id", "wf_exec_id"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    wf_exec_id: Mapped[str] = mapped_column(
        String, nullable=False, doc="The check run."
    )


class CaseTask(WorkspaceModel):
    __tablename__ = "case_task"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    priority: Mapped[CasePriority] = mapped_column(
        CASE_PRIORITY_ENUM,
        default=CasePriority.UNKNOWN,
        nullable=False,
        doc="Task priority level",
    )
    status: Mapped[CaseTaskStatus] = mapped_column(
        CASE_TASK_STATUS_ENUM,
        default=CaseTaskStatus.TODO,
        nullable=False,
    )
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workflow.id", ondelete="SET NULL"),
        nullable=True,
    )
    response_action_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("response_action.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    default_trigger_values: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="The default trigger values for the task.",
    )

    case: Mapped[Case] = relationship("Case", back_populates="tasks")
    assignee: Mapped[User | None] = relationship("User", lazy="selectin")
    workflow: Mapped[Workflow | None] = relationship("Workflow", lazy="selectin")
    response_action: Mapped[ResponseAction | None] = relationship(
        "ResponseAction", lazy="selectin"
    )


class Interaction(WorkspaceModel):
    """Database model for storing workflow interaction state.

    This table stores the state of interactions within workflows, allowing us
    to query them without relying on Temporal's event replay.
    """

    __tablename__ = "interaction"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    wf_exec_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    action_ref: Mapped[str] = mapped_column(String, nullable=False)
    action_type: Mapped[str] = mapped_column(String, nullable=False)
    type: Mapped[InteractionType] = mapped_column(nullable=False)
    status: Mapped[InteractionStatus] = mapped_column(
        INTERACTION_STATUS_ENUM,
        default=InteractionStatus.PENDING,
        nullable=False,
        index=True,
    )
    request_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Data sent for the interaction",
    )
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Data received from the interaction",
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(),
        nullable=True,
        doc="Timestamp for when the interaction expires",
    )
    actor: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="ID of the user/actor who responded",
    )


class Approval(WorkspaceModel):
    """Database model for storing agent tool approval state."""

    __tablename__ = "approval"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "session_id",
            "tool_call_id",
            name="uq_approval_workspace_session_tool",
        ),
        Index(
            "ix_approval_agent_preset_id",
            "agent_preset_id",
            postgresql_where=text("agent_preset_id IS NOT NULL"),
        ),
        # Same-workspace preset only; deleting it nulls the preset, not the workspace.
        ForeignKeyConstraint(
            ["agent_preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            name="fk_approval_agent_preset_id_agent_preset",
            ondelete="SET NULL (agent_preset_id)",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
        doc="Unique approval identifier",
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="Agent session identifier (FK to agent_session.id)",
    )
    tool_call_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Identifier of the deferred tool call",
    )
    tool_name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Name of the tool requiring approval",
    )
    tool_call_args: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool call arguments captured at approval request time",
    )
    status: Mapped[ApprovalStatus] = mapped_column(
        APPROVAL_STATUS_ENUM,
        default=ApprovalStatus.PENDING,
        nullable=False,
        index=True,
    )
    reason: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Optional reason for approval decision",
    )
    decision: Mapped[PersistedApprovalDecision | None] = mapped_column(
        JSONB,
        nullable=True,
        doc=(
            "Deferred tool result decision (approved/denied with override args or rejection reason)"
        ),
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id"),
        nullable=True,
        doc="User who approved this request",
    )
    approved_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Preset the paused run was configured from; its approvers decide",
    )


class AgentCustomProvider(OrganizationModel):
    """Organization-scoped custom LLM provider configuration."""

    __tablename__ = "agent_custom_provider"
    __table_args__ = (UniqueConstraint("organization_id", "id"),)

    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    passthrough: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    encrypted_config: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    api_key_header: Mapped[str | None] = mapped_column(String(120), nullable=True)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    catalog_rows: Mapped[list[AgentCatalog]] = relationship(
        "AgentCatalog",
        back_populates="custom_provider",
        cascade="all, delete-orphan",
        foreign_keys="[AgentCatalog.organization_id, AgentCatalog.custom_provider_id]",
    )


class AgentCatalog(Base, TimestampMixin):
    """Normalized agent catalog entries."""

    __tablename__ = "agent_catalog"
    __table_args__ = (
        CheckConstraint(
            "custom_provider_id IS NULL OR organization_id IS NOT NULL",
            name="custom_provider_requires_org",
        ),
        CheckConstraint(
            "organization_id IS NOT NULL OR (matched_model_id IS NULL AND match_source IS NULL)",
            name="platform_no_match",
        ),
        CheckConstraint(
            "(matched_model_id IS NULL AND match_source IS DISTINCT FROM 'auto') "
            "OR (matched_model_id IS NOT NULL AND length(btrim(matched_model_id)) > 0 AND match_source IS NOT NULL)",
            name="match_state_valid",
        ),
        ForeignKeyConstraint(
            ["organization_id", "custom_provider_id"],
            ["agent_custom_provider.organization_id", "agent_custom_provider.id"],
            name="fk_agent_catalog_org_custom_provider",
            ondelete="CASCADE",
        ),
        Index(
            "ix_agent_catalog_organization_id_custom_provider_id",
            "organization_id",
            "custom_provider_id",
        ),
        Index(
            "uq_agent_catalog_custom_provider_model_provider_model_name",
            "organization_id",
            "custom_provider_id",
            "model_provider",
            "model_name",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[OrganizationID | None] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    custom_provider_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    model_provider: Mapped[str] = mapped_column(String(120), nullable=False)
    model_name: Mapped[str] = mapped_column(String(500), nullable=False)
    model_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    matched_model_id: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Stored bundled models.dev match key (stable provider|base|id or lab/model)",
    )
    match_source: Mapped[CatalogMatchSource | None] = mapped_column(
        String(16),
        nullable=True,
        doc="Provenance of matched_model_id: 'auto', 'user' (NULL matched_model_id = explicit no price), or NULL",
    )
    encrypted_config: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    custom_provider: Mapped[AgentCustomProvider | None] = relationship(
        "AgentCustomProvider",
        back_populates="catalog_rows",
        foreign_keys=[organization_id, custom_provider_id],
    )
    model_access: Mapped[list[AgentModelAccess]] = relationship(
        "AgentModelAccess",
        back_populates="catalog",
        cascade="all, delete-orphan",
    )


class AgentUsageEvent(Base):
    """One measured unit of agent usage: today, one completed LLM call.

    Immutable; each writer inserts one row per call. Partitioned by month on
    ``created_at``: the migration creates the first partitions and a daily
    background job adds and drops them. The only foreign key is to the
    organization, so deleting it deletes its usage. Session, run, user, preset
    and catalog identifiers are copied at write time with no foreign key, so
    the history outlives their deletes until retention drops it. The insert
    also adds the call to its session's ``agent_session_usage`` totals.
    """

    __tablename__ = "agent_usage_event"
    __table_args__ = (
        # Org-wide time series; leads with the organization for its cascade.
        Index(
            "ix_agent_usage_event_organization_id_created_at",
            "organization_id",
            "created_at",
        ),
        {"postgresql_partition_by": "RANGE (created_at)"},
    )

    seq: Mapped[int] = mapped_column(
        BigInteger,
        Identity(always=True),
        primary_key=True,
        doc="Write order; a stable key for paging the ledger.",
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), primary_key=True, server_default=func.now()
    )
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(UUID, nullable=False)
    session_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="The agent run (turn) that made the call."
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="Author of the prompt the call answered."
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="Preset of the agent, root or subagent, that called."
    )
    agent_preset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True
    )
    entity_type: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Surface the session belongs to."
    )
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    model_provider: Mapped[str] = mapped_column(String, nullable=False)
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    catalog_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    service_id: Mapped[str] = mapped_column(
        String(64), nullable=False, doc="The internal service that recorded the call."
    )
    input_tokens: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        doc="Input tokens billed at the input rate, excluding cache reads and writes",
    )
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cache_write_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 10),
        nullable=True,
        doc=(
            "Null without a catalog row (no catalog_id, missing, or not visible to "
            "the org) or when the row lacks input and output rates."
        ),
    )


class AgentSessionUsage(Base):
    """A session's running LLM usage totals, updated with each ledger row while the
    session exists.

    They include rows that retention later drops. Deleted with the session.
    """

    __tablename__ = "agent_session_usage"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            ondelete="CASCADE",
        ),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, nullable=False, doc="Copied from the session for RLS."
    )
    input_tokens: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        server_default="0",
        doc="Input tokens billed at the input rate, excluding cache reads and writes",
    )
    output_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    cache_read_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 10),
        nullable=True,
        doc="Sum of the session's priced calls; null until a call is priced.",
    )


class AgentModelAccess(OrganizationModel):
    """Organization- and workspace-scoped access to catalog models."""

    __tablename__ = "agent_model_access"
    __table_args__ = (
        Index("ix_agent_model_access_workspace_id", "workspace_id"),
        Index("ix_agent_model_access_catalog_id", "catalog_id"),
        Index(
            "uq_agent_model_access_organization_workspace_catalog",
            "organization_id",
            "workspace_id",
            "catalog_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        nullable=False,
    )
    workspace_id: Mapped[WorkspaceID | None] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=True,
    )
    catalog_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_catalog.id", ondelete="CASCADE"),
        nullable=False,
    )
    catalog: Mapped[AgentCatalog] = relationship(
        "AgentCatalog",
        back_populates="model_access",
    )


class AgentProviderKey(TimestampMixin, Base):
    """A named organization credential set for one LLM provider."""

    __tablename__ = "agent_provider_key"
    __table_args__ = (
        UniqueConstraint("organization_id", "provider", "name"),
        # Target of the binding's composite key, which pins its org and provider.
        UniqueConstraint("organization_id", "id", "provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    auth_method: Mapped[ProviderKeyAuthMethod] = mapped_column(
        String(32),
        default=ProviderKeyAuthMethod.API_KEY,
        server_default=ProviderKeyAuthMethod.API_KEY.value,
        nullable=False,
    )
    encrypted_keys: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class AgentProviderKeyBinding(TimestampMixin, Base):
    """Binds a provider key to a workspace, or to one agent preset in it.

    A binding without a key blocks the organization's default credentials for
    its provider and target.
    """

    __tablename__ = "agent_provider_key_binding"
    __table_args__ = (
        # No cascade: deleting a key first turns its bindings into blocks.
        ForeignKeyConstraint(
            ["organization_id", "key_id", "provider"],
            [
                "agent_provider_key.organization_id",
                "agent_provider_key.id",
                "agent_provider_key.provider",
            ],
            name="fk_agent_provider_key_binding_key",
        ),
        # A binding never targets another workspace's preset.
        ForeignKeyConstraint(
            ["preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            name="fk_agent_provider_key_binding_preset",
            ondelete="CASCADE",
        ),
        Index(
            "uq_agent_provider_key_binding_preset_id_provider",
            "preset_id",
            "provider",
            unique=True,
            postgresql_where=text("preset_id IS NOT NULL"),
        ),
        Index(
            "uq_agent_provider_key_binding_workspace_id_provider",
            "workspace_id",
            "provider",
            unique=True,
            postgresql_where=text("preset_id IS NULL"),
        ),
        Index("ix_agent_provider_key_binding_key_id", "key_id"),
        Index("ix_agent_provider_key_binding_workspace_id", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[OrganizationID] = mapped_column(UUID, nullable=False)
    # None blocks the organization's default credentials for the provider.
    key_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    # Copied from the key so the database can allow one binding per provider per target.
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    # Set for a preset binding; the workspace is then the preset's.
    preset_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), nullable=False
    )


class AgentSession(WorkspaceModel):
    """Generic agent session/thread entity (harness-agnostic).

    Represents an agent execution session that can be backed by different harnesses
    (pydantic_ai, claude_code, etc.). This is the primary entity for all agent
    interactions - both chat UI and workflow-initiated.

    Replaces the legacy Chat model for new conversations.
    """

    __tablename__ = "agent_session"
    __table_args__ = (
        # Composite FK target for enterprise tables: a link never crosses workspaces.
        UniqueConstraint("id", "workspace_id"),
        Index(
            "ix_agent_session_root_workspace_created_at_id",
            "workspace_id",
            desc("created_at"),
            desc("id"),
            postgresql_where=text(
                "spawned_by_session_id IS NULL AND forked_from_session_id IS NULL"
            ),
        ),
        Index(
            "ix_agent_session_root_workspace_updated_at_id",
            "workspace_id",
            desc("updated_at"),
            desc("id"),
            postgresql_where=text(
                "spawned_by_session_id IS NULL AND forked_from_session_id IS NULL"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        unique=True,
        index=True,
        doc="Session identifier (matches RunAgentArgs.session_id)",
    )
    title: Mapped[str] = mapped_column(
        String(200),
        default="New Chat",
        nullable=False,
        doc="Human-readable title for the session",
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
        doc="User who created this session (nullable for workflow-initiated sessions)",
    )
    entity_type: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="The entity type this session is associated with (case, agent_preset, workflow, etc.)",
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="The ID of the associated entity",
    )
    channel_context: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="External channel metadata used for session resolution and routing",
    )
    tools: Mapped[list[str] | None] = mapped_column(
        JSONB,
        default=None,
        nullable=True,
        doc="The tools available to the agent for this session",
    )
    mcp_integrations: Mapped[list[str] | None] = mapped_column(
        JSONB,
        default=None,
        nullable=True,
        doc="MCP integration IDs attached to this session",
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id", ondelete="SET NULL"),
        nullable=True,
        doc="Agent preset used for this session (if any)",
    )
    agent_preset_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset_version.id", ondelete="SET NULL"),
        nullable=True,
        doc="Pinned agent preset version used for this session (if any)",
    )
    agents_binding: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Normalized subagent bindings for this session",
    )
    # Stable dispatcher identity, independent of the execution harness.
    backend_id: Mapped[str] = mapped_column(
        String(50), nullable=False, default="oss", server_default="oss"
    )
    # Agent harness fields
    harness_type: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
        doc="Agent harness type: 'pydantic_ai', 'claude_code', or None for legacy",
    )
    # Claude SDK session tracking (for resume)
    sdk_session_id: Mapped[str | None] = mapped_column(
        String(120),
        nullable=True,
        doc="Claude SDK internal session ID (for JSONL file naming on resume)",
    )
    # Current workflow run tracking (for approval continuation)
    curr_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        index=True,
        doc="Current workflow run ID - used to construct workflow handle for approvals",
    )
    # Stream position tracking (for resuming from last event)
    last_stream_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        doc="Last processed Redis stream ID - used to resume streaming from correct position",
    )
    # Per-turn stream pivot (UUID we mint at turn start, names the Redis stream).
    # Distinct id-space from last_stream_id (a Redis entry id, position-in-stream).
    # Null = no live turn. Used as the per-turn Redis key suffix and to cross-check
    # that a reconnecting client's cursor belongs to the current turn.
    active_stream_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        index=True,
        doc="Per-turn stream id - Redis key suffix for the active turn's stream",
    )
    # Set together by direct dispatch only: the run it reserved and the
    # database-clock commit time of that reservation. Recovery may tombstone
    # curr_run_id only while it still equals reserved_run_id.
    reserved_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="Run reserved by direct dispatch - the only kind recovery may tombstone",
    )
    reserved_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="When reserved_run_id was reserved - recovery waits out its start deadline",
    )
    # Temporal workflow_run_id recorded when create_session_activity claims
    # ownership of the active turn. Fences clear_turn_pointers when
    # claim_run_id is set so a late finalizer from a closed execution cannot
    # clear a newer execution's claim on the same curr_run_id token.
    turn_claim_run_id: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="Temporal workflow_run_id that atomically claimed the active turn",
    )
    # Terminal error summary for the most recent run
    last_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="Terminal error summary for the most recent run (cleared on next turn)",
    )
    work_dir_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc=(
            "Current durable agent work-dir snapshot pointer. Stores blob bucket/key, "
            "archive hash, state hash, sizes, and entry counts for hydrating the "
            "latest filesystem state."
        ),
    )
    artifacts: Mapped[list[dict[str, Any]]] = mapped_column(
        MutableList.as_mutable(JSONB),
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
        doc="Durable artifact panel projection for artifact-capable sessions",
    )
    trigger_chain: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID),
        nullable=False,
        default=list,
        server_default="{}",
        doc=(
            "IDs of the triggers that led to this session, oldest first "
            "(tracecat.triggers.chain). Set at creation and replaced when a "
            "triggered run's turn is admitted; empty when none did."
        ),
    )
    source_wf_exec_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc=(
            "Execution ID of the workflow run whose agent action last started "
            "a turn on this session; null when no workflow run did."
        ),
    )
    # Legacy fork source. Dual-written until the compatibility window closes.
    parent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
        index=True,
        doc="Legacy session whose history this session inherited",
    )
    spawned_by_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
        index=True,
        doc="Session that spawned this child agent",
    )
    forked_from_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="SET NULL", use_alter=True),
        nullable=True,
        index=True,
        doc="Session whose history this session inherited",
    )
    forked_from_history_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        doc="Last source history row included when the fork was created",
    )
    forked_from_sdk_session_id: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Native source identity captured at fork creation",
    )
    imported_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="Set when the session came from a case import. Such a session is read-only.",
    )

    # Relationships
    creator: Mapped[User | None] = relationship("User")
    parent_session: Mapped[AgentSession | None] = relationship(
        "AgentSession",
        remote_side=[id],
        foreign_keys=[parent_session_id],
    )
    spawned_by_session: Mapped[AgentSession | None] = relationship(
        "AgentSession", remote_side=[id], foreign_keys=[spawned_by_session_id]
    )
    forked_from_session: Mapped[AgentSession | None] = relationship(
        "AgentSession", remote_side=[id], foreign_keys=[forked_from_session_id]
    )
    history: Mapped[list[AgentSessionHistory]] = relationship(
        "AgentSessionHistory",
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="AgentSessionHistory.surrogate_id",
    )


class CaseAgentSessionInteraction(WorkspaceModel):
    """Durable association between a case and an Inbox-facing agent session."""

    # Inherited created_at/updated_at are the first-seen/last-seen timestamps.
    __tablename__ = "case_agent_session_interaction"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "case_id",
            "agent_session_id",
            "operation",
            name="uq_case_agent_session_interaction_ws_case_session_operation",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    agent_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation: Mapped[CaseAgentSessionInteractionOperation] = mapped_column(
        String,
        nullable=False,
    )

    case: Mapped[Case] = relationship("Case", lazy="raise")
    agent_session: Mapped[AgentSession] = relationship(
        "AgentSession",
        lazy="raise",
    )


class AgentPeerGroup(WorkspaceModel):
    """An explicit group of root agent sessions that may message each other."""

    __tablename__ = "agent_peer_group"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name"),
        # Composite FK target: a membership never crosses workspaces.
        UniqueConstraint("id", "workspace_id"),
        CheckConstraint("max_hops >= 2", name="max_hops_min"),
        CheckConstraint("max_turns >= 1", name="max_turns_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, unique=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    max_hops: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Hop count at which a peer message chain is refused in the budget window",
    )
    max_turns: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Most peer messages the group may deliver in the budget window",
    )


class AgentPeerGroupMember(TimestampMixin, Base):
    """A root session's membership in a peer group; one group per session."""

    __tablename__ = "agent_peer_group_member"
    __table_args__ = (
        ForeignKeyConstraint(
            ["group_id", "workspace_id"],
            ["agent_peer_group.id", "agent_peer_group.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            ondelete="CASCADE",
        ),
        Index("ix_agent_peer_group_member_group_created", "group_id", "created_at"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    group_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


class AgentPeerMessage(Base):
    """One peer message a group delivered; the ledger its budgets count."""

    __tablename__ = "agent_peer_message"
    __table_args__ = (
        ForeignKeyConstraint(
            ["group_id", "workspace_id"],
            ["agent_peer_group.id", "agent_peer_group.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["from_session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["to_session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("hop_count >= 1", name="hop_count_positive"),
        Index("ix_agent_peer_message_group_created", "group_id", "created_at"),
        Index("ix_agent_peer_message_to_created", "to_session_id", "created_at"),
        Index("ix_agent_peer_message_from_session_id", "from_session_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    group_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    from_session_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    to_session_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    hop_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class AgentSessionHistory(WorkspaceModel):
    """Harness-agnostic history storage for agent sessions.

    Each row represents one message in the session. Ordered by created_at.
    """

    __tablename__ = "agent_session_history"
    __table_args__ = (
        # Serves post-checkpoint tail scans (surrogate_id > $last) and max(surrogate_id).
        Index(
            "ix_agent_session_history_session_id_surrogate_id",
            "session_id",
            "surrogate_id",
        ),
        # Serves the ON DELETE SET NULL lookup when a user is deleted.
        Index(
            "ix_agent_session_history_author_id",
            "author_id",
            postgresql_where=text("author_id IS NOT NULL"),
        ),
        # Serves the agent runtime's checkpoint read (newest index row per
        # session) and older-checkpoint cleanup on write.
        Index(
            "ix_agent_session_history_checkpoint",
            "session_id",
            desc("surrogate_id"),
            postgresql_where=text("content ? 'v' AND content->>'t' = 'index'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    content: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        doc="Harness-specific message content",
    )
    raw_session_line: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
        doc="Exact JSONL bytes retained when content requires a JSONB-safe projection",
    )
    kind: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="internal",
        index=True,
        doc="Message kind for filtering (chat-message, internal). Default to internal - only user/assistant messages explicitly marked visible.",
    )
    curr_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        index=True,
        doc="Workflow run that produced this row; used to hide active-turn rows mid-stream",
    )
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        doc="Tracecat user who sent this user prompt; null for every other row",
    )
    origin: Mapped[UserMessageOrigin | None] = mapped_column(
        String(32),
        nullable=True,
        doc="UserMessageOrigin of this user prompt; null for every other row",
    )

    session: Mapped[AgentSession] = relationship(
        "AgentSession",
        back_populates="history",
    )


_COMMAND_TYPES_SQL = ", ".join(f"'{value}'" for value in CommandType)
_COMMAND_STATES_SQL = ", ".join(f"'{value}'" for value in CommandState)


class AgentSessionCommand(TimestampMixin, Base):
    """Commands admitted for an agent session tree, in delivery order.

    The table is the source of truth for commands a backend delivers to a running
    session. ``seq`` orders delivery within the root session, and
    ``request_id`` makes admission idempotent per root.
    """

    __tablename__ = "agent_session_command"
    __table_args__ = (
        UniqueConstraint("root_session_id", "request_id"),
        UniqueConstraint("root_session_id", "seq"),
        CheckConstraint(f"type IN ({_COMMAND_TYPES_SQL})", name="type"),
        CheckConstraint(f"state IN ({_COMMAND_STATES_SQL})", name="state"),
        CheckConstraint("payload ->> 'type' = type", name="payload_type"),
        Index(
            "ix_agent_session_command_active",
            "root_session_id",
            "seq",
            postgresql_where=text("state IN ('queued', 'accepted', 'applied')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    root_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_session.id", ondelete="CASCADE"),
        nullable=False,
        doc="Root of the session tree the command belongs to",
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="Conversation the command targets: the root or a child session",
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        doc="Copied from the root session for RLS and scoping",
    )
    request_id: Mapped[str] = mapped_column(
        Text, nullable=False, doc="Idempotency key, unique per root session"
    )
    seq: Mapped[int] = mapped_column(
        BigInteger, nullable=False, doc="Delivery order within the root session"
    )
    type: Mapped[str] = mapped_column(Text, nullable=False)
    turn_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="Turn the command belongs to; null while queued"
    )
    generation: Mapped[uuid.UUID | None] = mapped_column(
        UUID, nullable=True, doc="Turn generation; null while queued"
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, doc="Backend-defined command payload"
    )
    payload_hash: Mapped[str] = mapped_column(
        Text, nullable=False, doc="Digest of the payload, compared on re-admission"
    )
    state: Mapped[str] = mapped_column(Text, nullable=False)
    receipt: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True, doc="Backend-defined outcome of the command"
    )


class AgentChannelToken(WorkspaceModel):
    """Token-backed external channel configuration for an agent preset."""

    __tablename__ = "agent_channel_token"
    __table_args__ = (
        Index(
            "ix_agent_channel_token_workspace_id_channel_type",
            "workspace_id",
            "channel_type",
        ),
        Index(
            "ix_agent_channel_token_agent_preset_id_channel_type_active",
            "agent_preset_id",
            "channel_type",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    agent_preset_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        doc="External channel type, e.g. slack",
    )
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=False,
        doc="Channel-specific configuration payload",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
        nullable=False,
        doc="Whether this token is active and can receive events",
    )


class AgentChannelBot(TimestampMixin, Base):
    """One installed provider app (a Slack bot), targeting one agent preset.

    A platform-owned app is installed once per provider tenant; its preset is the default
    agent, and `AgentChannelRoute` rows pick another agent per channel.
    """

    __tablename__ = "agent_channel_bot"
    __table_args__ = (
        # One install per app and tenant, so a platform app's tenant has one workspace.
        UniqueConstraint(
            "provider",
            "provider_tenant_id",
            "provider_app_id",
            name="uq_agent_channel_bot_provider_tenant_app",
        ),
        # Target of the thread link's composite key: a link never crosses workspaces.
        UniqueConstraint("id", "workspace_id"),
        CheckConstraint("provider IN ('slack')", name="provider"),
        CheckConstraint(
            "status IN ('active', 'paused', 'disconnected', 'needs_reconnect')",
            name="status",
        ),
        CheckConstraint("transport IN ('http', 'socket')", name="transport"),
        CheckConstraint("app_owner IN ('workspace', 'platform')", name="app_owner"),
        CheckConstraint(
            "channel_access_policy IN ('linked_only', 'linked_approvals', 'open')",
            name="channel_access_policy",
        ),
        Index(
            "ix_agent_channel_bot_token_refresh_due_at",
            "token_refresh_due_at",
            postgresql_where=text("token_refresh_due_at IS NOT NULL"),
        ),
        # A bot never targets another workspace's preset.
        ForeignKeyConstraint(
            ["agent_preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    agent_preset_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False, index=True)
    provider: Mapped[Literal["slack"]] = mapped_column(String, nullable=False)
    status: Mapped[Literal["active", "paused", "disconnected", "needs_reconnect"]] = (
        mapped_column(String, nullable=False, server_default="active")
    )
    transport: Mapped[Literal["http", "socket"]] = mapped_column(
        String,
        nullable=False,
        server_default="http",
        doc="How events arrive; set at install from the deployment's ingress mode",
    )
    app_owner: Mapped[Literal["workspace", "platform"]] = mapped_column(
        String,
        nullable=False,
        server_default="workspace",
        doc="The workspace's own app, or the deployment's app shared by every tenant",
    )
    provider_tenant_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Install team; null until installed",
    )
    provider_enterprise_id: Mapped[str | None] = mapped_column(String, nullable=True)
    provider_app_id: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="Inbound events from another app are rejected"
    )
    provider_bot_user_id: Mapped[str | None] = mapped_column(
        String, nullable=True, doc="The bot's own user, so its posts are dropped"
    )
    granted_scopes: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, server_default="{}"
    )
    manifest_version: Mapped[int] = mapped_column(Integer, nullable=False)
    encrypted_credentials: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, doc="DB-encrypted provider credentials document"
    )
    token_refresh_due_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="Earliest due refresh of a rotating token; null when none rotates",
    )
    channel_access_policy: Mapped[ChannelAccessPolicy] = mapped_column(
        String(32),
        default=ChannelAccessPolicy.LINKED_APPROVALS,
        server_default=ChannelAccessPolicy.LINKED_APPROVALS.value,
        nullable=False,
        doc="Who may act through this bot's channels, for every agent it serves",
    )


class AgentChannelRoute(TimestampMixin, Base):
    """The agent that starts new threads in one channel of a bot; elsewhere the bot's preset."""

    __tablename__ = "agent_channel_route"
    __table_args__ = (
        ForeignKeyConstraint(
            ["bot_id", "workspace_id"],
            ["agent_channel_bot.id", "agent_channel_bot.workspace_id"],
            ondelete="CASCADE",
        ),
        # A route never targets another workspace's preset.
        ForeignKeyConstraint(
            ["agent_preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            ondelete="CASCADE",
        ),
    )

    bot_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    provider_channel_id: Mapped[str] = mapped_column(
        String, primary_key=True, doc="The provider's id for the channel"
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    agent_preset_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False, index=True)


class AgentChannelUser(TimestampMixin, Base):
    """A provider user linked to a Tracecat user: identity evidence, never authority."""

    __tablename__ = "agent_channel_user"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "provider",
            "provider_tenant_id",
            "provider_user_id",
            name="uq_agent_channel_user_org_provider_identity",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[OrganizationID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_tenant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Display only; authority never reads it.
    provider_email: Mapped[str | None] = mapped_column(String(320), nullable=True)


class AgentSessionThread(TimestampMixin, Base):
    """A session's link to one provider thread; one session per thread per bot."""

    __tablename__ = "agent_session_thread"
    __table_args__ = (
        UniqueConstraint("bot_id", "provider_thread_id"),
        ForeignKeyConstraint(
            ["bot_id", "workspace_id"],
            ["agent_channel_bot.id", "agent_channel_bot.workspace_id"],
            ondelete="CASCADE",
        ),
        # Deferred so a link can claim its thread before its session is inserted.
        ForeignKeyConstraint(
            ["session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    provider_thread_id: Mapped[dict[str, JsonValue]] = mapped_column(
        JSONB, nullable=False, doc="The provider's ids naming the thread"
    )
    sync_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    last_seen_ts: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="The provider ts of the thread's last message delivered to the session",
    )


class AgentFolder(WorkspaceModel):
    """Folder for organizing agent presets.

    Uses materialized path pattern for hierarchical structure.
    Path format: "/parent/child/" where each segment is the folder name.
    Root folders have path "/foldername/".
    """

    __tablename__ = "agent_folder"
    __table_args__ = (
        UniqueConstraint("path", "workspace_id", name="uq_agent_folder_path_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(
        String,
        index=True,
        nullable=False,
        doc="Full materialized path: /parent/child/",
    )

    workspace: Mapped[Workspace] = relationship(back_populates="agent_folders")
    presets: Mapped[list[AgentPreset]] = relationship(
        "AgentPreset",
        back_populates="folder",
    )


class AgentTagLink(Base):
    """Link table for agent presets and agent tags."""

    __tablename__ = "agent_tag_link"
    __table_args__ = (PrimaryKeyConstraint("tag_id", "preset_id"),)

    tag_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_tag.id", ondelete="CASCADE"),
        nullable=False,
    )
    preset_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id", ondelete="CASCADE"),
        nullable=False,
    )


class SkillFolder(WorkspaceModel):
    """Folder for organizing workspace skills."""

    __tablename__ = "skill_folder"
    __table_args__ = (
        UniqueConstraint("path", "workspace_id", name="uq_skill_folder_path_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(
        String, index=True, nullable=False, doc="Full materialized path: /parent/child/"
    )

    workspace: Mapped[Workspace] = relationship(back_populates="skill_folders")
    skills: Mapped[list[Skill]] = relationship(
        "Skill",
        back_populates="folder",
    )


class SkillTagLink(Base):
    """Link table for workspace skills and skill tags."""

    __tablename__ = "skill_tag_link"
    __table_args__ = (PrimaryKeyConstraint("tag_id", "skill_id"),)

    tag_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_tag.id", ondelete="CASCADE"),
        nullable=False,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill.id", ondelete="CASCADE"),
        nullable=False,
    )


class AgentPreset(SoftDeleteMixin, WorkspaceModel):
    """Database model for storing reusable agent preset configurations."""

    __tablename__ = "agent_preset"
    __table_args__ = (
        Index(
            "uq_agent_preset_workspace_slug_active",
            "workspace_id",
            "slug",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_agent_preset_workspace_folder", "workspace_id", "folder_id"),
        # Target of the channel bot's composite key.
        UniqueConstraint("id", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
        doc="Unique agent preset identifier",
    )
    name: Mapped[str] = mapped_column(
        String(120), nullable=False, doc="Human readable preset name"
    )
    slug: Mapped[str] = mapped_column(
        String(160),
        nullable=False,
        index=True,
        doc="Stable slug identifier used for lookups",
    )
    description: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
        doc="Optional description for the preset",
    )
    use_in_chat: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset_version.id", ondelete="SET NULL"),
        nullable=True,
        doc="Current immutable version for this preset.",
    )
    instructions: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="System instructions for the agent",
    )
    model_name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        doc=(
            "Model name used for execution. '__workspace_default__' in both "
            "model_name and model_provider means the preset inherits the "
            "organization default model at run time"
        ),
    )
    model_provider: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        doc=(
            "LLM provider identifier. '__workspace_default__' in both "
            "model_name and model_provider means the preset inherits the "
            "organization default model at run time"
        ),
    )
    catalog_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_catalog.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="Canonical catalog row backing this model selection",
    )
    base_url: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        doc="Optional model base URL override",
    )
    output_type: Mapped[dict[str, Any] | str | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Optional structured output type definition",
    )
    actions: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool identifiers available to the agent",
    )
    namespaces: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool namespaces available to the agent",
    )
    tool_approvals: Mapped[dict[str, bool] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool approval requirements by tool name",
    )
    tool_tunnels: Mapped[dict[str, str] | None] = mapped_column(
        # Store ``None`` as SQL NULL, not JSON ``null``: tunnel reference
        # checks expand this column with ``jsonb_each_text``.
        JSONB(none_as_null=True),
        nullable=True,
        doc="Workspace tunnel name by registry action name for agent tool calls",
    )
    mcp_integrations: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="MCP integrations to use",
    )
    agents: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=lambda: {"enabled": True, "subagents": []},
        server_default=text('\'{"enabled": true, "subagents": []}\'::jsonb'),
        nullable=False,
        doc="Subagent configuration for this preset",
    )
    retries: Mapped[int] = mapped_column(
        Integer, default=3, nullable=False, doc="Maximum retry attempts per run"
    )
    enable_thinking: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
        nullable=False,
        doc="Deprecated: kept in sync with reasoning_effort for older app versions",
    )
    reasoning_effort: Mapped[ReasoningLevel | None] = mapped_column(
        String(16),
        nullable=True,
        # Explicit NULL overrides the legacy 'high' server_default on new-pod inserts.
        default=lambda: None,
        server_default=text("'high'"),
        doc="Reasoning effort agent runs request; NULL defaults to medium (or off for non-reasoning)",
    )

    enable_internet_access: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
        doc="Whether to enable direct internet access in the agent sandbox",
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_folder.id", ondelete="SET NULL"),
        nullable=True,
    )
    workspace: Mapped[Workspace] = relationship(
        back_populates="agent_presets", foreign_keys="AgentPreset.workspace_id"
    )
    folder: Mapped[AgentFolder | None] = relationship(back_populates="presets")
    tags: Mapped[list[AgentTag]] = relationship(
        "AgentTag",
        secondary=AgentTagLink.__table__,
        back_populates="presets",
    )
    versions: Mapped[list[AgentPresetVersion]] = relationship(
        "AgentPresetVersion",
        back_populates="preset",
        cascade="all, delete",
        foreign_keys="[AgentPresetVersion.preset_id]",
    )
    skill_bindings: Mapped[list[AgentPresetSkill]] = relationship(
        "AgentPresetSkill",
        back_populates="preset",
        cascade="all, delete-orphan",
    )
    current_version: Mapped[AgentPresetVersion | None] = relationship(
        "AgentPresetVersion",
        foreign_keys=[current_version_id],
        uselist=False,
        post_update=True,
    )
    chats: Mapped[list[Chat]] = relationship(
        "Chat",
        back_populates="agent_preset",
        cascade="save-update",
    )


class AgentPresetVersion(WorkspaceModel):
    """Saved agent configuration; deletion permanently removes dependency refs.

    Other configuration fields retain their published values. Restoring a
    version cannot restore links to deleted agents or Skills.
    """

    __tablename__ = "agent_preset_version"
    __table_args__ = (
        UniqueConstraint("workspace_id", "preset_id", "version"),
        # Target of the resource bindings' same-workspace foreign key.
        UniqueConstraint("id", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
        doc="Unique agent preset version identifier",
    )
    preset_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="Logical preset this version belongs to",
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Monotonic version number scoped to the preset",
    )
    instructions: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="System instructions for the agent",
    )
    model_name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        doc=(
            "Model name used for execution. '__workspace_default__' in both "
            "model_name and model_provider means the preset inherits the "
            "organization default model at run time"
        ),
    )
    model_provider: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        doc=(
            "LLM provider identifier. '__workspace_default__' in both "
            "model_name and model_provider means the preset inherits the "
            "organization default model at run time"
        ),
    )
    catalog_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_catalog.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc="Canonical catalog row backing this model selection",
    )
    base_url: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        doc="Optional model base URL override",
    )
    output_type: Mapped[dict[str, Any] | str | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Optional structured output type definition",
    )
    actions: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool identifiers available to the agent",
    )
    namespaces: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool namespaces available to the agent",
    )
    tool_approvals: Mapped[dict[str, bool] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tool approval requirements by tool name",
    )
    tool_tunnels: Mapped[dict[str, str] | None] = mapped_column(
        # Store ``None`` as SQL NULL, not JSON ``null``: tunnel reference
        # checks expand this column with ``jsonb_each_text``.
        JSONB(none_as_null=True),
        nullable=True,
        doc="Workspace tunnel name by registry action name for agent tool calls",
    )
    mcp_integrations: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="MCP integrations to use",
    )
    agents: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=lambda: {"enabled": True, "subagents": []},
        server_default=text('\'{"enabled": true, "subagents": []}\'::jsonb'),
        nullable=False,
        doc="Subagent configuration for this preset version",
    )
    retries: Mapped[int] = mapped_column(
        Integer, default=3, nullable=False, doc="Maximum retry attempts per run"
    )
    enable_thinking: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
        nullable=False,
        doc="Deprecated: kept in sync with reasoning_effort for older app versions",
    )
    reasoning_effort: Mapped[ReasoningLevel | None] = mapped_column(
        String(16),
        nullable=True,
        # Explicit NULL overrides the legacy 'high' server_default on new-pod inserts.
        default=lambda: None,
        server_default=text("'high'"),
        doc="Reasoning effort agent runs request; NULL defaults to medium (or off for non-reasoning)",
    )

    enable_internet_access: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
        doc="Whether to enable direct internet access in the agent sandbox",
    )

    preset: Mapped[AgentPreset] = relationship(
        "AgentPreset",
        back_populates="versions",
        foreign_keys=[preset_id],
    )
    skill_refs: Mapped[list[AgentPresetVersionSkill]] = relationship(
        "AgentPresetVersionSkill",
        back_populates="preset_version",
        cascade="all, delete-orphan",
    )


class Skill(SoftDeleteMixin, WorkspaceModel):
    """Workspace-scoped logical skill with mutable draft and immutable versions."""

    __tablename__ = "skill"
    __table_args__ = (
        Index(
            "uq_skill_workspace_slug_active",
            "workspace_id",
            "slug",
            unique=True,
            # Matches the expand window's effective-dead semantics (legacy
            # pods archive by setting only archived_at); the contract release
            # re-backfills deleted_at and narrows this to deleted_at only.
            postgresql_where=text("deleted_at IS NULL AND archived_at IS NULL"),
        ),
        Index("ix_skill_workspace_folder", "workspace_id", "folder_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
        doc="Unique skill identifier",
    )
    name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
        doc="Current active skill name and on-disk directory name",
    )
    slug: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        index=True,
        doc=(
            "Stable skill identity initialized from name; renames do not "
            "update it. Nullable through the expand window (legacy writers "
            "insert without it); the contract release backfills and sets "
            "NOT NULL."
        ),
    )
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("skill_version.id", ondelete="SET NULL"),
        nullable=True,
        doc="Current published skill version",
    )
    draft_revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        doc="Optimistic concurrency revision for draft mutations",
    )
    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="Cached description parsed from root SKILL.md frontmatter",
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc=(
            "Legacy archive timestamp for skills; dual-written with deleted_at "
            "until the contract release drops this column."
        ),
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("skill_folder.id", ondelete="SET NULL"),
        nullable=True,
    )
    workspace: Mapped[Workspace] = relationship(back_populates="skills")
    folder: Mapped[SkillFolder | None] = relationship(back_populates="skills")
    tags: Mapped[list[SkillTag]] = relationship(
        "SkillTag",
        secondary=SkillTagLink.__table__,
        back_populates="skills",
    )
    current_version: Mapped[SkillVersion | None] = relationship(
        "SkillVersion",
        foreign_keys=[current_version_id],
        uselist=False,
        post_update=True,
    )
    versions: Mapped[list[SkillVersion]] = relationship(
        "SkillVersion",
        back_populates="skill",
        cascade="all, delete",
        foreign_keys="[SkillVersion.skill_id]",
    )
    draft_files: Mapped[list[SkillDraftFile]] = relationship(
        "SkillDraftFile",
        back_populates="skill",
        cascade="all, delete-orphan",
    )
    uploads: Mapped[list[SkillUpload]] = relationship(
        "SkillUpload",
        back_populates="skill",
        cascade="all, delete-orphan",
    )
    preset_bindings: Mapped[list[AgentPresetSkill]] = relationship(
        "AgentPresetSkill",
        back_populates="skill",
        cascade="save-update",
    )


class SkillBlob(WorkspaceModel):
    """Content-addressed blob metadata for skill files."""

    __tablename__ = "skill_blob"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "sha256",
            name="uq_skill_blob_workspace_sha256",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
        doc="SHA256 hash for blob deduplication within a workspace",
    )
    bucket: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="Object storage bucket containing the blob",
    )
    key: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        doc="Object storage key containing the blob",
    )
    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Blob size in bytes",
    )

    workspace: Mapped[Workspace] = relationship(back_populates="skill_blobs")
    draft_files: Mapped[list[SkillDraftFile]] = relationship(
        "SkillDraftFile",
        back_populates="blob",
        cascade="save-update",
    )
    version_files: Mapped[list[SkillVersionFile]] = relationship(
        "SkillVersionFile",
        back_populates="blob",
        cascade="save-update",
    )
    uploads: Mapped[list[SkillUpload]] = relationship(
        "SkillUpload",
        back_populates="blob",
        cascade="save-update",
    )


class SkillUpload(WorkspaceModel):
    """Ephemeral staged upload session for a skill draft blob."""

    __tablename__ = "skill_upload"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    blob_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("skill_blob.id", ondelete="SET NULL"),
        nullable=True,
        doc="Resolved blob row once the upload is finalized",
    )
    sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        doc="Expected SHA256 of the uploaded blob",
    )
    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Expected upload size in bytes",
    )
    content_type: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="Expected upload MIME type",
    )
    bucket: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="Bucket to upload the blob into",
    )
    key: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        doc="Object storage key for the staged upload",
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        doc="Expiration timestamp for the upload session",
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="User that created the upload session, if any",
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="Timestamp when the upload was finalized",
    )

    skill: Mapped[Skill] = relationship(back_populates="uploads")
    blob: Mapped[SkillBlob | None] = relationship(back_populates="uploads")


class SkillDraftFile(WorkspaceModel):
    """Mutable draft manifest row for a skill file."""

    __tablename__ = "skill_draft_file"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "skill_id",
            "path",
            name="uq_skill_draft_file_workspace_skill_path",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    path: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        doc="Normalized relative POSIX path within the draft",
    )
    blob_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_blob.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    content_type: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="MIME type to use when serving this draft file",
    )

    skill: Mapped[Skill] = relationship(back_populates="draft_files")
    blob: Mapped[SkillBlob] = relationship(back_populates="draft_files")


class SkillVersion(WorkspaceModel):
    """Immutable published snapshot of a skill draft."""

    __tablename__ = "skill_version"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "skill_id",
            "version",
            name="uq_skill_version_workspace_skill_version",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Monotonic version number scoped to one skill",
    )
    manifest_sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        doc="SHA256 of the normalized published manifest",
    )
    file_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Number of files in the published manifest",
    )
    total_size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Total published skill size in bytes",
    )
    name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        doc="Published skill name parsed from root SKILL.md frontmatter",
    )
    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="Cached description parsed from root SKILL.md frontmatter",
    )
    resources: Mapped[StoredSkillResources | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        doc="Resources declared in root SKILL.md metadata.resources",
    )
    skill: Mapped[Skill] = relationship(
        "Skill",
        back_populates="versions",
        foreign_keys=[skill_id],
    )
    files: Mapped[list[SkillVersionFile]] = relationship(
        "SkillVersionFile",
        back_populates="skill_version",
        cascade="all, delete-orphan",
    )
    tools: Mapped[list[SkillVersionTool]] = relationship(
        "SkillVersionTool",
        back_populates="skill_version",
        cascade="all, delete-orphan",
    )
    mcp_tools: Mapped[list[SkillVersionMcpTool]] = relationship(
        "SkillVersionMcpTool",
        back_populates="skill_version",
        cascade="all, delete-orphan",
    )
    preset_bindings: Mapped[list[AgentPresetSkill]] = relationship(
        "AgentPresetSkill",
        back_populates="skill_version",
        cascade="save-update",
    )
    preset_version_refs: Mapped[list[AgentPresetVersionSkill]] = relationship(
        "AgentPresetVersionSkill",
        back_populates="skill_version",
        cascade="save-update",
    )


class SkillVersionFile(WorkspaceModel):
    """Immutable manifest row for a published skill file."""

    __tablename__ = "skill_version_file"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "skill_version_id",
            "path",
            name="uq_skill_version_file_workspace_version_path",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_version.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    path: Mapped[str] = mapped_column(
        String(1024),
        nullable=False,
        doc="Normalized relative POSIX path within the published manifest",
    )
    blob_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_blob.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    content_type: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="MIME type to use when serving this published file",
    )

    skill_version: Mapped[SkillVersion] = relationship(back_populates="files")
    blob: Mapped[SkillBlob] = relationship(back_populates="version_files")


class SkillVersionTool(WorkspaceModel):
    """Registry action declared by a published skill version."""

    __tablename__ = "skill_version_tool"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "skill_version_id",
            "tool_id",
            name="uq_skill_version_tool_workspace_version_tool",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_version.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tool_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc=(
            "Verbatim dotted registry action ID. No RegistryAction foreign key "
            "is used because registry sync replaces those rows."
        ),
    )

    skill_version: Mapped[SkillVersion] = relationship(back_populates="tools")


class SkillVersionMcpTool(WorkspaceModel):
    """MCP capability declared by a published skill version."""

    __tablename__ = "skill_version_mcp_tool"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "skill_version_id",
            "tool_id",
            name="uq_skill_version_mcp_tool_workspace_version_tool",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_version.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tool_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="Verbatim frontmatter reference, for example mcp.slack.post_message",
    )
    mcp_integration_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("mcp_integration.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        doc=(
            "Integration UUID resolved at publish time. NULL means the source "
            "integration was removed and dispatch must fail closed."
        ),
    )
    tool_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        doc="Tool within the server; NULL grants the whole integration",
    )

    skill_version: Mapped[SkillVersion] = relationship(back_populates="mcp_tools")


class AgentPresetSkill(WorkspaceModel):
    """Mutable skill binding for the current preset head."""

    __tablename__ = "agent_preset_skill"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "preset_id",
            "skill_id",
            name="uq_agent_preset_skill_workspace_preset_skill",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    preset_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_version.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        doc="Exact published skill version selected on the mutable preset head",
    )

    preset: Mapped[AgentPreset] = relationship(back_populates="skill_bindings")
    skill: Mapped[Skill] = relationship(back_populates="preset_bindings")
    skill_version: Mapped[SkillVersion] = relationship(
        back_populates="preset_bindings",
        foreign_keys=[skill_version_id],
    )


class AgentPresetApprover(WorkspaceModel):
    """A user, group, or role allowed to decide a preset's tool approvals.

    Live workspace policy: never snapshotted into versions or workspace sync.
    """

    __tablename__ = "agent_preset_approver"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(user_id, group_id, role_id) = 1", name="one_principal"
        ),
        # The unset principal columns are NULL; NULLS NOT DISTINCT keeps rows unique.
        Index(
            "uq_agent_preset_approver_preset_principal",
            "preset_id",
            "user_id",
            "group_id",
            "role_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        # An approver never targets another workspace's preset.
        ForeignKeyConstraint(
            ["preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    preset_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), nullable=True, index=True
    )
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("group.id", ondelete="CASCADE"), nullable=True, index=True
    )
    role_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("role.id", ondelete="CASCADE"), nullable=True, index=True
    )


class AgentPresetVersionSkill(WorkspaceModel):
    """Exact Skill snapshot reference, removed when the Skill is deleted."""

    __tablename__ = "agent_preset_version_skill"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "preset_version_id",
            "skill_id",
            name="uq_agent_preset_version_skill_workspace_version_skill",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    preset_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("agent_preset_version.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("skill_version.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    preset_version: Mapped[AgentPresetVersion] = relationship(
        back_populates="skill_refs"
    )
    skill: Mapped[Skill] = relationship()
    skill_version: Mapped[SkillVersion] = relationship(
        back_populates="preset_version_refs",
        foreign_keys=[skill_version_id],
    )


class AgentPresetVersionResource(WorkspaceModel):
    """Table or case an immutable preset version may use.

    Removed with the resource, so a deleted and recreated resource is never
    bound by name.
    """

    __tablename__ = "agent_preset_version_resource"
    __table_args__ = (
        CheckConstraint("num_nonnulls(table_id, case_id) = 1", name="one_resource"),
        UniqueConstraint("preset_version_id", "table_id"),
        UniqueConstraint("preset_version_id", "case_id"),
        # A binding never names another workspace's version, table or case.
        ForeignKeyConstraint(
            ["preset_version_id", "workspace_id"],
            ["agent_preset_version.id", "agent_preset_version.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["table_id", "workspace_id"],
            ["tables.id", "tables.workspace_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["case_id", "workspace_id"],
            ["case.id", "case.workspace_id"],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    preset_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID, nullable=False, index=True
    )
    table_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True, index=True)
    case_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True, index=True)
    access: Mapped[ResourceAccess] = mapped_column(
        String(16), nullable=False, doc="read or write; write includes read"
    )


class AgentTag(WorkspaceModel):
    """A tag for organizing and filtering agent presets."""

    __tablename__ = "agent_tag"
    __table_args__ = (
        UniqueConstraint("name", "workspace_id", name="uq_agent_tag_name_workspace"),
        UniqueConstraint("ref", "workspace_id", name="uq_agent_tag_ref_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ref: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Slug-like identifier derived from the name, used for API lookups alongside uuid.UUID",
    )
    color: Mapped[str | None] = mapped_column(String, nullable=True)

    workspace: Mapped[Workspace] = relationship(back_populates="agent_tags")
    presets: Mapped[list[AgentPreset]] = relationship(
        "AgentPreset",
        secondary=AgentTagLink.__table__,
        back_populates="tags",
    )


class SkillTag(WorkspaceModel):
    """A tag for organizing and filtering workspace skills."""

    __tablename__ = "skill_tag"
    __table_args__ = (
        UniqueConstraint("name", "workspace_id", name="uq_skill_tag_name_workspace"),
        UniqueConstraint("ref", "workspace_id", name="uq_skill_tag_ref_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, default=uuid.uuid4, nullable=False, unique=True, index=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ref: Mapped[str] = mapped_column(String, nullable=False, index=True)
    color: Mapped[str | None] = mapped_column(String, nullable=True)

    workspace: Mapped[Workspace] = relationship(back_populates="skill_tags")
    skills: Mapped[list[Skill]] = relationship(
        "Skill",
        secondary=SkillTagLink.__table__,
        back_populates="tags",
    )


class File(WorkspaceModel):
    """A file entity with content-addressable storage using SHA256."""

    __tablename__ = "file"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
        doc="SHA256 hash for content-addressable storage and deduplication",
    )
    name: Mapped[str] = mapped_column(
        String(config.TRACECAT__MAX_ATTACHMENT_FILENAME_LENGTH),
        nullable=False,
        doc="Original filename when uploaded",
    )
    content_type: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="MIME type of the file",
    )
    size: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="File size in bytes",
    )
    creator_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        nullable=True,
        doc="ID of the user who uploaded the file. If None, assume is system created.",
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
        doc="Timestamp for soft deletion",
    )
    attachments: Mapped[list[CaseAttachment]] = relationship(
        "CaseAttachment",
        back_populates="file",
        cascade="all, delete",
    )

    @hybrid_property
    def is_deleted(self) -> bool:
        """Check if file is soft deleted."""
        return self.deleted_at is not None


class CaseAttachment(TimestampMixin, Base):
    """Link table between cases and files."""

    __tablename__ = "case_attachment"
    __table_args__ = (
        UniqueConstraint("case_id", "file_id", name="uq_case_attachment_case_file"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        unique=True,
        index=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("case.id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("file.id", ondelete="CASCADE"),
        nullable=False,
    )

    case: Mapped[Case] = relationship(
        "Case",
        back_populates="attachments",
    )
    file: Mapped[File] = relationship(
        "File",
        back_populates="attachments",
    )

    @hybrid_property
    def storage_path(self) -> str:
        """Generate the storage path for case attachments."""
        return f"attachments/{self.file.sha256}"


class OAuthIntegration(TimestampMixin, Base):
    """Store user integrations with external services."""

    __tablename__ = "oauth_integration"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider_id",
            "user_id",
            "grant_type",
            name="uq_oauth_integration_workspace_provider_user_flow",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        unique=True,
        index=True,
    )
    # Workspace
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
    )
    provider_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
    )
    encrypted_access_token: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
    )
    encrypted_refresh_token: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    encrypted_client_id: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    encrypted_client_secret: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
    )
    use_workspace_credentials: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )
    token_type: Mapped[str] = mapped_column(
        String,
        default="Bearer",
        nullable=False,
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    scope: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
    )
    requested_scopes: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
    )
    grant_type: Mapped[OAuthGrantType] = mapped_column(
        Enum(OAuthGrantType, name="oauthgranttype"),
        default=OAuthGrantType.AUTHORIZATION_CODE,
        nullable=False,
    )
    authorization_endpoint: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    token_endpoint: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    token_endpoint_auth_method: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
    )

    # Relationships
    user: Mapped[User | None] = relationship("User")
    workspace: Mapped[Workspace] = relationship(
        "Workspace", back_populates="integrations"
    )

    @property
    def is_expired(self) -> bool:
        """Check if the access token is expired."""
        if self.expires_at is None:
            return False
        return datetime.now(UTC) >= self.expires_at

    @property
    def needs_refresh(self) -> bool:
        """Check if the token needs to be refreshed soon (within 5 minutes)."""
        if self.expires_at is None:
            return False
        return datetime.now(UTC) >= (self.expires_at - timedelta(minutes=5))

    @property
    def status(self) -> IntegrationStatus:
        """Get the status of the integration."""
        # Is configured: Has client ID and Secret
        is_configured = (
            self.encrypted_client_id is not None
            and self.encrypted_client_secret is not None
        )

        # Is connected: Successfully authenticated
        is_connected = len(self.encrypted_access_token) > 0

        # Return status based on conditions
        if is_connected:
            # Authorization-code credentials need interactive reauthorization
            # once expired unless they have a usable refresh token. Client
            # credentials refresh non-interactively using their stored config.
            if (
                self.grant_type == OAuthGrantType.AUTHORIZATION_CODE
                and self.is_expired
                and not self.encrypted_refresh_token
            ):
                return IntegrationStatus.REAUTH_REQUIRED
            return IntegrationStatus.CONNECTED
        elif is_configured:
            return IntegrationStatus.CONFIGURED
        else:
            return IntegrationStatus.NOT_CONFIGURED


class WorkspaceOAuthProvider(TimestampMixin, Base):
    """Custom OAuth providers defined within a workspace."""

    __tablename__ = "oauth_provider"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider_id",
            "grant_type",
            name="uq_oauth_provider_workspace_provider_grant_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        unique=True,
        index=True,
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Unique identifier for the custom OAuth provider",
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Display name for the custom provider",
    )
    description: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Optional description for the custom provider",
    )
    grant_type: Mapped[OAuthGrantType] = mapped_column(
        Enum(OAuthGrantType, name="oauthgranttype"),
        nullable=False,
        doc="OAuth grant type supported by this provider",
    )
    authorization_endpoint: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Default OAuth authorization endpoint for this provider",
    )
    token_endpoint: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Default OAuth token endpoint for this provider",
    )
    scopes: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        doc="Default OAuth scopes requested by this provider",
    )

    workspace: Mapped[Workspace] = relationship(
        "Workspace",
        back_populates="oauth_providers",
    )


MCP_AUTH_TYPE_ENUM = Enum(MCPAuthType, name="mcpauthtype")


class MCPIntegration(TimestampMixin, Base):
    """Store MCP integrations for a workspace."""

    __tablename__ = "mcp_integration"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "slug", name="uq_mcp_integration_workspace_slug"
        ),
        Index(
            "ix_mcp_integration_workspace_catalog_slug", "workspace_id", "catalog_slug"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        unique=True,
        index=True,
        doc="Unique MCP integration identifier",
    )
    workspace_id: Mapped[WorkspaceID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        doc="Workspace ID associated with this MCP integration",
    )
    name: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Human readable name of the MCP integration",
    )
    description: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Optional description of the MCP integration",
    )
    slug: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Slug of the MCP integration",
    )
    catalog_slug: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="Platform MCP catalog slug this integration was created from",
    )
    # Server type: 'http' (HTTP/SSE) or 'stdio' (stdio)
    server_type: Mapped[str] = mapped_column(
        String(20),
        default="http",
        server_default="http",
        nullable=False,
        doc="Server type: 'http' (HTTP/SSE) or 'stdio' (stdio)",
    )
    # HTTP-type server fields
    server_uri: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        doc="URL of the MCP server (for http-type servers)",
    )
    auth_type: Mapped[MCPAuthType] = mapped_column(
        MCP_AUTH_TYPE_ENUM,
        nullable=False,
        doc="Authentication type for the MCP integration",
    )
    oauth_integration_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("oauth_integration.id", ondelete="SET NULL"),
        nullable=True,
        doc="OAuth integration associated with this MCP integration",
    )
    encrypted_headers: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
        doc="Encrypted custom credentials (API key, bearer token, or JSON headers) for custom auth type",
    )
    # Stdio-type server fields
    stdio_command: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        doc="Stdio command to run for stdio-type servers (e.g., 'npx')",
    )
    stdio_args: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Arguments for the stdio command (e.g., ['@modelcontextprotocol/server-github'])",
    )
    encrypted_stdio_env: Mapped[bytes | None] = mapped_column(
        LargeBinary,
        nullable=True,
        doc="Encrypted environment variables for stdio-type servers (JSON dict encrypted at rest)",
    )
    # General fields
    timeout: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        doc="Timeout in seconds (HTTP timeout for http type, process timeout for stdio type)",
    )
    tunnel_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("workspace_tunnel.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        doc="Workspace tunnel that every request to this HTTP server goes through",
    )
    tools: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB,
        nullable=True,
        doc="Tools discovered at the last successful connection verification "
        "([{name, description, enabled, requires_approval, status}]); null means "
        "the server is unverified",
    )

    oauth_integration: Mapped[OAuthIntegration | None] = relationship(
        "OAuthIntegration",
        uselist=False,
        lazy="selectin",
    )


class MCPRefreshToken(OrganizationModel):
    """Refresh tokens issued by the internal MCP OIDC IdP."""

    __tablename__ = "mcp_refresh_token"
    __table_args__ = (
        Index("ix_mcp_refresh_token_family_id", "family_id"),
        Index("ix_mcp_refresh_token_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
        doc="Unique refresh token identifier",
    )
    token_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        index=True,
        doc="SHA-256 hex digest of the opaque refresh token. Plaintext is never stored so a DB leak yields hashes only.",
    )
    family_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="Groups all tokens descended from one auth code exchange. Used for replay-detection revocation.",
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="User the refresh token was issued to",
    )
    client_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="OAuth client_id the token was issued to",
    )
    granted_organization_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(UUID),
        nullable=True,
        doc="Every org this connection was granted. Lets the membership-delete trigger revoke the token when any of them is removed. NULL means only organization_id.",
    )
    encrypted_metadata: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
        doc="Encrypted JSON blob with session context (email, scope, resource, is_platform_superuser). Encrypted via secrets.encryption.encrypt_bytes with TRACECAT__DB_ENCRYPTION_KEY.",
    )
    status: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="active",
        index=True,
        doc="State machine: 'active' -> 'used' (rotated normally) or 'revoked' (family revoked).",
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        doc="Absolute expiry timestamp for this refresh token",
    )


class OAuthStateDB(TimestampMixin, Base):
    """Store OAuth state parameters for CSRF protection during OAuth flows."""

    __tablename__ = "oauth_state"
    __table_args__ = (Index("ix_oauth_state_expires_at", "expires_at"),)

    state: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        primary_key=True,
        nullable=False,
        doc="Unique state identifier for OAuth flow",
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
        doc="Workspace ID associated with this OAuth flow",
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        doc="User ID initiating the OAuth flow",
    )
    provider_id: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="Provider ID for this OAuth flow",
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        doc="When this state expires",
    )
    code_verifier: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        doc="PKCE code verifier for OAuth 2.1 flows",
    )

    # Relationships
    workspace: Mapped[Workspace] = relationship()
    user: Mapped[User] = relationship()


class Chat(WorkspaceModel):
    """A chat between a user and an AI agent."""

    __tablename__ = "chat"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    title: Mapped[str] = mapped_column(
        String,
        default="New Chat",
        nullable=False,
        doc="Human-readable title for the chat",
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    entity_type: Mapped[str] = mapped_column(
        String,
        nullable=False,
        doc="The entity associated with this chat. e.g. a case",
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        nullable=False,
        doc="The polymorphic id of the associated entity.",
    )
    tools: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        nullable=True,
        doc="The tools available to the agent for this chat.",
    )
    agent_preset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID,
        ForeignKey("agent_preset.id", ondelete="SET NULL"),
        nullable=True,
        doc="Optional agent preset used for this chat session.",
    )
    last_stream_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        doc="Last processed Redis stream ID for this chat.",
    )

    user: Mapped[User] = relationship("User", back_populates="chats")
    messages: Mapped[list[ChatMessage]] = relationship(
        "ChatMessage",
        back_populates="chat",
        cascade="all, delete",
        order_by="ChatMessage.created_at.asc()",
    )
    agent_preset: Mapped[AgentPreset | None] = relationship(
        "AgentPreset",
        back_populates="chats",
        lazy="joined",
    )


class ChatMessage(WorkspaceModel):
    """A message in a chat."""

    __tablename__ = "chat_message"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String, nullable=False, doc="The kind of message")
    harness: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="pydantic-ai",
        server_default="pydantic-ai",
        doc="The harness type that created this message (e.g., pydantic-ai, claude)",
    )
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        nullable=True,
        doc="The data of the message.",
    )
    chat_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("chat.id", ondelete="CASCADE"),
        nullable=False,
    )

    chat: Mapped[Chat] = relationship("Chat", back_populates="messages")


class WorkflowTag(WorkspaceModel):
    """A workflow tag for organizing and filtering workflows."""

    __tablename__ = "workflow_tag"
    __table_args__ = (
        UniqueConstraint("name", "workspace_id", name="uq_workflow_tag_name_workspace"),
        UniqueConstraint("ref", "workspace_id", name="uq_workflow_tag_ref_workspace"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        default=uuid.uuid4,
        nullable=False,
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ref: Mapped[str] = mapped_column(
        String,
        nullable=False,
        index=True,
        doc="Slug-like identifier derived from the name, used for API lookups alongside uuid.UUID",
    )
    color: Mapped[str | None] = mapped_column(String, nullable=True)

    workspace: Mapped[Workspace] = relationship(back_populates="workflow_tags")
    workflows: Mapped[list[Workflow]] = relationship(
        "Workflow",
        secondary=WorkflowTagLink.__table__,
        back_populates="tags",
    )


class LegacyOrganizationInvitation(InvitationMixin, TimestampMixin, Base):
    """Physical table the app no longer reads; kept mapped for RLS coverage."""

    __tablename__ = "organization_invitation"
    __table_args__ = (
        UniqueConstraint("email", "organization_id"),
        # Poller scans deliverable rows oldest-first; must match the migration
        # and the consumer's MAX_EMAIL_ATTEMPTS, or the planner drops the index.
        Index(
            "ix_organization_invitation_email_unclaimed",
            "created_at",
            postgresql_where=text(
                "email_claimed_at IS NULL AND status = 'PENDING' AND email_attempts < 3"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    # A deleted role takes its retained legacy invitation rows with it.
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("role.id", ondelete="CASCADE"),
        doc="RBAC role to assign upon acceptance",
    )
    created_by_platform_admin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        doc="Whether the invitation was created by a platform admin",
    )
    # The invitation row is its own delivery outbox: a NULL claim means unsent
    # and eligible, and claiming before sending makes delivery at-most-once.
    email_claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        doc="When a poller claimed this row for delivery",
    )
    email_sent_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        doc="When the invitation email was delivered",
    )
    email_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        doc="Number of delivery attempts made",
    )


class Invitation(InvitationMixin, TimestampMixin, Base):
    """Invitation to join an organization, carrying the grants it confers."""

    __tablename__ = "invitation"
    __table_args__ = (
        # At most one pending invitation per organization and email.
        Index(
            "ix_invitation_org_email_pending_unique",
            "organization_id",
            text("lower(email)"),
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        # Poller scans deliverable rows oldest-first; must match the migration
        # and the consumer's MAX_EMAIL_ATTEMPTS, or the planner drops the index.
        Index(
            "ix_invitation_email_unclaimed",
            "created_at",
            postgresql_where=text(
                "email_claimed_at IS NULL AND status = 'PENDING' AND email_attempts < 3"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    created_by_platform_admin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        doc="Whether the invitation was created by a platform admin",
    )
    # The invitation row is its own delivery outbox: a NULL claim means unsent
    # and eligible, and claiming before sending makes delivery at-most-once.
    email_claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        doc="When a poller claimed this row for delivery",
    )
    email_sent_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        doc="When the invitation email was delivered",
    )
    email_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        doc="Number of delivery attempts made",
    )

    # Relationships
    organization: Mapped[Organization] = relationship("Organization")
    inviter: Mapped[User | None] = relationship("User")
    grants: Mapped[list[InvitationGrant]] = relationship(
        "InvitationGrant",
        back_populates="invitation",
        cascade="all, delete-orphan",
    )
    groups: Mapped[list[InvitationGroup]] = relationship(
        "InvitationGroup",
        back_populates="invitation",
        cascade="all, delete-orphan",
    )


class InvitationGrant(Base, TimestampMixin):
    """One role grant an invitation confers, at org scope or on one workspace."""

    __tablename__ = "invitation_grant"
    __table_args__ = (
        Index(
            "ix_invitation_grant_org_unique",
            "invitation_id",
            unique=True,
            postgresql_where=text("workspace_id IS NULL"),
        ),
        Index(
            "ix_invitation_grant_workspace_unique",
            "invitation_id",
            "workspace_id",
            unique=True,
            postgresql_where=text("workspace_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    invitation_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("invitation.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE")
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("role.id", ondelete="CASCADE"), index=True
    )

    # Relationships
    invitation: Mapped[Invitation] = relationship("Invitation", back_populates="grants")


class InvitationGroup(Base):
    """One group membership an invitation confers upon acceptance."""

    __tablename__ = "invitation_group"

    invitation_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("invitation.id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("group.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )

    invitation: Mapped[Invitation] = relationship("Invitation", back_populates="groups")


class Tier(Base, TimestampMixin):
    """Platform-configurable tier definition.

    Tiers define resource limits and feature entitlements that apply to organizations.
    The default tier provides unlimited access for self-hosted deployments.
    """

    __tablename__ = "tier"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(String)

    # Limits (None = unlimited)
    max_concurrent_workflows: Mapped[int | None] = mapped_column(Integer)
    max_action_executions_per_workflow: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_actions: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_tool_calls: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_agent_turns: Mapped[int | None] = mapped_column(Integer)
    api_rate_limit: Mapped[int | None] = mapped_column(Integer)
    api_burst_capacity: Mapped[int | None] = mapped_column(Integer)

    # Entitlements (JSONB for flexibility)
    entitlements: Mapped[EntitlementsDict] = mapped_column(JSONB, default=dict)

    # Metadata
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class OrganizationTier(Base, TimestampMixin):
    """Organization's assigned tier with optional overrides.

    Each organization can have a tier assigned with per-org overrides for limits
    and entitlements. None values mean "use tier default".
    """

    __tablename__ = "organization_tier"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        unique=True,
        index=True,
    )
    tier_id: Mapped[uuid.UUID] = mapped_column(UUID, ForeignKey("tier.id"))

    # Per-org limit overrides (None = use tier default)
    max_concurrent_workflows: Mapped[int | None] = mapped_column(Integer)
    max_action_executions_per_workflow: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_actions: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_tool_calls: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_agent_turns: Mapped[int | None] = mapped_column(Integer)
    api_rate_limit: Mapped[int | None] = mapped_column(Integer)
    api_burst_capacity: Mapped[int | None] = mapped_column(Integer)

    # Per-org entitlement overrides
    entitlement_overrides: Mapped[EntitlementsDict | None] = mapped_column(JSONB)

    # Billing (future)
    stripe_customer_id: Mapped[str | None] = mapped_column(String)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String)
    expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    # Relationships
    organization: Mapped[Organization] = relationship(
        "Organization", back_populates="organization_tier"
    )
    tier: Mapped[Tier] = relationship("Tier")


# =============================================================================
# RBAC Tables
# =============================================================================


SCOPE_SOURCE_ENUM = Enum(ScopeSource, name="scopesource")


class Scope(Base, TimestampMixin):
    """Scope definitions for fine-grained access control.

    Scopes follow the format `{resource}:{action}` (OAuth 2.0 compliant).
    Examples: workflow:read, org:member:invite, action:tools.okta.list_users:execute

    Scopes can be:
    - Platform scopes (organization_id=NULL): Platform-owned scopes shared across all orgs.
      Use `source_ref` for provenance (e.g., "core", "tracecat_registry", git URL).
    - Custom scopes (organization_id=org_id): Organization-defined scopes.
    """

    __tablename__ = "scope"
    __table_args__ = (
        UniqueConstraint("organization_id", "name"),
        # Partial unique index for system/registry scopes (organization_id IS NULL)
        Index(
            "ix_scope_name_system_unique",
            "name",
            unique=True,
            postgresql_where=text("organization_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), index=True)
    resource: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(String(512))
    source: Mapped[ScopeSource] = mapped_column(SCOPE_SOURCE_ENUM, index=True)
    source_ref: Mapped[str | None] = mapped_column(String(255))
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )

    # Relationships
    roles: Mapped[list[Role]] = relationship(
        "Role",
        secondary="role_scope",
        back_populates="scopes",
        lazy="select",
    )


class Role(Base, TimestampMixin):
    """Roles that bundle scopes together.

    Roles are organization-scoped and identified by an optional slug:
    - System roles have well-known slugs: "workspace-admin", "workspace-editor", "workspace-viewer", "organization-owner", "organization-admin", "organization-member"
    - Custom roles have NULL slugs

    System roles are seeded on startup and should not be deleted.
    """

    __tablename__ = "role"
    __table_args__ = (UniqueConstraint("organization_id", "slug"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), index=True)
    slug: Mapped[str | None] = mapped_column(String(64), index=True)
    description: Mapped[str | None] = mapped_column(String(512))
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL")
    )

    # Relationships
    scopes: Mapped[list[Scope]] = relationship(
        "Scope",
        secondary="role_scope",
        back_populates="roles",
        lazy="select",
    )
    group_role_assignments: Mapped[list[GroupRoleAssignment]] = relationship(
        "GroupRoleAssignment",
        back_populates="role",
        lazy="select",
    )
    user_assignments: Mapped[list[UserRoleAssignment]] = relationship(
        "UserRoleAssignment",
        back_populates="role",
        lazy="select",
    )


class RoleScope(Base):
    """Junction table linking roles to their scopes."""

    __tablename__ = "role_scope"

    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("role.id", ondelete="CASCADE"), primary_key=True
    )
    scope_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("scope.id", ondelete="CASCADE"), primary_key=True
    )


class ServiceAccountScope(Base):
    """Junction table linking service accounts to scopes."""

    __tablename__ = "service_account_scope"

    service_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("service_account.id", ondelete="CASCADE"),
        primary_key=True,
    )
    scope_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("scope.id", ondelete="CASCADE"),
        primary_key=True,
    )


class Group(Base, TimestampMixin):
    """Groups for organizing users within an organization.

    Groups are assigned roles at either:
    - Organization level (workspace_id=NULL in GroupRoleAssignment): Scopes apply org-wide
    - Workspace level: Scopes apply only within that workspace

    Users inherit all scopes from groups they belong to.
    """

    __tablename__ = "group"
    __table_args__ = (
        UniqueConstraint("organization_id", "name"),
        # Tenant-qualified target for composite foreign keys into this table.
        UniqueConstraint("id", "organization_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), index=True)
    description: Mapped[str | None] = mapped_column(String(512))
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL")
    )

    # Relationships
    members: Mapped[list[User]] = relationship(
        "User",
        secondary="group_member",
        lazy="select",
    )
    role_assignments: Mapped[list[GroupRoleAssignment]] = relationship(
        "GroupRoleAssignment",
        back_populates="group",
        cascade="all, delete",
        lazy="select",
    )


class GroupMember(Base):
    """Junction table linking users to groups."""

    __tablename__ = "group_member"
    __table_args__ = (
        # Nullable this release so N-1 pods can still insert; NULL in a
        # composite FK is unchecked. App code always populates it.
        ForeignKeyConstraint(
            ["organization_id", "user_id"],
            [
                "organization_membership.organization_id",
                "organization_membership.user_id",
            ],
            name="fk_group_member_org_membership",
            ondelete="CASCADE",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("group.id", ondelete="CASCADE"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID | None] = mapped_column(UUID, nullable=True)
    added_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now()
    )


class GroupRoleAssignment(Base):
    """Assigns a role to a group at either org or workspace level.

    - workspace_id=NULL: Org-wide assignment - scopes apply to all workspaces
    - workspace_id=<id>: Workspace-specific assignment - scopes apply only to that workspace

    Each group can have at most one assignment per workspace (or one org-wide assignment).
    """

    __tablename__ = "group_role_assignment"
    __table_args__ = (
        UniqueConstraint("group_id", "workspace_id"),
        # Partial unique index for org-wide assignments (workspace_id IS NULL)
        Index(
            "ix_group_role_assignment_group_org_unique",
            "group_id",
            unique=True,
            postgresql_where=text("workspace_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE")
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("group.id", ondelete="CASCADE")
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE")
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("role.id", ondelete="RESTRICT"), index=True
    )
    assigned_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now()
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL")
    )

    # Relationships
    organization: Mapped[Organization] = relationship("Organization")
    group: Mapped[Group] = relationship("Group", back_populates="role_assignments")
    workspace: Mapped[Workspace | None] = relationship("Workspace")
    role: Mapped[Role] = relationship("Role", back_populates="group_role_assignments")


class UserRoleAssignment(Base):
    """Direct assignment of a role to a user at org or workspace level.

    - workspace_id=NULL: Org-wide assignment - scopes apply to all workspaces
    - workspace_id=<id>: Workspace-specific assignment - scopes apply only to that workspace

    Each user can have at most one direct role assignment per workspace (or one org-wide).
    """

    __tablename__ = "user_role_assignment"
    __table_args__ = (
        UniqueConstraint("user_id", "workspace_id"),
        # Assignments hang off the membership row; removing a member unwinds them.
        ForeignKeyConstraint(
            ["organization_id", "user_id"],
            [
                "organization_membership.organization_id",
                "organization_membership.user_id",
            ],
            name="fk_user_role_assignment_org_membership",
            ondelete="CASCADE",
        ),
        # Partial unique index for org-wide assignments (workspace_id IS NULL)
        Index(
            "ix_user_role_assignment_user_org_unique",
            "organization_id",
            "user_id",
            unique=True,
            postgresql_where=text("workspace_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE")
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE")
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("role.id", ondelete="RESTRICT"), index=True
    )
    assigned_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now()
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="SET NULL")
    )

    # Relationships
    organization: Mapped[Organization] = relationship("Organization")
    user: Mapped[User] = relationship(
        "User", foreign_keys=[user_id], back_populates="role_assignments"
    )
    workspace: Mapped[Workspace | None] = relationship("Workspace")
    role: Mapped[Role] = relationship("Role", back_populates="user_assignments")


# Search data deliberately has no FK to source workspaces/tables/rows. Source
# deletion must not synchronously cascade through arbitrarily many chunks.
# Services and RLS verify the live workspace; derived data is cleaned in batches.
class SearchWorkspaceState(TimestampMixin, Base):
    """Search availability and current configuration version for one workspace.

    The composite key isolates tenant state. Version zero is unconfigured;
    reindexing can advance the version before a replacement configuration exists.
    """

    __tablename__ = "search_workspace_state"
    __table_args__ = (
        CheckConstraint(
            "state IN ('disabled','active','paused','reindex_required')", name="state"
        ),
        CheckConstraint("current_version >= 0", name="version"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    current_version: Mapped[int] = mapped_column(BigInteger, server_default="0")
    state: Mapped[str] = mapped_column(Text, server_default="disabled")
    reconciliation_required: Mapped[bool] = mapped_column(
        Boolean, server_default="false"
    )


class SearchEmbeddingConfig(TimestampMixin, Base):
    """Versioned provider settings and credential references for one workspace.

    Records contain no credential secrets. Collections and chunks reference the
    configuration version, and chunks must match its embedding dimensions.
    Embedding semantics are immutable within a version; only the credential
    reference/environment may rotate after validation without rebuilding vectors.
    """

    __tablename__ = "search_embedding_config"
    __table_args__ = (
        CheckConstraint(
            "version > 0 AND dimensions BETWEEN 1 AND 3072", name="version_dimensions"
        ),
        CheckConstraint("input_token_limit > 0", name="input_limit"),
        UniqueConstraint("organization_id", "workspace_id", "version", "dimensions"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    endpoint: Mapped[str | None] = mapped_column(Text)
    credential_id: Mapped[uuid.UUID] = mapped_column(UUID)
    credential_environment: Mapped[str] = mapped_column(Text)
    dimensions: Mapped[int] = mapped_column(Integer)
    input_token_limit: Mapped[int] = mapped_column(Integer)
    # NULL identifies configurations written before recipe pinning.
    recipe_revision: Mapped[str | None] = mapped_column(Text)


class SearchCollection(TimestampMixin, Base):
    """Index settings and backfill progress for one source table in a workspace.

    Selected columns, chunker settings, and an embedding configuration define the
    index. The storage service advances its generation to invalidate old work.
    """

    __tablename__ = "search_collection"
    __table_args__ = (
        UniqueConstraint("organization_id", "workspace_id", "id"),
        UniqueConstraint("organization_id", "workspace_id", "source_type", "source_id"),
        ForeignKeyConstraint(
            ["organization_id", "workspace_id", "config_version"],
            [
                "search_embedding_config.organization_id",
                "search_embedding_config.workspace_id",
                "search_embedding_config.version",
            ],
        ),
        CheckConstraint(
            "generation > 0 AND source_type = 'table'", name="generation_source"
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    source_type: Mapped[str] = mapped_column(Text, server_default="table")
    source_id: Mapped[uuid.UUID] = mapped_column(UUID)
    selected_column_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID))
    generation: Mapped[int] = mapped_column(BigInteger, server_default="1")
    config_version: Mapped[int | None] = mapped_column(BigInteger)
    chunker_settings: Mapped[dict[str, str | int]] = mapped_column(JSONB)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="false")
    backfill_cursor: Mapped[uuid.UUID | None] = mapped_column(UUID)
    backfill_complete: Mapped[bool] = mapped_column(Boolean, server_default="false")
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))


class SearchDocument(TimestampMixin, Base):
    """Indexing progress for one source row within a tenant-scoped collection.

    Revisions identify desired, in-progress, and published content. A fencing
    token rejects superseded workers; publication requires a complete build of
    the desired revision, verified by the storage service before marking ready.
    """

    __tablename__ = "search_document"
    __table_args__ = (
        UniqueConstraint("organization_id", "workspace_id", "collection_id", "id"),
        UniqueConstraint(
            "organization_id", "workspace_id", "collection_id", "source_row_id"
        ),
        ForeignKeyConstraint(
            ["organization_id", "workspace_id", "collection_id"],
            [
                "search_collection.organization_id",
                "search_collection.workspace_id",
                "search_collection.id",
            ],
        ),
        CheckConstraint(
            "desired_revision > 0 AND generation > 0 AND fence >= 0", name="revision"
        ),
        CheckConstraint(
            "build_revision IS NULL OR (build_revision > 0 AND build_revision <= desired_revision)",
            name="build_revision",
        ),
        CheckConstraint(
            "indexed_revision IS NULL OR (indexed_revision = desired_revision AND build_revision IS NOT NULL AND build_revision = indexed_revision AND enumeration_complete)",
            name="indexed_revision",
        ),
        CheckConstraint("expected_chunks >= 0", name="expected_chunks"),
        CheckConstraint(
            "state IN ('pending','building','ready','empty','failed','deleted')",
            name="state",
        ),
        CheckConstraint(
            "(state IN ('ready','empty')) = (indexed_revision IS NOT NULL)",
            name="publication",
        ),
        Index(
            "ix_search_document_dispatch", "workspace_id", "state", "next_attempt_at"
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID)
    collection_id: Mapped[uuid.UUID] = mapped_column(UUID)
    source_row_id: Mapped[uuid.UUID] = mapped_column(UUID)
    generation: Mapped[int] = mapped_column(BigInteger)
    desired_revision: Mapped[int] = mapped_column(BigInteger, server_default="1")
    build_revision: Mapped[int | None] = mapped_column(BigInteger)
    indexed_revision: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text, server_default="pending")
    enumeration_cursor: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB)
    enumeration_complete: Mapped[bool] = mapped_column(Boolean, server_default="false")
    expected_chunks: Mapped[int] = mapped_column(BigInteger, server_default="0")
    fence: Mapped[int] = mapped_column(BigInteger, server_default="0")
    lease_until: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    error_code: Mapped[str | None] = mapped_column(Text)
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))


class SearchChunk(TimestampMixin, Base):
    """A source-text span and its embedding for one document build.

    Generation, revision, and ordinal identify a chunk. Tenant-consistent foreign
    keys bind it to its document and configuration; stored vectors must match
    the configured dimensions and have nonzero norm.
    """

    __tablename__ = "search_chunk"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "workspace_id",
            "document_id",
            "generation",
            "revision",
            "ordinal",
        ),
        ForeignKeyConstraint(
            ["organization_id", "workspace_id", "collection_id", "document_id"],
            [
                "search_document.organization_id",
                "search_document.workspace_id",
                "search_document.collection_id",
                "search_document.id",
            ],
        ),
        ForeignKeyConstraint(
            ["organization_id", "workspace_id", "config_version", "dimensions"],
            [
                "search_embedding_config.organization_id",
                "search_embedding_config.workspace_id",
                "search_embedding_config.version",
                "search_embedding_config.dimensions",
            ],
        ),
        CheckConstraint(
            "generation > 0 AND revision > 0 AND ordinal >= 0", name="revision_ordinal"
        ),
        CheckConstraint(
            "start_offset >= 0 AND end_offset > start_offset", name="offsets"
        ),
        CheckConstraint("input_hash ~ '^[a-f0-9]{64}$'", name="input_hash"),
        CheckConstraint("state IN ('prepared','embedded','failed')", name="state"),
        CheckConstraint(
            "(state = 'embedded') = (embedding IS NOT NULL)", name="embedding_state"
        ),
        CheckConstraint(
            "embedding IS NULL OR (vector_dims(embedding) = dimensions AND vector_norm(embedding) > 0)",
            name="vector_valid",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID)
    collection_id: Mapped[uuid.UUID] = mapped_column(UUID)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID)
    generation: Mapped[int] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(BigInteger)
    config_version: Mapped[int] = mapped_column(BigInteger)
    dimensions: Mapped[int] = mapped_column(Integer)
    ordinal: Mapped[int] = mapped_column(BigInteger)
    column_id: Mapped[uuid.UUID] = mapped_column(UUID)
    column_name: Mapped[str] = mapped_column(Text)
    start_offset: Mapped[int] = mapped_column(BigInteger)
    end_offset: Mapped[int] = mapped_column(BigInteger)
    input_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[NDArray[np.float32] | None] = mapped_column(Vector())
    state: Mapped[str] = mapped_column(Text, server_default="prepared")
    error_code: Mapped[str | None] = mapped_column(Text)


# Organization presence is stored: `organization_membership` is the aggregate
# root and children hang off it by composite foreign key.
class OrganizationMembership(Base, TimestampMixin):
    """Link table for users and organizations (many to many)."""

    __tablename__ = "organization_membership"
    __table_args__ = (
        # Index for "get all members of org" queries
        # (PK index covers user_id lookups, but not org_id alone)
        Index("ix_org_membership_org_id", "organization_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("user.id", ondelete="CASCADE"),
        primary_key=True,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID,
        ForeignKey("organization.id", ondelete="CASCADE"),
        primary_key=True,
    )


# =============================================================================
# External Directory Sync (SCIM) Tables
# =============================================================================


class ExternalUser(Base, TimestampMixin):
    """A user's linkage to the identity provider, per organization.

    SCIM ownership is per-tenant: a row here means this organization's provider
    manages the user, and says nothing about their other organizations.
    """

    __tablename__ = "external_user"
    __table_args__ = (
        UniqueConstraint("organization_id", "user_id"),
        UniqueConstraint("organization_id", "external_id"),
        # Tenant-qualified target for composite foreign keys into this table.
        UniqueConstraint("id", "organization_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str] = mapped_column(String(255))
    # Deprovisioned users keep their row so re-activation relinks the same
    # resource id; no FK to organization_membership, which the row outlives.
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )


class ExternalGroup(Base, TimestampMixin):
    """A group as pushed by the identity provider.

    Shadow state only: these rows grant nothing on their own. Scopes reach users
    through an ExternalGroupMapping into a Tracecat Group.
    """

    __tablename__ = "external_group"
    __table_args__ = (
        UniqueConstraint("organization_id", "external_id"),
        # Tenant-qualified target for composite foreign keys into this table.
        UniqueConstraint("id", "organization_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(255))


class ExternalGroupMember(Base):
    """An external group's member list exactly as pushed by the provider."""

    __tablename__ = "external_group_member"
    __table_args__ = (
        Index("ix_external_group_member_external_user_id", "external_user_id"),
        # Group and user must belong to the membership's own tenant.
        ForeignKeyConstraint(
            ["external_group_id", "organization_id"],
            ["external_group.id", "external_group.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["external_user_id", "organization_id"],
            ["external_user.id", "external_user.organization_id"],
            ondelete="CASCADE",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    external_group_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    external_user_id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)


class ExternalGroupMapping(Base, TimestampMixin):
    """Admin-authored M:N link projecting an external group into a Tracecat group."""

    __tablename__ = "external_group_mapping"
    __table_args__ = (
        UniqueConstraint("external_group_id", "group_id"),
        # Both ends must belong to the mapping's own tenant, not merely exist.
        ForeignKeyConstraint(
            ["external_group_id", "organization_id"],
            ["external_group.id", "external_group.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["group_id", "organization_id"],
            ["group.id", "group.organization_id"],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    external_group_id: Mapped[uuid.UUID] = mapped_column(UUID, index=True)
    group_id: Mapped[uuid.UUID] = mapped_column(UUID, index=True)


# One effective person per target group; shadow membership has no added_at.
# An IdP group supplies membership in a Tracecat group; admission to the
# organization is a precondition, so deprovisioned users reach nothing.
_group_member_paths = union_all(
    select(GroupMember.group_id, GroupMember.user_id, GroupMember.added_at),
    select(
        ExternalGroupMapping.group_id, ExternalUser.user_id, null().label("added_at")
    )
    .join_from(
        ExternalGroupMapping,
        ExternalGroupMember,
        ExternalGroupMember.external_group_id == ExternalGroupMapping.external_group_id,
    )
    .join(ExternalUser, ExternalUser.id == ExternalGroupMember.external_user_id)
    .join(
        OrganizationMembership,
        and_(
            OrganizationMembership.user_id == ExternalUser.user_id,
            OrganizationMembership.organization_id == ExternalUser.organization_id,
        ),
    )
    .where(ExternalUser.active),
).subquery("group_member_paths")
effective_group_members = (
    select(
        _group_member_paths.c.group_id,
        _group_member_paths.c.user_id,
        func.max(_group_member_paths.c.added_at).label("added_at"),
    )
    .group_by(_group_member_paths.c.group_id, _group_member_paths.c.user_id)
    .subquery("effective_group_members")
)


# Workspace membership is derived, never stored: a user is present in a
# workspace iff they hold a role path there, directly or through a group. An
# org-wide workspace-level role (no org:* scope) reaches every workspace. This
# is the single source of that policy; read it rather than re-deriving it.
# type_coerce strips the source columns' foreign keys: the composite one to
# organization_membership would otherwise propagate into the subquery and the
# mapper would try to resolve it as a real table.
_holds_no_org_scope_user = ~exists().where(
    RoleScope.role_id == UserRoleAssignment.role_id,
    RoleScope.scope_id == Scope.id,
    Scope.name.startswith("org:"),
)
_holds_no_org_scope_group = ~exists().where(
    RoleScope.role_id == GroupRoleAssignment.role_id,
    RoleScope.scope_id == Scope.id,
    Scope.name.startswith("org:"),
)


def _user_path(workspace_id: QueryableAttribute[Any], *, org_wide: bool) -> Select[Any]:
    """One direct-assignment arm of ``_role_paths``."""
    return select(
        type_coerce(UserRoleAssignment.user_id, UUID).label("user_id"),
        type_coerce(UserRoleAssignment.organization_id, UUID).label("organization_id"),
        type_coerce(workspace_id, UUID).label("workspace_id"),
        type_coerce(UserRoleAssignment.role_id, UUID).label("role_id"),
        cast(null(), UUID).label("group_id"),
        literal(False).label("via_group"),
        literal(org_wide).label("org_wide"),
    )


def _group_path(
    workspace_id: QueryableAttribute[Any], *, org_wide: bool
) -> Select[Any]:
    """One group-assignment arm of ``_role_paths``."""
    return select(
        type_coerce(effective_group_members.c.user_id, UUID).label("user_id"),
        type_coerce(GroupRoleAssignment.organization_id, UUID).label("organization_id"),
        type_coerce(workspace_id, UUID).label("workspace_id"),
        type_coerce(GroupRoleAssignment.role_id, UUID).label("role_id"),
        type_coerce(GroupRoleAssignment.group_id, UUID).label("group_id"),
        literal(True).label("via_group"),
        literal(org_wide).label("org_wide"),
    ).join_from(
        GroupRoleAssignment,
        effective_group_members,
        effective_group_members.c.group_id == GroupRoleAssignment.group_id,
    )


_role_paths = union_all(
    _user_path(UserRoleAssignment.workspace_id, org_wide=False).where(
        UserRoleAssignment.workspace_id.is_not(None)
    ),
    # Manual and IdP group members reach roles by the same path.
    _group_path(GroupRoleAssignment.workspace_id, org_wide=False).where(
        GroupRoleAssignment.workspace_id.is_not(None)
    ),
    _user_path(Workspace.id, org_wide=True)
    .join(Workspace, Workspace.organization_id == UserRoleAssignment.organization_id)
    .where(UserRoleAssignment.workspace_id.is_(None), _holds_no_org_scope_user),
    _group_path(Workspace.id, org_wide=True)
    .join(Workspace, Workspace.organization_id == GroupRoleAssignment.organization_id)
    .where(GroupRoleAssignment.workspace_id.is_(None), _holds_no_org_scope_group),
).subquery("role_paths")

# Workspace rows only: org presence is the stored OrganizationMembership row.
membership_select = (
    select(
        _role_paths.c.user_id,
        _role_paths.c.organization_id,
        _role_paths.c.workspace_id,
    )
    .where(_role_paths.c.workspace_id.is_not(None))
    .distinct()
    .subquery("membership_derived")
)


class Membership(Base):
    """Read-only workspace membership derived from role assignments."""

    __table__ = membership_select
    __mapper_args__ = {
        "primary_key": [
            membership_select.c.user_id,
            membership_select.c.organization_id,
            membership_select.c.workspace_id,
        ]
    }

    user_id: Mapped[uuid.UUID]
    organization_id: Mapped[uuid.UUID]
    workspace_id: Mapped[uuid.UUID]


# Physical workspace link table the app no longer reads (since 1.4.0) or
# writes. User deletion still clears old rows for the FK; a follow-up drops it.
class LegacyMembership(Base):
    __tablename__ = "membership"
    __table_args__ = (
        Index("ix_membership_workspace_id", "workspace_id"),
        Index("ix_membership_workspace_user", "workspace_id", "user_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("user.id"), primary_key=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID, ForeignKey("workspace.id", ondelete="CASCADE"), primary_key=True
    )
