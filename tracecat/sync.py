"""Sync services for Git repositories."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import ValidationError


class PushStatus(StrEnum):
    """Status of a push/commit operation."""

    COMMITTED = "committed"
    NO_OP = "no_op"


@dataclass(frozen=True)
class PullOptions:
    """Options controlling pull/checkout behavior."""

    commit_sha: str | None = None
    """Specific commit SHA to pull from"""

    paths: list[str] | None = None
    """Subset of paths, if supported"""

    depth: int | None = 1
    """Shallow clone depth; None for full"""

    lfs: bool = False
    """Fetch LFS objects if needed"""

    dry_run: bool = False
    """Validate only, don't perform actual import"""

    catalog_mappings: Mapping[UUID, UUID] = field(default_factory=dict)
    """Explicit source-to-target catalog choices for ambiguous model references."""

    mcp_integration_mappings: Mapping[UUID, UUID] = field(default_factory=dict)
    """Explicit source-to-target MCP integration choices for unresolved references."""

    secret_store_mappings: Mapping[str, UUID | None] = field(default_factory=dict)
    """Explicit target stores for AWS-backed secrets; ``None`` leaves them unlinked."""


@dataclass(frozen=True)
class CommitInfo:
    """Result of a push/commit operation."""

    status: PushStatus
    """Outcome status for the push operation."""

    sha: str | None
    """SHA of the commit; None for no-op pushes."""

    ref: str
    """Resolved ref after push (e.g., branch)"""

    base_ref: str
    """Resolved base branch used for branch creation and PR operations."""

    pr_url: str | None = None
    """Created or reused pull request URL if available."""

    pr_number: int | None = None
    """Created or reused pull request number if available."""

    pr_reused: bool = False
    """Whether an existing PR was reused instead of creating a new one."""

    message: str = ""
    """Human-readable summary of the push outcome."""


@dataclass(frozen=True)
class PullDiagnostic:
    """Diagnostic information about workflow import issues."""

    workflow_path: str
    """Path to the workflow file in repository"""

    workflow_title: str | None
    """Title of the workflow, if parseable"""

    error_type: Literal[
        "conflict",
        "validation",
        "dependency",
        "parse",
        "github",
        "system",
        "transaction",
    ]
    """Type of error: 'conflict', 'validation', 'dependency', 'parse', 'github', 'system', 'transaction'"""

    message: str
    """Human-readable error message"""

    details: dict[str, Any]
    """Additional error details for debugging"""


@dataclass(frozen=True)
class CatalogMappingCandidate:
    """Target catalog model the user can choose for an imported source model."""

    catalog_id: UUID
    model_provider: str
    model_name: str
    provider_name: str
    model_display_name: str | None
    endpoint_hostname: str | None
    origin: Literal["platform", "organization", "custom_provider"]


@dataclass(frozen=True)
class CatalogMappingAffectedPreset:
    """Preset head or version whose source catalog id needs a target choice."""

    preset_slug: str
    preset_name: str
    version: int | None
    path: str


@dataclass(frozen=True)
class CatalogMappingAffectedWorkflow:
    """Workflow action whose source catalog id needs the same target choice."""

    workflow_source_id: str
    workflow_path: str
    workflow_title: str
    action_ref: str


type CatalogMappingRequirementReason = Literal[
    "ambiguous",
    "invalid_selection",
]


@dataclass(frozen=True)
class CatalogMappingRequirement:
    """Explicit catalog choice required before a workspace pull can proceed."""

    source_catalog_id: UUID
    model_provider: str
    model_name: str
    reason: CatalogMappingRequirementReason
    message: str
    candidates: list[CatalogMappingCandidate]
    affected_presets: list[CatalogMappingAffectedPreset]
    affected_workflows: list[CatalogMappingAffectedWorkflow]


@dataclass(frozen=True)
class McpIntegrationMappingCandidate:
    """Local MCP integration the user can choose for an imported source reference."""

    mcp_integration_id: UUID
    slug: str
    name: str
    server_type: str
    auth_type: str


@dataclass(frozen=True)
class McpIntegrationMappingAffectedPreset:
    """Preset head or version whose source MCP integration needs a target choice."""

    preset_slug: str
    preset_name: str
    version: int | None
    path: str


@dataclass(frozen=True)
class McpIntegrationMappingAffectedWorkflow:
    """Workflow action whose source MCP integration id needs a target choice."""

    workflow_source_id: str
    workflow_path: str
    workflow_title: str
    action_ref: str


type McpIntegrationMappingRequirementReason = Literal[
    "unresolved",
    "invalid_selection",
    "conflicting_metadata",
]


@dataclass(frozen=True)
class McpIntegrationMappingRequirement:
    """Explicit MCP integration choice required before a workspace pull proceeds."""

    source_mcp_integration_id: UUID
    slug: str | None
    name: str | None
    server_type: str | None
    auth_type: str | None
    reason: McpIntegrationMappingRequirementReason
    message: str
    candidates: list[McpIntegrationMappingCandidate]
    affected_presets: list[McpIntegrationMappingAffectedPreset]
    affected_workflows: list[McpIntegrationMappingAffectedWorkflow]


@dataclass(frozen=True)
class SecretStoreMappingCandidate:
    """Authorized store the user can choose for an imported store name."""

    store_id: UUID
    name: str
    region: str | None


@dataclass(frozen=True)
class SecretStoreMappingAffectedSecret:
    """AWS-backed secret that reads from an unmatched store name."""

    secret_name: str
    environment: str
    path: str


type SecretStoreMappingRequirementReason = Literal["unresolved", "invalid_selection"]


@dataclass(frozen=True)
class SecretStoreMappingRequirement:
    """Store name in the snapshot with no authorized match in this workspace.

    Unresolved names don't block the pull: their secrets import without a store.
    """

    source_store: str
    reason: SecretStoreMappingRequirementReason
    message: str
    candidates: list[SecretStoreMappingCandidate]
    affected_secrets: list[SecretStoreMappingAffectedSecret]


def serializable_validation_errors(
    errors: Sequence[Any],
) -> list[dict[str, Any]]:
    """Return Pydantic validation errors with non-serializable values stringified."""
    normalized: list[dict[str, Any]] = []
    for error in errors:
        safe_error = _json_safe(error)
        if isinstance(safe_error, dict):
            normalized.append(safe_error)
        else:
            normalized.append({"error": safe_error})
    return normalized


def validation_summary(exc: ValidationError) -> str:
    """Return a short `field: message` summary of a Pydantic validation error."""
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        message = error["msg"].removeprefix("Value error, ")
        if location := ".".join(str(item) for item in error["loc"]):
            parts.append(f"{location}: {message}")
        else:
            parts.append(message)
    return "; ".join(parts)


def _json_safe(value: Any) -> Any:
    """Convert nested diagnostic values to JSON-serializable primitives."""
    if isinstance(value, dict):
        return {str(key): _json_safe(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [_json_safe(inner) for inner in value]
    if isinstance(value, tuple):
        return [_json_safe(inner) for inner in value]
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    return str(value)


@dataclass(frozen=True)
class ResourcePullCount:
    """Per-resource pull counts for workspace sync imports."""

    found: int
    """Number of resources found in the repository snapshot."""

    imported: int
    """Number of resources imported into the workspace."""


@dataclass(frozen=True)
class SyncPreviewResource:
    """Displayable workspace sync resource included in a preview."""

    resource_type: str
    """Workspace sync resource type."""

    source_id: str
    """Stable Git source identifier for the resource."""

    name: str
    """Human-readable resource name."""

    path: str
    """Primary repository path for the resource."""


@dataclass(frozen=True)
class PullResourceDiff:
    """Text diff for one workspace-sync resource file."""

    resource_type: str
    """Workspace sync resource type."""

    source_id: str
    """Stable source identifier from the repository."""

    source_path: str
    """Repository path for the changed resource file."""

    change_type: Literal["added", "modified", "deleted"]
    """Whether sync would create, update, or delete a resource file.

    Pull is currently upsert-only: local resources absent from the incoming Git
    snapshot are left untouched, so dry-run diffs do not report deletions.
    Pull diffs report ``added`` only for files of a new resource. A file added
    to or removed from an existing resource, such as a workflow script file,
    is reported as ``modified``.
    """

    title: str | None
    """Human-readable resource label when available."""

    diff: str
    """Unified text diff between current and target resource file content."""

    truncated: bool = False
    """Whether the diff was shortened for response size."""


def first_diff_per_resource(
    diffs: Sequence[PullResourceDiff],
) -> dict[tuple[str, str], PullResourceDiff]:
    """Return one diff per ``(resource_type, source_id)``, in order.

    Diffs are per file, and a workflow with scripts or a skill has several
    files. Every file of a resource in a pull diff has the same change type,
    so its first diff speaks for the whole resource.
    """
    first: dict[tuple[str, str], PullResourceDiff] = {}
    for diff in diffs:
        first.setdefault((diff.resource_type, diff.source_id), diff)
    return first


@dataclass(frozen=True)
class PullResult:
    """Result of a pull operation with atomic guarantees."""

    success: bool
    """Whether the entire pull operation succeeded"""

    commit_sha: str
    """The commit SHA that was pulled from"""

    workflows_found: int
    """Total number of workflow definitions found"""

    workflows_imported: int
    """Number of workflows actually imported (0 if failed, equals found if success)"""

    diagnostics: list[PullDiagnostic]
    """List of issues found (empty if success)"""

    message: str
    """Summary message about the operation"""

    resource_counts: dict[str, ResourcePullCount] | None = None
    """Optional per-resource counts for workspace-level sync operations."""

    resource_diffs: list[PullResourceDiff] | None = None
    """Optional changed resource file diffs for dry-run pull previews."""

    files: list[str] | None = None
    """Optional repository-relative files included in a pull preview."""

    resources: list[SyncPreviewResource] | None = None
    """Optional displayable resources included in a pull preview."""

    library_skill_installs: list[str] = field(default_factory=list)
    skipped_managed: list[str] = field(default_factory=list)
    """Repository paths skipped because they would change a managed resource."""
    """Library slugs to install in a preview, or newly installed by a successful pull."""

    warnings: list[PullDiagnostic] = field(default_factory=list)
    """Problems that do not block the pull but leave the user something to fix,
    such as a trigger binding whose target is missing and is skipped."""

    catalog_mapping_requirements: list[CatalogMappingRequirement] | None = None
    """Target model choices required before this pull can be previewed or applied."""

    mcp_integration_mapping_requirements: (
        list[McpIntegrationMappingRequirement] | None
    ) = None
    """MCP integration choices required before this pull can be previewed or applied."""

    secret_store_mapping_requirements: list[SecretStoreMappingRequirement] | None = None
    """Store names without an authorized match; their secrets import unlinked."""
