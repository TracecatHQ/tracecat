from __future__ import annotations

import uuid
from typing import NotRequired, Self, TypedDict

from pydantic import EmailStr, Field, computed_field, field_validator, model_validator

from tracecat import config
from tracecat.cases.enums import CaseClosureProperty, CaseCommentTab, CaseListLayout
from tracecat.core.schemas import Schema
from tracecat.git.constants import GIT_SSH_URL_REGEX
from tracecat.identifiers import OrganizationID, UserID, WorkspaceID
from tracecat.workspace_sync.enums import VcsProvider

# === Workspace === #


# DTO
class WorkspaceSettings(TypedDict):
    git_provider: NotRequired[VcsProvider | None]
    git_repo_url: NotRequired[str | None]
    workflow_unlimited_timeout_enabled: NotRequired[bool | None]
    workflow_default_timeout_seconds: NotRequired[int | None]
    allowed_attachment_extensions: NotRequired[list[str] | None]
    allowed_attachment_mime_types: NotRequired[list[str] | None]
    validate_attachment_magic_number: NotRequired[bool | None]
    close_sub_cases_with_parent: NotRequired[bool | None]
    default_case_layout: NotRequired[CaseListLayout | None]
    default_case_view_id: NotRequired[str | None]
    default_run_view_id: NotRequired[str | None]
    default_session_view_id: NotRequired[str | None]
    case_comment_tabs: NotRequired[list[CaseCommentTab] | None]
    case_closure_required_properties: NotRequired[list[CaseClosureProperty] | None]


# Schema
class WorkspaceSettingsRead(Schema):
    git_provider: VcsProvider | None = None
    git_repo_url: str | None = None
    workflow_unlimited_timeout_enabled: bool | None = None
    workflow_default_timeout_seconds: int | None = None
    allowed_attachment_extensions: list[str] | None = None
    allowed_attachment_mime_types: list[str] | None = None
    validate_attachment_magic_number: bool | None = None
    close_sub_cases_with_parent: bool | None = None
    default_case_layout: CaseListLayout | None = None
    default_case_view_id: str | None = Field(default=None)
    default_run_view_id: str | None = Field(default=None)
    default_session_view_id: str | None = Field(default=None)
    case_comment_tabs: list[CaseCommentTab] | None = None
    case_closure_required_properties: list[CaseClosureProperty] | None = Field(
        default=None
    )

    @computed_field
    @property
    def effective_allowed_attachment_extensions(self) -> list[str]:
        """Returns workspace-specific extensions if set, otherwise system defaults."""
        if self.allowed_attachment_extensions is not None:
            return self.allowed_attachment_extensions
        return sorted(config.TRACECAT__ALLOWED_ATTACHMENT_EXTENSIONS)

    @computed_field
    @property
    def effective_allowed_attachment_mime_types(self) -> list[str]:
        """Returns workspace-specific MIME types if set, otherwise system defaults."""
        if self.allowed_attachment_mime_types is not None:
            return self.allowed_attachment_mime_types
        return sorted(config.TRACECAT__ALLOWED_ATTACHMENT_MIME_TYPES)


class WorkspaceSettingsUpdate(Schema):
    git_provider: VcsProvider | None = None
    git_repo_url: str | None = None
    workflow_unlimited_timeout_enabled: bool | None = Field(
        default=None,
        description="Allow workflows to run indefinitely without timeout constraints. When enabled, individual workflow timeout settings are ignored.",
    )
    workflow_default_timeout_seconds: int | None = Field(
        default=None,
        ge=0,
        description="Default timeout in seconds for workflows in this workspace. Must be greater than or equal to 0.",
    )
    allowed_attachment_extensions: list[str] | None = Field(
        default=None,
        description="Allowed file extensions for attachments (e.g., ['.pdf', '.docx']). Overrides global defaults.",
    )
    allowed_attachment_mime_types: list[str] | None = Field(
        default=None,
        description="Allowed MIME types for attachments (e.g., ['application/pdf', 'image/jpeg']). Overrides global defaults.",
    )
    validate_attachment_magic_number: bool | None = Field(
        default=None,
        description="Whether to validate file content matches declared MIME type using magic number detection. Defaults to true for security.",
    )
    close_sub_cases_with_parent: bool | None = Field(
        default=None,
        description="Whether closing or resolving a parent case also closes its open sub-cases and fills their empty required-on-closure properties, fields, and dropdowns from the parent. Defaults to true.",
    )
    default_case_layout: CaseListLayout | None = Field(
        default=None,
        description="Case list layout members see until they pick their own: 'minimal' (grouped by status) or 'columns' (a flat table with column headers). Defaults to 'minimal'.",
    )
    default_case_view_id: str | None = Field(
        default=None,
        description="Built-in or workspace-shared case view ID opened by default when members visit Cases without a ?view= parameter. Null uses All cases.",
    )
    default_run_view_id: str | None = Field(
        default=None,
        description="Workspace-shared workflow run view ID opened by default when members visit Runs without a ?view= parameter. Null uses All runs.",
    )
    default_session_view_id: str | None = Field(
        default=None,
        description="Built-in or workspace-shared agent session view ID opened by default when members visit Sessions without a ?view= parameter. Null uses All sessions.",
    )
    case_comment_tabs: list[CaseCommentTab] | None = Field(
        default=None,
        description="Case detail tabs that also show the case comments below their content. The Comments tab always shows them. Defaults to none.",
    )
    case_closure_required_properties: list[CaseClosureProperty] | None = Field(
        default=None,
        description="Built-in case properties that must have a value before closing or resolving a case. Defaults to none.",
    )

    @model_validator(mode="after")
    def validate_bitbucket_cloud(self) -> Self:
        """Reject self-hosted URLs when selecting Bitbucket Cloud."""
        if self.git_provider is VcsProvider.BITBUCKET and self.git_repo_url:
            match = GIT_SSH_URL_REGEX.match(self.git_repo_url)
            if match and (
                match.group("host") != "bitbucket.org"
                or match.group("port")
                or len(match.group("path").split("/")) != 2
            ):
                raise ValueError(
                    "Bitbucket Cloud requires a bitbucket.org workspace/repository URL"
                )
        if self.git_provider is VcsProvider.BITBUCKET_DATA_CENTER and self.git_repo_url:
            match = GIT_SSH_URL_REGEX.match(self.git_repo_url)
            if match and (
                match.group("port") or len(match.group("path").split("/")) != 2
            ):
                raise ValueError(
                    "Use a project/repository URL; configure the port and context path in the organization instance URL"
                )
        return self

    @field_validator("git_repo_url", mode="before")
    @classmethod
    def validate_git_repo_url(cls, value: str | None) -> str | None:
        """Ensure workspace git repo URLs use the shared Git SSH format."""
        if value is None:
            return value

        if not GIT_SSH_URL_REGEX.match(value):
            raise ValueError(
                "Must be a valid Git SSH URL (e.g., git+ssh://<user>@github.com/org/repo.git)"
            )

        return value


# Params
class WorkspaceCreate(Schema):
    name: str = Field(..., min_length=1, max_length=100)
    settings: WorkspaceSettingsUpdate | None = None
    organization_id: OrganizationID | None = None


class WorkspaceUpdate(Schema):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    settings: WorkspaceSettingsUpdate | None = None
    default_agent_preset_id: uuid.UUID | None = Field(
        default=None,
        description="Default agent preset for this workspace. Set to null to clear.",
    )


class WorkspaceSearch(Schema):
    name: str | None = None


# Responses
class WorkspaceReadMinimal(Schema):
    id: WorkspaceID
    name: str


class WorkspaceAssignee(Schema):
    user_id: UserID
    first_name: str | None
    last_name: str | None
    email: EmailStr


class WorkspaceMember(Schema):
    user_id: UserID
    first_name: str | None
    last_name: str | None
    email: EmailStr
    role_name: str
    # Group-derived roles are managed in org settings, not here.
    via_group: bool
    mfa_enabled: bool | None = Field(
        default=None,
        description=(
            "Whether the workspace member has a security key enrolled. Null for "
            "callers who cannot manage workspace members."
        ),
    )


class WorkspaceRead(Schema):
    id: WorkspaceID
    name: str
    default_agent_preset_id: uuid.UUID | None = Field(default=None)
    settings: WorkspaceSettingsRead | None = None
    organization_id: OrganizationID
    unsafe_disable_secret_error_withholding_allowed: bool = Field(
        default=False,
        description=(
            "Whether the organization lets this workspace's actions opt into "
            "showing original error details when secrets are in scope."
        ),
    )


WorkspaceSettingsRead.model_rebuild()
WorkspaceSettingsUpdate.model_rebuild()


# === Membership === #
class WorkspaceMembershipCreate(Schema):
    user_id: UserID


class WorkspaceMembershipRead(Schema):
    user_id: UserID
    workspace_id: WorkspaceID
