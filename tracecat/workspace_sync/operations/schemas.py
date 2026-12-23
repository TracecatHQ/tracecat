"""HTTP contracts and persisted documents for durable workspace synchronization."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tracecat.sync import CommitInfo, PullResourceDiff, PullResult
from tracecat.workflow.store.schemas import (
    WorkflowSyncPullRequest,
    validate_short_branch_name,
)
from tracecat.workspace_sync.operations.types import (
    SyncDirection,
    SyncStage,
    SyncStatus,
)
from tracecat.workspace_sync.schemas import (
    WorkspaceProjection,
    WorkspaceRemoteSnapshot,
    WorkspaceSyncExportPreview,
    WorkspaceSyncExportRequest,
    strip_legacy_case_types_from_manifest,
)


class SyncOperationCreate(BaseModel):
    """Start a preview; reuse the client-generated ID after a lost response."""

    model_config = ConfigDict(extra="forbid")
    id: uuid.UUID
    direction: SyncDirection
    push: WorkspaceSyncExportRequest | None = Field(default=None)
    pull: WorkflowSyncPullRequest | None = Field(default=None)
    compare_ref: str | None = Field(default=None)

    @model_validator(mode="after")
    def validate_direction(self) -> "SyncOperationCreate":
        if self.direction == "push" and (self.push is None or self.pull is not None):
            raise ValueError("Push requires push inputs only")
        if self.direction == "pull" and (self.pull is None or self.push is not None):
            raise ValueError("Pull requires pull inputs only")
        return self


class SyncPushApplyOverrides(BaseModel):
    """Push delivery options that may change after preview without altering its diff."""

    model_config = ConfigDict(extra="forbid")
    message: str | None = Field(
        default=None,
        min_length=1,
        description="Updated commit message for the push.",
    )
    branch: str | None = Field(
        default=None,
        min_length=1,
        description="Updated target branch name when creating a new branch from the previewed base.",
    )
    create_pr: bool | None = Field(
        default=None,
        description="Updated pull/merge request preference for the push.",
    )

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message cannot be empty or whitespace")
        return cleaned

    @field_validator("branch")
    @classmethod
    def validate_branch(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("branch cannot be empty or whitespace")
        return validate_short_branch_name(cleaned, field_name="branch")


class SyncOperationCommand(BaseModel):
    """Repeat the same command ID and reviewed revisions after a lost response."""

    model_config = ConfigDict(extra="forbid")
    command_id: uuid.UUID
    preview_revision: int = Field(ge=0)
    state_revision: int = Field(ge=0)
    push: SyncPushApplyOverrides | None = Field(
        default=None,
        description="Optional push delivery overrides (commit message, new branch name, PR mode).",
    )


class SyncOperationError(BaseModel):
    """Expected operation conflict and diff lookup failures."""

    detail: str


class SyncPushResult(BaseModel):
    """Compact durable push receipt; file details stay in paginated artifacts."""

    commit: CommitInfo


class SyncOperationRead(BaseModel):
    """Small polling response, independent of the number of synced files."""

    id: uuid.UUID
    direction: SyncDirection
    status: SyncStatus
    stage: SyncStage
    created_at: datetime
    expires_at: datetime
    commit_sha: str | None = Field(default=None)
    error: str | None = Field(default=None)
    preview: WorkspaceSyncExportPreview | PullResult | None = Field(default=None)
    result: SyncPushResult | PullResult | None = Field(default=None)
    diff_count: int = Field(default=0)
    can_retry: bool = Field(default=False)
    data_applied: bool = Field(default=False)
    inputs: SyncOperationCreate
    preview_revision: int = Field(default=0)
    state_revision: int = Field(default=0)


class SyncDiffPage(BaseModel):
    """A stable page of diff metadata; file text is fetched separately."""

    items: list[PullResourceDiff]
    next_cursor: str | None = Field(default=None)


class PreparedSync(BaseModel):
    """Immutable object-storage artifact reused by confirmation and retries."""

    projection: WorkspaceProjection | None = Field(default=None)
    snapshot: WorkspaceRemoteSnapshot | None = Field(default=None)
    preview: WorkspaceSyncExportPreview | PullResult
    secret_store_fingerprint: str | None = Field(default=None)
    mcp_target_fingerprint: str | None = Field(default=None)
    catalog_target_fingerprint: str | None = Field(default=None)
    workspace_fingerprint: str
    repository_fingerprint: str
    compare_ref: str
    compare_sha: str
    target_exists: bool = Field(default=True)
    delete_roots: list[str] = Field(default_factory=list)
    package_include: str | None = Field(
        default=None,
        description="Include file text of a managed resources package push.",
    )


class StoredSyncArtifact(BaseModel):
    """Private durable envelope including fields excluded from Git serialization."""

    prepared: PreparedSync
    snapshot_skill_contents: dict[str, dict[str, str]] = Field(default_factory=dict)
    projection_skill_contents: dict[str, dict[str, str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def strip_legacy_case_types(cls, value: object) -> object:
        if not isinstance(value, dict) or not isinstance(
            prepared := value.get("prepared"), dict
        ):
            return value
        for key in ("projection", "snapshot"):
            if not isinstance(source := prepared.get(key), dict):
                continue
            if isinstance(paths := source.get("paths"), dict):
                paths.pop("case_type", None)
            if isinstance(manifest := source.get("manifest"), dict):
                strip_legacy_case_types_from_manifest(manifest)
            if isinstance(targets := source.get("mapping_targets"), list):
                source["mapping_targets"] = [
                    target
                    for target in targets
                    if not (
                        isinstance(target, dict)
                        and target.get("resource_type") == "case_type"
                    )
                ]
        return value
