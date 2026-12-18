"""Schemas for workspace VCS import/export."""

from __future__ import annotations

import json
import re
import uuid
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StringConstraints,
    Tag,
    computed_field,
    field_validator,
    model_validator,
)

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.common.types import read_enable_thinking_as_reasoning_effort
from tracecat.agent.preset.schemas import INHERITED_MODEL_SENTINEL
from tracecat.case_types.schemas import (
    CaseTypeDefinition,
    CaseTypeTask,
    CaseTypeTaskGroup,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    anchor_kind,
    canonical_change_field,
)
from tracecat.cases.enums import CaseClosureProperty, CaseEventType
from tracecat.cases.schemas import (
    CASE_TYPE_ICON_COLOR_DOC,
    CASE_TYPE_ICON_DOC,
    CASE_TYPE_NAME_MAX_LENGTH,
    CaseTypeIcon,
    CaseTypeIconColor,
)
from tracecat.dsl.common import DSLInput
from tracecat.query.filters import Filter
from tracecat.response_actions.refs import ResponseActionRef
from tracecat.response_actions.schemas import (
    LUCIDE_ICON_PREFIX,
    ResponseActionClassification,
    ResponseActionIcon,
    ResponseActionIconColor,
)
from tracecat.secrets.enums import SecretSource, SecretType, is_external_source
from tracecat.secrets.schemas import (
    AWS_SECRET_ID_PATTERN,
    EXPRESSION_SECRET_NAME_PATTERN,
    SecretKeyMapping,
)
from tracecat.sync import CommitInfo, PullResourceDiff
from tracecat.triggers.enums import (
    EventSourceKind,
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
)
from tracecat.triggers.schemas import (
    AwsSnsManagedSourceConfig,
    AwsSnsSourceConfig,
    EventSourceConfig,
)
from tracecat.workflow.store.schemas import (
    RemoteCaseTrigger,
    RemoteForm,
    RemoteWebhook,
    RemoteWorkflowSchedule,
    RemoteWorkflowTag,
    WorkflowDslPublishResult,
)
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.types import (
    ResourcePathMap,
    SyncMappingTarget,
    WorkflowExportCode,
    WorkflowExportStage,
)

MANIFEST_FILENAME = "tracecat.json"
WORKFLOW_ROOT = "workflows"
AGENT_PRESET_ROOT = "agent_presets"
SKILL_ROOT = "skills"
TABLE_ROOT = "tables"
CASE_TAG_ROOT = "case_tags"
CASE_FIELD_ROOT = "case_fields"
CASE_DROPDOWN_ROOT = "case_dropdowns"
CASE_CLOSURE_REQUIREMENTS_ROOT = "case_closure_requirements"
CASE_DURATION_ROOT = "case_durations"
VARIABLE_ROOT = "variables"
SECRET_METADATA_ROOT = "secret_metadata"
RESPONSE_ACTION_ROOT = "response_actions"
CASE_TYPE_ROOT = "case_types"
TRIGGER_ROOT = "triggers"
EVENT_SOURCE_ROOT = "event_sources"
WORKFLOW_DEFINITION_FILENAME = "definition.yml"


class WorkspaceManifestResources(BaseModel):
    """Repository root directory for each synced resource type."""

    model_config = ConfigDict(extra="forbid")

    workflows: str = Field(
        default=f"{WORKFLOW_ROOT}/",
        description="Repository-relative root directory for workflow files.",
    )
    agent_presets: str = Field(
        default=f"{AGENT_PRESET_ROOT}/",
        description="Repository-relative root directory for agent preset files.",
    )
    skills: str = Field(
        default=f"{SKILL_ROOT}/",
        description="Repository-relative root directory for skill files.",
    )
    tables: str = Field(
        default=f"{TABLE_ROOT}/",
        description="Repository-relative root directory for table files.",
    )
    case_tags: str = Field(
        default=f"{CASE_TAG_ROOT}/",
        description="Repository-relative root directory for case tag files.",
    )
    case_fields: str = Field(
        default=f"{CASE_FIELD_ROOT}/",
        description="Repository-relative root directory for case field files.",
    )
    case_dropdowns: str = Field(
        default=f"{CASE_DROPDOWN_ROOT}/",
        description="Repository-relative root directory for case dropdown files.",
    )
    case_closure_requirements: str = Field(
        default=f"{CASE_CLOSURE_REQUIREMENTS_ROOT}/",
        description="Repository-relative directory for the case closure settings file.",
    )
    case_durations: str = Field(
        default=f"{CASE_DURATION_ROOT}/",
        description="Repository-relative root directory for case duration files.",
    )
    variables: str = Field(
        default=f"{VARIABLE_ROOT}/",
        description="Repository-relative root directory for variable files.",
    )
    secret_metadata: str = Field(
        default=f"{SECRET_METADATA_ROOT}/",
        description="Repository-relative root directory for secret metadata files.",
    )
    response_actions: str = Field(
        default=f"{RESPONSE_ACTION_ROOT}/",
        description="Repository-relative root directory for response action files.",
    )
    case_types: str = Field(
        default=f"{CASE_TYPE_ROOT}/",
        description="Repository-relative root directory for case type files.",
    )
    triggers: str = Field(
        default=f"{TRIGGER_ROOT}/",
        description="Repository-relative root directory for trigger files.",
    )
    event_sources: str = Field(
        default=f"{EVENT_SOURCE_ROOT}/",
        description="Repository-relative root directory for event source files.",
    )


class PackageResourceEntry(BaseModel):
    """One resource recorded in a managed resources package manifest."""

    model_config = ConfigDict(extra="forbid")

    resource_type: SyncResourceType = Field(description="Kind of resource.")
    source_id: str = Field(min_length=1, description="Stable Git source id.")


class PackageRegistryRequirement(BaseModel):
    """A custom registry repository version that a package's actions need."""

    model_config = ConfigDict(extra="forbid")

    origin: str = Field(min_length=1, description="Registry repository origin.")
    version: str = Field(min_length=1, description="Registry version string.")
    commit_sha: str | None = Field(
        default=None, description="Git commit of the registry version, if any."
    )
    actions: list[str] = Field(
        default_factory=list,
        description="Fully qualified action names the package uses from it.",
    )


class WorkspacePackageManifest(BaseModel):
    """What a managed resources package export contains and needs."""

    model_config = ConfigDict(extra="forbid")

    explicit: list[PackageResourceEntry] = Field(
        default_factory=list,
        description="Resources matched by the include file.",
    )
    implied: list[PackageResourceEntry] = Field(
        default_factory=list,
        description="Dependencies of explicit resources, included automatically.",
    )
    registry: list[PackageRegistryRequirement] = Field(
        default_factory=list,
        description="Custom registry versions the packaged actions resolve to.",
    )


class WorkspaceManifest(BaseModel):
    """Top-level ``tracecat.json`` describing a workspace sync repository."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[2] = Field(default=2, description="Manifest schema version.")
    resources: WorkspaceManifestResources = Field(
        default_factory=WorkspaceManifestResources,
        description="Per-resource-type repository root directories.",
    )
    # Optional, so ordinary v2 manifests stay valid and serialize unchanged:
    # canonical JSON omits null fields.
    package: WorkspacePackageManifest | None = Field(
        default=None,
        description="Managed resources package metadata, on package exports only.",
    )


def workspace_manifest_from_json(content: str) -> WorkspaceManifest:
    """Parse the current head-only workspace format."""

    raw = json.loads(content)
    if not isinstance(raw, dict) or raw.get("version") != 2:
        raise ValueError(
            "This Git repository uses an outdated workspace format. "
            "Pull no longer supports versions/ repositories; run a new Push "
            "from an updated Tracecat instance to reconcile it."
        )
    return WorkspaceManifest.model_validate(raw)


def manifest_resource_roots(manifest: WorkspaceManifest) -> tuple[str, ...]:
    """Return normalized manifest resource roots."""
    return tuple(
        root.strip("/")
        for root in manifest.resources.model_dump(mode="json").values()
        if root.strip("/")
    )


def normalize_workflow_source_id(value: str) -> str:
    """Trim the whitespace and slashes a workflow ``id`` is stored without."""
    return value.strip().strip("/")


class WorkflowResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a workflow resource."""

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["workflow"] = Field(
        default="workflow", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the workflow; its path does not.",
    )
    alias: str | None = Field(
        default=None,
        description="Optional human-friendly alias used for cross-references.",
    )
    folder_path: str | None = Field(
        default=None,
        description="Workspace folder the workflow lives under, if any.",
    )
    tags: list[RemoteWorkflowTag] | None = Field(
        default=None,
        description="Workflow tags, or ``None`` when tags are not synced.",
    )
    schedules: list[RemoteWorkflowSchedule] | None = Field(
        default=None,
        description="Workflow schedules, or ``None`` when schedules are not synced.",
    )
    webhook: RemoteWebhook | None = Field(
        default=None,
        description="Inbound webhook trigger config, if the workflow has one.",
    )
    case_trigger: RemoteCaseTrigger | None = Field(
        default=None,
        description="Case-event trigger config, if the workflow has one.",
    )
    form: RemoteForm | None = Field(
        default=None,
        description="Form config and status, if the workflow has a configured form.",
    )
    definition: DSLInput = Field(
        description="The workflow DSL: the executable graph and its metadata.",
    )

    @field_validator("id")
    @classmethod
    def validate_source_id(cls, value: str) -> str:
        """Require the workflow id to be a non-empty single path segment."""
        cleaned = normalize_workflow_source_id(value)
        if not cleaned:
            raise ValueError("workflow source id cannot be empty")
        if "/" in cleaned or "\\" in cleaned:
            raise ValueError("workflow source id must be a single path segment")
        return cleaned


class AgentPresetSkillBinding(BaseModel):
    """Portable head-to-head reference from an agent preset to a skill."""

    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=1, description="Slug of the referenced skill.")


class AgentPresetSubagentRef(BaseModel):
    """Reference from an agent preset to another preset used as a subagent."""

    model_config = ConfigDict(extra="forbid")

    slug: str = Field(
        min_length=1, description="Slug of the preset used as a subagent."
    )
    name: str | None = Field(
        default=None, description="Optional runtime alias for the subagent."
    )
    description: str | None = Field(
        default=None, description="Optional runtime description for the subagent."
    )
    max_turns: int | None = Field(
        default=None,
        ge=1,
        description="Optional maximum turns for the subagent.",
    )


class McpIntegrationHint(BaseModel):
    """Portable identity hint for best-effort MCP integration correlation."""

    model_config = ConfigDict(extra="allow")

    slug: str = Field(min_length=1, description="Source MCP integration slug.")
    server_type: str = Field(description="Source MCP server type.")
    auth_type: str = Field(description="Source MCP authentication type.")
    name: str | None = Field(
        default=None,
        description="Source MCP integration display name.",
    )


class AgentPresetResourceSpec(BaseModel):
    """Canonical Git-owned desired state for an agent preset."""

    model_config = ConfigDict(extra="allow")

    version: Literal[2] = Field(default=2, description="Spec schema version.")
    type: Literal["agent_preset"] = Field(
        default="agent_preset", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the preset; its path does not.",
    )
    slug: str = Field(
        min_length=1, description="Unique preset slug used for cross-references."
    )
    name: str = Field(min_length=1, description="Human-readable preset name.")
    use_in_chat: bool | None = Field(
        default=None,
        description="Whether the preset appears in chat mentions. Omit to preserve local state.",
    )
    is_workspace_default: bool | None = Field(
        default=None,
        description="Whether this preset is the workspace default. Omit to preserve local state.",
    )
    folder_path: str | None = Field(
        default=None, description="Workspace folder the preset lives under, if any."
    )
    tags: list[str] = Field(default_factory=list, description="Free-form preset tags.")
    instructions: str | None = Field(
        default=None,
        description="System prompt / instructions for the agent.",
    )
    tool_approvals: dict[str, Any] = Field(
        default_factory=dict,
        description="Per-tool approval policy keyed by tool name.",
    )
    actions: list[str] = Field(
        default_factory=list,
        description="Registry action names the agent may call.",
    )
    skills: list[AgentPresetSkillBinding] = Field(
        default_factory=list,
        description="Skill heads bound to this preset head.",
    )
    subagents: list[AgentPresetSubagentRef] = Field(
        default_factory=list,
        description="Preset heads invoked as subagents.",
    )
    inherit_default_model: bool = Field(
        default=False,
        # Pinned presets omit the key, so existing sync repos see no diff.
        exclude_if=lambda value: not value,
        description="Whether this preset inherits the workspace/organization default model.",
    )
    catalog_id: uuid.UUID | None = Field(
        default=None,
        description="Source model catalog entry id, if model is catalog-backed.",
    )
    model_name: str | None = Field(
        default=None,
        description="Override model name, or ``None`` to inherit defaults.",
    )
    model_provider: str | None = Field(
        default=None,
        description="Override model provider, or ``None`` to inherit defaults.",
    )
    base_url: str | None = Field(
        default=None,
        description="Override provider base URL, if any.",
    )
    output_type: Any | None = Field(
        default=None,
        description="Structured output schema, if the agent returns structured data.",
    )
    namespaces: list[str] = Field(
        default_factory=list,
        description="Registry namespaces the agent's tools are drawn from.",
    )
    mcp_integrations: list[str] = Field(
        default_factory=list,
        description="Source MCP integration ids available to the agent.",
    )
    mcp_integration_hints: dict[uuid.UUID, McpIntegrationHint] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description="Portable identity hints keyed by source MCP integration id.",
    )
    retries: int = Field(
        default=3,
        ge=0,
        description="Maximum agent run retries.",
    )
    reasoning_effort: ReasoningLevel | None = Field(
        default=None,
        description="Reasoning effort agent runs request; null defaults to "
        "medium (rounded to nearest supported; off for non-reasoning).",
    )
    enable_internet_access: bool = Field(
        default=False,
        description="Whether the agent may access the internet.",
    )

    @model_validator(mode="before")
    @classmethod
    def drop_removed_library_skills(cls, data: object) -> object:
        """Discard the removed key so specs still in Git do not diff forever."""
        if isinstance(data, dict) and "library_skills" in data:
            return {k: v for k, v in data.items() if k != "library_skills"}
        return data

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: object) -> object:
        """Import specs written before ``reasoning_effort`` replaced the flag."""
        return read_enable_thinking_as_reasoning_effort(data)

    @computed_field(
        description="Deprecated: whether reasoning_effort is above off, for "
        "instances that read only this flag. Null, and so omitted from specs, "
        "when reasoning_effort is null."
    )
    @property
    def enable_thinking(self) -> bool | None:
        # A true flag would import back as high instead of the default (medium).
        if self.reasoning_effort is None:
            return None
        return self.reasoning_effort != ReasoningLevel.OFF

    @model_validator(mode="after")
    def validate_model_inheritance(self) -> AgentPresetResourceSpec:
        """Reject explicit model fields when inheriting, or the reserved sentinel when pinned."""
        if self.inherit_default_model and any(
            value is not None
            for value in (
                self.catalog_id,
                self.model_name,
                self.model_provider,
                self.base_url,
            )
        ):
            raise ValueError(
                "Agent preset spec with inherit_default_model=true cannot set "
                "catalog_id, model_name, model_provider, or base_url."
            )
        if (
            self.model_name == INHERITED_MODEL_SENTINEL
            or self.model_provider == INHERITED_MODEL_SENTINEL
        ):
            raise ValueError(
                f"{INHERITED_MODEL_SENTINEL!r} is reserved for inherited default models."
            )
        return self

    @model_validator(mode="after")
    def validate_mcp_integration_hints(self) -> AgentPresetResourceSpec:
        """Reject hints that do not describe an integration in this head."""
        integration_ids: set[uuid.UUID] = set()
        for integration in self.mcp_integrations:
            try:
                integration_ids.add(uuid.UUID(integration))
            except ValueError:
                continue
        if stale_ids := set(self.mcp_integration_hints) - integration_ids:
            formatted_ids = ", ".join(str(source_id) for source_id in sorted(stale_ids))
            raise ValueError(
                "MCP integration hints must reference ids in mcp_integrations: "
                f"{formatted_ids}"
            )
        return self


class SkillFileSpec(BaseModel):
    """One file belonging to a skill, identified by path and content hash."""

    model_config = ConfigDict(extra="allow")

    path: str = Field(min_length=1, description="Skill-relative file path.")
    sha256: str = Field(
        min_length=64,
        max_length=64,
        description="Hex-encoded SHA-256 of the file contents.",
    )
    encoding: Literal["base64"] | None = Field(
        default=None,
        description="Encoding used for non-text file contents in Git.",
    )


class SkillResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a published skill."""

    model_config = ConfigDict(extra="allow")

    version: Literal[2] = Field(default=2, description="Spec schema version.")
    type: Literal["skill"] = Field(
        default="skill", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the skill; its path does not.",
    )
    slug: str = Field(
        min_length=1, description="Unique skill slug used for cross-references."
    )
    name: str = Field(min_length=1, description="Human-readable skill name.")
    description: str | None = Field(
        default=None, description="Optional skill description."
    )
    files: list[SkillFileSpec] = Field(
        default_factory=list,
        description="Manifest of the skill's files and their content hashes.",
    )
    file_contents: dict[str, str] = Field(
        default_factory=dict,
        exclude=True,
        description="In-memory file contents keyed by path; excluded from serialization.",
    )


class TableColumnSpec(BaseModel):
    """Canonical Git-owned desired state for a single table column.

    Optional fields default to ``None`` so the YAML serializer (which omits
    null values) writes a minimal column definition: ``nullable`` appears only
    when the column is not nullable, and ``unique`` only when the column backs
    the table's unique index.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, description="Column name.")
    type: str = Field(min_length=1, description="SQL column type, lowercased.")
    nullable: bool | None = Field(
        default=None,
        description="``False`` when the column is not nullable; null means nullable.",
    )
    default: Any = Field(default=None, description="Optional default value.")
    options: list[str] | None = Field(
        default=None, description="Allowed values for select-style columns."
    )
    unique: bool | None = Field(
        default=None,
        description="``True`` when this column backs the table's unique index.",
    )


class TableResourceSpec(BaseModel):
    """Canonical Git-owned desired state for table metadata and schema only."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["table"] = Field(
        default="table", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the table; its path does not.",
    )
    name: str = Field(min_length=1, description="Table name.")
    folder_path: str | None = Field(
        default=None,
        description="Workspace folder the table lives under, if any.",
    )
    columns: list[TableColumnSpec] = Field(
        default_factory=list, description="Column definitions for the table schema."
    )


class CaseTagResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a case tag."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["case_tag"] = Field(
        default="case_tag", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the case tag; its path does not.",
    )
    name: str = Field(min_length=1, description="Case tag name.")
    color: str | None = Field(default=None, description="Optional display color.")


class CaseDropdownResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a case dropdown field."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["case_dropdown"] = Field(
        default="case_dropdown", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the dropdown; its path does not.",
    )
    name: str = Field(min_length=1, description="Case dropdown field name.")
    options: list[dict[str, Any]] = Field(
        default_factory=list, description="Dropdown option definitions."
    )
    is_ordered: bool = Field(
        default=False, description="Whether option order is significant."
    )
    icon_name: str | None = Field(default=None, description="Optional icon name.")
    position: int = Field(default=0, description="Display ordering position.")
    required_on_closure: bool | None = Field(
        default=None,
        description="Legacy per-definition closure requirement.",
    )


class CaseClosureRequirementsResourceSpec(BaseModel):
    """Workspace-wide case closure requirements keyed by Git source IDs."""

    model_config = ConfigDict(extra="forbid")

    id: Literal["_all"] = Field(default="_all", exclude=True)
    properties: list[CaseClosureProperty] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    dropdowns: list[str] = Field(default_factory=list)


class CaseDurationAnchorSpec(BaseModel):
    """Event boundary describing one end of a case duration."""

    model_config = ConfigDict(extra="forbid")

    event: CaseEventType = Field(
        description="Case event type that marks this boundary."
    )
    selection: CaseDurationAnchorSelection = Field(
        default=CaseDurationAnchorSelection.FIRST,
        description="Which matching event to pick (first or last).",
    )
    timestamp_path: str = Field(
        default="created_at",
        description="Path to the timestamp field on the selected event.",
    )
    field_filters: dict[str, Any] = Field(
        default_factory=dict,
        description="Field equality filters narrowing matching events.",
    )


class CaseDurationChangeAnchorSpec(CaseDurationChangeAnchor):
    """A field change boundary describing one end of a case duration.

    Tags and dropdowns are named by the ID their own sync file uses, so the
    file means the same in every workspace: ``tag:<tag ID>`` and
    ``dropdown:<dropdown ID>``. That ID is the tag's or dropdown's ref,
    unless it was renamed locally since it was last synced or its ref isn't
    path-safe. Import also accepts a ref. Options in a dropdown anchor's
    ``from_values`` and ``to_values`` are named by option ref. Other fields
    are written as change anchors write them.
    """

    @field_validator("field")
    @classmethod
    def validate_field(cls, value: str) -> str:
        kind, _, name = value.partition(":")
        if kind in ("tag", "dropdown"):
            if not name:
                raise ValueError(f"{kind}: needs a {kind} ID or ref")
            return value
        return canonical_change_field(value)


type CaseDurationAnchorSpecVariant = Annotated[
    Annotated[CaseDurationAnchorSpec, Tag("event")]
    | Annotated[CaseDurationChangeAnchorSpec, Tag("change")],
    Discriminator(anchor_kind),
]
"""An event boundary, or (version 2) a field change boundary with ``kind: change``."""


class CaseDurationResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a case duration metric.

    Version 1 anchors are event boundaries. Version 2 also allows change
    anchors (``kind: change``); a duration with no change anchor is still
    written as version 1. Once the one-off move to change anchors is done,
    event anchors on value changes are also stored as change anchors on
    import, but still export as the event anchors they came from, so such a
    version 1 file stays version 1. Change anchors are accepted on import
    only once that move is done.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1, 2] = Field(default=1, description="Spec schema version.")
    type: Literal["case_duration"] = Field(
        default="case_duration", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the duration; its path does not.",
    )
    name: str = Field(min_length=1, description="Case duration metric name.")
    description: str | None = Field(
        default=None, description="Optional metric description."
    )
    start: CaseDurationAnchorSpecVariant = Field(
        description="Event or field change boundary that starts the duration."
    )
    end: CaseDurationAnchorSpecVariant = Field(
        description="Event or field change boundary that ends the duration."
    )

    @model_validator(mode="after")
    def validate_version(self) -> CaseDurationResourceSpec:
        has_change_anchor = isinstance(
            self.start, CaseDurationChangeAnchor
        ) or isinstance(self.end, CaseDurationChangeAnchor)
        if has_change_anchor and self.version < 2:
            raise ValueError("Change anchors (kind: change) need version: 2")
        return self


def _validate_response_action_target(
    spec: ResponseActionCallSpec | ResponseActionResourceSpec,
) -> None:
    targets = [spec.action, spec.workflow_alias, spec.workflow_id, spec.agent]
    if sum(target is not None for target in targets) != 1:
        raise ValueError(
            "Set exactly one of action, workflow_alias, workflow_id or agent"
        )
    if spec.agent is None and spec.prompt is not None:
        raise ValueError("prompt applies to an agent only")
    if spec.agent is not None:
        if spec.prompt is None:
            raise ValueError("An agent needs a prompt")
        if spec.args:
            raise ValueError("An agent takes a prompt, not args")


class ResponseActionCallSpec(BaseModel):
    """A workflow, registry action or agent a response action calls.

    Exactly one of ``action``, ``workflow_alias``, ``workflow_id`` or ``agent``
    names it. An agent takes a ``prompt`` and the others take ``args``.
    """

    model_config = ConfigDict(extra="forbid")

    action: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Registry action to run, e.g. `core.http_request`.",
    )
    workflow_alias: str | None = Field(
        default=None, min_length=1, description="Alias of the workflow to run."
    )
    workflow_id: str | None = Field(
        default=None,
        min_length=1,
        description="Git source id of the workflow to run, for one with no alias.",
    )
    agent: str | None = Field(
        default=None, min_length=1, description="Slug of the agent preset to run."
    )
    prompt: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000),
        ]
        | None
    ) = Field(
        default=None,
        description="What the agent is asked to do. Required with `agent`.",
    )
    args: dict[str, Any] | None = Field(
        default=None,
        description=(
            "An action's arguments, or a workflow's trigger inputs. A workflow "
            "with none starts with the inputs of the run it is called for."
        ),
    )

    @model_validator(mode="after")
    def validate_target(self) -> ResponseActionCallSpec:
        """Require exactly one target, and a prompt for an agent only."""
        _validate_response_action_target(self)
        return self


class ResponseActionResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a response action.

    Exactly one of ``action``, ``workflow_alias``, ``workflow_id`` or ``agent``
    names what the response action runs. Field names follow registry
    templates: ``title`` and ``description`` for display, ``action`` and
    ``args`` for the target. An agent takes a ``prompt`` in place of ``args``.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["response_action"] = Field(
        default="response_action", description="Resource type discriminator."
    )
    id: str = Field(
        description=(
            "Stable UUID. It identifies the response action; its title and path do not."
        ),
    )
    ref: ResponseActionRef | None = Field(
        default=None,
        description=(
            "Slug case types name the response action by. It cannot change "
            "while a case type or case task uses the response action. A file "
            "without one gets a ref built from its workflow alias or title."
        ),
    )
    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Display title. Defaults to the workflow's or action's own.",
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional description. Defaults to the workflow's or action's own.",
    )
    action: str | None = Field(
        default=None,
        min_length=1,
        description="Registry action to run, e.g. `tools.slack.post_message`.",
    )
    workflow_alias: str | None = Field(
        default=None, min_length=1, description="Alias of the workflow to run."
    )
    workflow_id: str | None = Field(
        default=None,
        min_length=1,
        description="Git source id of the workflow to run, for one with no alias.",
    )
    agent: str | None = Field(
        default=None, min_length=1, description="Slug of the agent preset to run."
    )
    prompt: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000),
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "What the agent is asked to do. Required with `agent`. It reads "
            "the run's inputs from `TRIGGER`, such as `${{ TRIGGER.host }}`."
        ),
    )
    args: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Inputs the response action runs with: an action's arguments, or "
            "the base of a workflow's trigger payload."
        ),
    )
    icon: ResponseActionIcon | None = Field(
        default=None,
        description="Custom icon of a workflow: `lucide:<name>` or `logo:<key>`.",
    )
    icon_color: ResponseActionIconColor | None = Field(
        default=None, description="Hex color of a lucide icon."
    )
    classification: ResponseActionClassification | None = Field(
        default=None,
        description=(
            "Security framework IDs it maps to, one list per framework, such "
            "as `defend: [D3-NI]`. IDs missing from this version's catalogs "
            "are kept as written."
        ),
    )
    check: ResponseActionCallSpec | None = Field(
        default=None,
        description=(
            "Workflow, action or agent that checks a run before it starts "
            "or after it finished, such as one that looks the target up. Its "
            "`args` or `prompt` read the inputs of the run from `TRIGGER` and "
            "what a finished run returned from `RUN.result`, which is empty "
            "before the run."
        ),
    )
    revert: ResponseActionCallSpec | None = Field(
        default=None,
        description=(
            "Workflow, action or agent that undoes a run. Its `args` or "
            "`prompt` read the run's inputs from `TRIGGER` and what it "
            "returned from `RUN.result`, such as "
            "`${{ RUN.result.snapshot_id }}`. An agent's run returns its "
            "answer in `RUN.result.output`."
        ),
    )

    @field_validator("classification")
    @classmethod
    def drop_empty_classification(
        cls, value: ResponseActionClassification | None
    ) -> ResponseActionClassification | None:
        """Leave the key out of the YAML when no framework has IDs."""
        if value is None or not value.model_dump(exclude_none=True):
            return None
        return value

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """Require a UUID and store its canonical lowercase form."""
        try:
            return str(uuid.UUID(value))
        except ValueError as e:
            raise ValueError("id must be a UUID") from e

    @model_validator(mode="after")
    def validate_target(self) -> ResponseActionResourceSpec:
        """Require exactly one target and keep the icon to workflows."""
        _validate_response_action_target(self)
        if (self.action is not None or self.agent is not None) and (
            self.icon is not None
        ):
            raise ValueError("icon applies to workflows only")
        if self.icon_color is not None and not (
            self.icon and self.icon.startswith(LUCIDE_ICON_PREFIX)
        ):
            raise ValueError("icon_color applies to lucide icons only")
        return self


class CaseTypeResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a case type.

    The file holds the latest definition only. A pull that changes it saves a
    new version; cases keep the version they were created with.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["case_type"] = Field(
        default="case_type", description="Resource type discriminator."
    )
    id: str = Field(
        description=(
            "Stable UUID. It identifies the case type; its name and path do not."
        ),
    )
    ref: str = Field(
        pattern=r"^[a-z][a-z0-9_]{0,63}$",
        description="Slug cases are created with. It cannot change.",
    )
    name: str = Field(
        min_length=1, max_length=CASE_TYPE_NAME_MAX_LENGTH, description="Display name."
    )
    description: str | None = Field(
        default=None, max_length=5000, description="Optional description."
    )
    icon: CaseTypeIcon | None = Field(default=None, description=CASE_TYPE_ICON_DOC)
    icon_color: CaseTypeIconColor | None = Field(
        default=None, description=CASE_TYPE_ICON_COLOR_DOC
    )
    fields: list[str] = Field(
        default_factory=list,
        description="Names of the case fields a case of this type has.",
    )
    tables: list[str] = Field(
        default_factory=list,
        description="Names of the tables always shown on the case.",
    )
    task_groups: list[CaseTypeTaskGroup] = Field(
        default_factory=list,
        description="Ordered task groups. A task's `response_action` is the "
        "`id` in a response action file.",
    )
    tasks: list[CaseTypeTask] = Field(
        default_factory=list, description="Tasks outside any group, after the groups."
    )

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """Require a UUID and store its canonical lowercase form."""
        try:
            return str(uuid.UUID(value))
        except ValueError as e:
            raise ValueError("id must be a UUID") from e

    @model_validator(mode="after")
    def validate_definition(self) -> CaseTypeResourceSpec:
        """Apply the checks a case type definition has, such as expressions."""
        self.definition()
        return self

    def definition(self) -> CaseTypeDefinition:
        """Return the definition; response actions are refs or Git source ids."""
        return CaseTypeDefinition(
            fields=self.fields,
            tables=self.tables,
            task_groups=self.task_groups,
            tasks=self.tasks,
        )


class TriggerBindingSpec(BaseModel):
    """One target a trigger starts: a workflow by Git source id, or an agent by slug.

    Set exactly one of ``workflow`` or ``agent``. The target must be in the same
    commit; a pull skips a binding whose target is not, and lists it in the
    pull preview.
    """

    model_config = ConfigDict(extra="forbid")

    workflow: str | None = Field(
        default=None,
        min_length=1,
        description="Git source id of the workflow (its definition.yml `id`).",
    )
    agent: str | None = Field(
        default=None,
        min_length=1,
        description="Slug of the agent preset.",
    )
    # Stripped and bounded as the Triggers tab does, so a pull never fails on it.
    instruction: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000),
        ]
        | None
    ) = Field(
        default=None,
        description="What the agent does with each event. Agent targets only.",
    )
    status: TriggerStatus = Field(
        default=TriggerStatus.ONLINE,
        description="Whether the binding starts its target.",
    )

    @model_validator(mode="after")
    def validate_target(self) -> TriggerBindingSpec:
        """Require exactly one target, and an instruction for agents only."""
        if (self.workflow is None) == (self.agent is None):
            raise ValueError("Set exactly one of workflow or agent")
        if self.agent is not None and self.instruction is None:
            raise ValueError("An agent target needs an instruction")
        if self.workflow is not None and self.instruction is not None:
            raise ValueError("instruction applies to agent targets only")
        return self

    def target_key(self) -> tuple[Literal["workflow", "agent"], str]:
        """Return ``(target type, source id)``, unique within one trigger."""
        if self.workflow is not None:
            return ("workflow", self.workflow)
        return ("agent", self.agent or "")


class TableTriggerSettingsSpec(BaseModel):
    """Settings of a ``table`` trigger, with its table named as in its table.yml."""

    model_config = ConfigDict(extra="forbid")

    table: str = Field(min_length=1, description="Name of the table.")
    operations: list[TableTriggerOperation] = Field(
        min_length=1, description="Row changes it fires on: `insert`, `update`."
    )
    filter: Filter | None = Field(
        default=None,
        description="Table query filter over column names. Omitted matches all rows.",
    )

    @field_validator("operations")
    @classmethod
    def validate_operations(
        cls, value: list[TableTriggerOperation]
    ) -> list[TableTriggerOperation]:
        """Store operations deduplicated and sorted, as the trigger service does."""
        return sorted(set(value))


class ObjectStorageTriggerSettingsSpec(BaseModel):
    """Settings of an ``object_storage`` trigger, with its event source by Git id."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(
        description="Git id of the event source (its event source file's `id`)."
    )
    key_prefix: str = Field(
        default="",
        max_length=1024,
        description="Only object keys starting with this fire. Empty matches all.",
    )

    @field_validator("source")
    @classmethod
    def validate_source(cls, value: str) -> str:
        """Require a UUID and store its canonical lowercase form."""
        try:
            return str(uuid.UUID(value))
        except ValueError as e:
            raise ValueError("source must be an event source id (a UUID)") from e


type TriggerSettingsSpec = TableTriggerSettingsSpec | ObjectStorageTriggerSettingsSpec


class TriggerResourceSpec(BaseModel):
    """Canonical Git-owned desired state for one trigger and its bindings.

    ``kind`` selects the shape of ``settings``. ``table`` and
    ``object_storage`` triggers sync. Credentials and other deployment-local
    values never appear here: the destination creates its own.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["trigger"] = Field(
        default="trigger", description="Resource type discriminator."
    )
    id: str = Field(
        description="Stable UUID. It identifies the trigger; its name and path do not.",
    )
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ] = Field(description="Trigger name.")
    kind: Literal[TriggerKind.TABLE, TriggerKind.OBJECT_STORAGE] = Field(
        description="What the trigger listens to."
    )
    status: TriggerStatus = Field(
        default=TriggerStatus.OFFLINE,
        description="Whether the trigger fires. A pull applies it as written.",
    )
    settings: TriggerSettingsSpec = Field(description="The kind's settings.")
    bindings: list[TriggerBindingSpec] = Field(
        default_factory=list, description="Targets the trigger starts."
    )

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """Require a UUID and store its canonical lowercase form."""
        try:
            return str(uuid.UUID(value))
        except ValueError as e:
            raise ValueError("id must be a UUID") from e

    @field_validator("kind", mode="before")
    @classmethod
    def validate_kind(cls, value: object) -> object:
        """Name the unsupported kind in plain text, not the enum repr."""
        if value not in _TRIGGER_SETTINGS_BY_KIND:
            supported = ", ".join(kind.value for kind in _TRIGGER_SETTINGS_BY_KIND)
            raise ValueError(
                f"Trigger kind {value!r} isn't supported in Git sync. "
                f"Supported kinds: {supported}."
            )
        return value

    @model_validator(mode="after")
    def validate_bindings(self) -> TriggerResourceSpec:
        """Require settings of the trigger's kind; reject two bindings to the
        same target."""
        expected = _TRIGGER_SETTINGS_BY_KIND[self.kind]
        if not isinstance(self.settings, expected):
            raise ValueError(f"settings do not fit a {self.kind.value!r} trigger")
        keys = [binding.target_key() for binding in self.bindings]
        if len(keys) != len(set(keys)):
            raise ValueError("A trigger can bind each target once")
        return self


_TRIGGER_SETTINGS_BY_KIND: dict[TriggerKind, type[BaseModel]] = {
    TriggerKind.TABLE: TableTriggerSettingsSpec,
    TriggerKind.OBJECT_STORAGE: ObjectStorageTriggerSettingsSpec,
}


class AwsSnsSourceSettingsSpec(BaseModel):
    """Settings of a bring-your-own SNS source: the customer's topic.

    The destination subscribes its own endpoint URL to this topic; the URL
    and its token are never written to Git.
    """

    model_config = ConfigDict(extra="forbid")

    topic_arn: str = Field(description="ARN of the customer's SNS topic.")
    bucket: str | None = Field(
        default=None,
        description="Accept events for this S3 bucket only. Omitted accepts all.",
    )


class AwsSnsManagedSourceSettingsSpec(BaseModel):
    """Settings of a managed SNS source: the S3 bucket allowed to publish.

    The destination provisions its own topic, so the source workspace's topic
    ARN is never written to Git.
    """

    model_config = ConfigDict(extra="forbid")

    bucket: str = Field(description="S3 bucket allowed to publish to the topic.")
    aws_account_id: str = Field(description="12-digit AWS account that owns it.")
    region: str = Field(description="AWS region of the bucket and the topic.")


type EventSourceSettingsSpec = (
    AwsSnsSourceSettingsSpec | AwsSnsManagedSourceSettingsSpec
)


class EventSourceResourceSpec(BaseModel):
    """Canonical Git-owned desired state for one event source.

    ``kind`` selects the shape of ``settings``. Endpoint URLs and tokens,
    subscription state and a managed source's topic ARN are local to each
    workspace and never appear here: the destination makes its own.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["event_source"] = Field(
        default="event_source", description="Resource type discriminator."
    )
    id: str = Field(
        description="Stable UUID. It identifies the source; its name and path do not.",
    )
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ] = Field(description="Event source name.")
    kind: EventSourceKind = Field(description="How the source's events arrive.")
    status: TriggerStatus = Field(
        default=TriggerStatus.OFFLINE,
        description="Whether the source accepts events. A pull applies it as written.",
    )
    settings: EventSourceSettingsSpec = Field(description="The kind's settings.")

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """Require a UUID and store its canonical lowercase form."""
        try:
            return str(uuid.UUID(value))
        except ValueError as e:
            raise ValueError("id must be a UUID") from e

    @model_validator(mode="after")
    def validate_settings(self) -> EventSourceResourceSpec:
        """Validate the settings as the trigger service does, and keep them in
        the service's normalized form (a bucket ARN becomes its name)."""
        config = self.source_config()
        match config:
            case AwsSnsSourceConfig():
                self.settings = AwsSnsSourceSettingsSpec(
                    topic_arn=config.topic_arn, bucket=config.bucket
                )
            case AwsSnsManagedSourceConfig():
                self.settings = AwsSnsManagedSourceSettingsSpec(
                    bucket=config.bucket,
                    aws_account_id=config.aws_account_id,
                    region=config.region,
                )
        return self

    def source_config(self) -> EventSourceConfig:
        """Return the settings as the trigger service's source config.

        Raises:
            ValueError: If the settings do not fit the kind, or the service
                would refuse them.
        """
        match self.kind, self.settings:
            case EventSourceKind.AWS_SNS, AwsSnsSourceSettingsSpec():
                return AwsSnsSourceConfig.model_validate(
                    {"kind": self.kind, **self.settings.model_dump()}
                )
            case EventSourceKind.AWS_SNS_MANAGED, AwsSnsManagedSourceSettingsSpec():
                return AwsSnsManagedSourceConfig.model_validate(
                    {"kind": self.kind, **self.settings.model_dump()}
                )
            case _:
                raise ValueError(f"settings do not fit a {self.kind.value!r} source")


class CaseFieldResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a custom case field."""

    model_config = ConfigDict(extra="allow")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["case_field"] = Field(
        default="case_field", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the field; its path does not.",
    )
    name: str = Field(min_length=1, description="Case field name.")
    display_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Optional human-readable case field name.",
    )
    field_type: str | None = Field(
        default=None, description="Underlying field data type, if specified."
    )
    kind: str | None = Field(
        default=None, description="Field kind/category, if specified."
    )
    options: list[str] | None = Field(
        default=None, description="Allowed values for enumerated fields, if any."
    )
    required_on_closure: bool | None = Field(
        default=None,
        description="Legacy per-definition closure requirement.",
    )


class VariableResourceSpec(BaseModel):
    """Canonical Git-owned desired state for an environment-scoped variable.

    The ``value`` is excluded from serialization; Git tracks only the variable's
    metadata, not its material.
    """

    model_config = ConfigDict(extra="allow")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["variable"] = Field(
        default="variable", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the variable; its path does not.",
    )
    name: str = Field(min_length=1, description="Variable name.")
    environment: str = Field(
        min_length=1, description="Environment the variable is scoped to."
    )
    keys: list[str] | None = Field(
        default=None, description="Key names contained in the variable, if structured."
    )
    description: str | None = Field(
        default=None, description="Optional variable description."
    )
    tags: list[str] = Field(
        default_factory=list, description="Free-form variable tags."
    )

    @model_validator(mode="before")
    @classmethod
    def reject_variable_values(cls, data: object) -> object:
        """Reject input carrying ``value``/``values`` so variables stay metadata-only."""
        if isinstance(data, dict) and ({"value", "values"} & data.keys()):
            raise ValueError("variable value material is not allowed in Git")
        return data


class SecretMetadataResourceSpec(BaseModel):
    """Canonical Git-owned desired state for a secret's metadata only.

    Tracks a secret's name, environment, type, key names, and tags. The secret
    value material itself is never stored in Git.
    """

    model_config = ConfigDict(extra="allow")

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    type: Literal["secret_metadata"] = Field(
        default="secret_metadata", description="Resource type discriminator."
    )
    id: str = Field(
        min_length=1,
        description="Stable source id. It identifies the secret; its path does not.",
    )
    name: str = Field(min_length=1, description="Secret name.")
    environment: str = Field(
        min_length=1, description="Environment the secret is scoped to."
    )
    secret_type: str | None = Field(
        default=None, description="Secret type/category, if specified."
    )
    keys: list[str] = Field(
        default_factory=list,
        description="Key names contained in the secret (names only, no values).",
    )
    tags: list[str] = Field(default_factory=list, description="Free-form secret tags.")
    description: str | None = Field(
        default=None, description="Optional secret description."
    )
    source: SecretSource | None = Field(
        default=None,
        description="Where the values live. Omitted for secrets stored in Tracecat.",
    )
    store: str | None = Field(
        default=None,
        min_length=1,
        description="Name of the organization secret store an externally backed secret reads from. Omitted when the secret isn't linked to a store.",
    )
    remote_reference: str | None = Field(
        default=None,
        min_length=1,
        max_length=2048,
        description="The secret's identifier in the external store: an AWS secret name or ARN, or the provider's secret ID.",
    )
    key_mapping: SecretKeyMapping | None = Field(
        default=None,
        description="How the external value maps onto the declared keys.",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_secret_values(cls, data: object) -> object:
        """Reject input carrying ``value``/``values`` so secrets never reach Git."""
        if isinstance(data, dict) and ({"value", "values"} & data.keys()):
            raise ValueError("secret value material is not allowed in Git")
        return data

    @model_validator(mode="after")
    def validate_external_reference(self) -> SecretMetadataResourceSpec:
        """Require a reference and mapping for external secrets, and none otherwise."""
        reference = (self.store, self.remote_reference, self.key_mapping)
        if not is_external_source(self.source):
            if any(part is not None for part in reference):
                raise ValueError(
                    "store, remote_reference, and key_mapping require source "
                    "to name an external secret store"
                )
            return self
        if self.key_mapping is None or self.remote_reference is None:
            raise ValueError(
                "Externally backed secret metadata requires remote_reference and"
                " key_mapping"
            )
        if self.source == SecretSource.AWS_SECRETS_MANAGER and not re.fullmatch(
            AWS_SECRET_ID_PATTERN, self.remote_reference
        ):
            raise ValueError("remote_reference must be an AWS secret name or ARN")
        if self.secret_type not in (None, SecretType.CUSTOM.value):
            raise ValueError("Externally backed secrets must use the custom type")
        if not re.fullmatch(EXPRESSION_SECRET_NAME_PATTERN, self.name):
            raise ValueError(
                "Externally backed secret names must be snake_case and start with a "
                "letter or underscore"
            )
        if sorted(self.keys) != sorted(self.key_mapping.output_keys()):
            raise ValueError("keys must match the key_mapping output keys")
        return self


# Resource-map fields on :class:`WorkspaceSpec`, paired with their sync resource
# type and human label. Single source of truth for the validator and counter
# below, so adding a resource type means editing this table plus the field.
_RESOURCE_FIELDS: tuple[tuple[SyncResourceType, str, str], ...] = (
    (SyncResourceType.WORKFLOW, "workflows", "Workflow"),
    (SyncResourceType.AGENT_PRESET, "agent_presets", "Agent preset"),
    (SyncResourceType.SKILL, "skills", "Skill"),
    (SyncResourceType.TABLE, "tables", "Table"),
    (SyncResourceType.CASE_TAG, "case_tags", "Case tag"),
    (SyncResourceType.CASE_FIELD, "case_fields", "Case field"),
    (SyncResourceType.CASE_DROPDOWN, "case_dropdowns", "Case dropdown"),
    (
        SyncResourceType.CASE_CLOSURE_REQUIREMENTS,
        "case_closure_requirements",
        "Case closure requirements",
    ),
    (SyncResourceType.CASE_DURATION, "case_durations", "Case duration"),
    (SyncResourceType.VARIABLE, "variables", "Variable"),
    (SyncResourceType.SECRET_METADATA, "secret_metadata", "Secret metadata"),
    (SyncResourceType.RESPONSE_ACTION, "response_actions", "Response action"),
    (SyncResourceType.CASE_TYPE, "case_types", "Case type"),
    (SyncResourceType.TRIGGER, "triggers", "Trigger"),
    (SyncResourceType.EVENT_SOURCE, "event_sources", "Event source"),
)


class WorkspaceSpec(BaseModel):
    """Full Git-owned desired state for a workspace across all resource types.

    Each resource type maps ``source_id`` to its spec model, mirroring the
    repository layout.
    """

    version: Literal[1] = Field(default=1, description="Spec schema version.")
    workflows: dict[str, WorkflowResourceSpec] = Field(
        default_factory=dict, description="Workflow specs keyed by source id."
    )
    agent_presets: dict[str, AgentPresetResourceSpec] = Field(
        default_factory=dict, description="Agent preset specs keyed by source id."
    )
    skills: dict[str, SkillResourceSpec] = Field(
        default_factory=dict, description="Skill specs keyed by source id."
    )
    tables: dict[str, TableResourceSpec] = Field(
        default_factory=dict, description="Table specs keyed by source id."
    )
    case_tags: dict[str, CaseTagResourceSpec] = Field(
        default_factory=dict, description="Case tag specs keyed by source id."
    )
    case_fields: dict[str, CaseFieldResourceSpec] = Field(
        default_factory=dict, description="Case field specs keyed by source id."
    )
    case_dropdowns: dict[str, CaseDropdownResourceSpec] = Field(
        default_factory=dict, description="Case dropdown specs keyed by source id."
    )
    case_closure_requirements: dict[str, CaseClosureRequirementsResourceSpec] = Field(
        default_factory=dict, description="Singleton workspace closure settings."
    )
    case_durations: dict[str, CaseDurationResourceSpec] = Field(
        default_factory=dict, description="Case duration specs keyed by source id."
    )
    variables: dict[str, VariableResourceSpec] = Field(
        default_factory=dict, description="Variable specs keyed by source id."
    )
    secret_metadata: dict[str, SecretMetadataResourceSpec] = Field(
        default_factory=dict, description="Secret metadata specs keyed by source id."
    )
    response_actions: dict[str, ResponseActionResourceSpec] = Field(
        default_factory=dict, description="Response action specs keyed by source id."
    )
    case_types: dict[str, CaseTypeResourceSpec] = Field(
        default_factory=dict, description="Case type specs keyed by source id."
    )
    triggers: dict[str, TriggerResourceSpec] = Field(
        default_factory=dict, description="Trigger specs keyed by source id."
    )
    event_sources: dict[str, EventSourceResourceSpec] = Field(
        default_factory=dict, description="Event source specs keyed by source id."
    )

    @model_validator(mode="after")
    def validate_resource_keys(self) -> WorkspaceSpec:
        """Require each map key to equal the ``id`` of the spec it points to."""
        for _resource_type, attr, label in _RESOURCE_FIELDS:
            for source_id, spec in getattr(self, attr).items():
                if source_id != spec.id:
                    raise ValueError(
                        f"{label} map key {source_id!r} does not match "
                        f"spec id {spec.id!r}"
                    )
        return self

    def resource_count_map(self) -> dict[str, int]:
        """Count specs per resource type, keyed by :class:`SyncResourceType` value."""
        return {
            resource_type.value: len(getattr(self, attr))
            for resource_type, attr, _label in _RESOURCE_FIELDS
        }


class WorkspaceProjection(BaseModel):
    """Locally projected workspace state plus the files it serializes to."""

    mapping_targets: list[SyncMappingTarget] = Field(default_factory=list)

    manifest: WorkspaceManifest = Field(
        description="Manifest describing the projected repository layout."
    )
    spec: WorkspaceSpec = Field(description="Projected workspace desired state.")
    files: dict[str, str] = Field(
        description="Serialized repository files keyed by repository-relative path."
    )
    paths: ResourcePathMap = Field(
        default_factory=dict,
        description=(
            "Primary file path of each projected resource, by resource type "
            "then source id."
        ),
    )


class WorkspaceRemoteSnapshot(BaseModel):
    """Workspace state read back from a remote Git commit."""

    commit_sha: str = Field(description="SHA of the commit the snapshot was read from.")
    tree_sha: str | None = Field(
        default=None, description="SHA of the commit's tree, if known."
    )
    files: dict[str, str] = Field(
        description="Repository files keyed by repository-relative path."
    )
    spec: WorkspaceSpec = Field(
        description="Workspace desired state parsed from the commit."
    )
    paths: ResourcePathMap = Field(
        default_factory=dict,
        description=(
            "Primary file path each resource was read from, by resource type "
            "then source id. Empty when the snapshot was not parsed from files."
        ),
    )


class ResourceRef(BaseModel):
    """Reference to a single resource by type and either source or local id."""

    resource_type: SyncResourceType = Field(
        description="Type of the referenced resource."
    )
    source_id: str | None = Field(
        default=None,
        description="Git source id of the resource, if referenced by source id.",
    )
    local_id: uuid.UUID | None = Field(
        default=None,
        description="Local database id of the resource, if referenced by local id.",
    )


class WorkflowExportDiagnostic(BaseModel):
    """Safe workflow context for an export that cannot proceed."""

    workflow_id: uuid.UUID = Field(description="Authorized local workflow ID.")
    workflow_title: str = Field(description="Workflow display title.")
    source_id: str | None = Field(default=None, description="Existing stable Git ID.")
    source_path: str | None = Field(
        default=None, description="Existing repository path."
    )
    stage: WorkflowExportStage = Field(description="Export stage that failed.")
    code: WorkflowExportCode = Field(
        description="Machine-readable corrective error code."
    )
    message: str = Field(description="Safe corrective message without workflow inputs.")


class WorkspaceSyncExportError(BaseModel):
    """Additive diagnostics while retaining the legacy string detail field."""

    detail: str = Field(description="Human-readable failure summary.")
    diagnostics: list[WorkflowExportDiagnostic] = Field(default_factory=list)
    omitted_count: int = Field(default=0)


class WorkspaceSyncExportRequest(BaseModel):
    """Request to commit selected workspace resources to a Git branch."""

    message: str = Field(min_length=1, description="Commit message for the export.")
    branch: str = Field(description="Target branch to commit to.")
    create_pr: bool = Field(
        default=False, description="Whether to open a pull request for the commit."
    )
    pr_base_branch: str | None = Field(
        default=None, description="Base branch for the pull request, if created."
    )
    resources: list[ResourceRef] | None = Field(
        default=None,
        description="Specific resources to export, or ``None`` to export all.",
    )
    include_schedules: bool = Field(
        default=False,
        description="Whether to include workflow schedules in the export.",
    )
    package_include: list[str] | None = Field(
        default=None,
        description=(
            "Include file patterns to write with a managed resources package "
            "export. Only valid for the package source workspace; ``None`` keeps "
            "the include file already in the repository."
        ),
    )

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        """Trim the commit message and reject empty or whitespace-only input."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message cannot be empty or whitespace")
        return cleaned


class WorkspaceSyncExportPreviewRequest(BaseModel):
    """Request a dry-run projection of what an export would push to Git."""

    resources: list[ResourceRef] | None = Field(
        default=None,
        description="Specific resources to preview, or ``None`` for all.",
    )
    include_schedules: bool = Field(
        default=False,
        description="Whether to include workflow schedules in the preview.",
    )
    compare_ref: str | None = Field(
        default=None,
        description=(
            "Repository ref to compare the projected export against. When omitted, "
            "the preview only returns the export manifest summary."
        ),
    )
    package_include: list[str] | None = Field(
        default=None,
        description=(
            "Include file patterns to preview for a managed resources package "
            "export. ``None`` uses the include file at ``compare_ref``."
        ),
    )


class WorkspaceSyncPreviewResource(BaseModel):
    """One resource included in a workspace sync export preview."""

    resource_type: SyncResourceType = Field(
        description="Type of resource included in the preview."
    )
    source_id: str = Field(description="Stable Git source id for the resource.")
    name: str = Field(description="Human-readable resource name.")
    path: str = Field(description="Primary repository path written for the resource.")


class WorkspaceSyncExportPreview(BaseModel):
    """Projection summary of the resources an export would commit.

    Mirrors the pull dry-run preview: it projects the selected resources
    locally without writing to Git or mutating sync mappings.
    """

    resource_counts: dict[str, int] = Field(
        description="Count of resources to commit, keyed by resource type."
    )
    files: list[str] = Field(
        description="Repository-relative paths the export would write."
    )
    resources: list[WorkspaceSyncPreviewResource] = Field(
        default_factory=list,
        description="Displayable resources included in the export preview.",
    )
    resource_diffs: list[PullResourceDiff] = Field(
        default_factory=list,
        description=(
            "Per-resource file diffs between the comparison ref and projected export."
        ),
    )


type PackageResourceStatus = Literal["explicit", "implied", "excluded"]


class WorkspacePackageResource(BaseModel):
    """One source workspace resource as the package picker shows it."""

    resource_type: SyncResourceType = Field(description="Kind of resource.")
    source_id: str = Field(description="Stable Git source id.")
    local_id: uuid.UUID = Field(description="Workspace-local resource id.")
    name: str = Field(description="Human-readable resource name.")
    path: str = Field(description="Primary repository path of the resource.")
    pattern: str = Field(description="Include pattern that selects the resource.")
    status: PackageResourceStatus = Field(
        description=(
            "``explicit`` when a pattern selects it, ``implied`` when only a "
            "dependency, ``excluded`` otherwise."
        )
    )
    implied_by: list[str] = Field(
        default_factory=list,
        description="Names of the explicit resources that need an implied one.",
    )


class WorkspacePackageRead(BaseModel):
    """The managed resources package selection of the source workspace."""

    is_source: bool = Field(
        description="Whether this workspace is the managed resources source."
    )
    ref: str | None = Field(
        default=None, description="Branch the include file was read from."
    )
    patterns: list[str] = Field(
        default_factory=list, description="Include file patterns in file order."
    )
    resources: list[WorkspacePackageResource] = Field(
        default_factory=list,
        description="Every syncable resource with its package status.",
    )
    warnings: list[str] = Field(
        default_factory=list, description="Include file problems worth fixing."
    )


class WorkspaceSyncExportResult(BaseModel):
    """Outcome of a workspace export: the commit made and files written."""

    commit: CommitInfo = Field(description="Metadata for the commit that was created.")
    files: list[str] = Field(
        description="Repository-relative paths written by the export."
    )

    def as_workflow_publish_result(self) -> WorkflowDslPublishResult:
        """Adapt this export result to the legacy :class:`WorkflowDslPublishResult`."""
        return WorkflowDslPublishResult(
            status=self.commit.status.value,
            commit_sha=self.commit.sha,
            branch=self.commit.ref,
            base_branch=self.commit.base_ref,
            pr_url=self.commit.pr_url,
            pr_number=self.commit.pr_number,
            pr_reused=self.commit.pr_reused,
            message=self.commit.message,
        )
