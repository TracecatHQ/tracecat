"""Pydantic schemas for agent preset resources."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    model_validator,
)

from tracecat.agent.catalog.enums import (
    ReasoningLevel,
)
from tracecat.agent.catalog.types import ModelContextWindowWarning
from tracecat.agent.common.types import (
    ENABLE_THINKING_ON_LEVEL,
    read_enable_thinking_as_reasoning_effort,
)
from tracecat.agent.resources.enums import ResourceAccess
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.subagents import AgentSubagentsConfig, has_manual_tool_approvals
from tracecat.agent.types import OutputType
from tracecat.core.schemas import Schema
from tracecat.identifiers import WorkspaceID
from tracecat.identifiers.workflow import WorkflowIDShort
from tracecat.tags.schemas import TagRead

if TYPE_CHECKING:
    from tracecat.agent.preset.types import EffectivePresetTools
    from tracecat.db.models import AgentPreset


type AgentPresetCapability = Literal["approvals", "subagents", "internet_access"]
type AgentPresetSubagentEligibilityReason = Literal[
    "subagents_attached", "tool_approvals"
]


class AgentPresetValidationErrorDetail(BaseModel):
    """Structured details for agent preset validation failures."""

    message: str
    code: str | None = Field(default=None)
    tool_count: int | None = Field(default=None)
    max_tools: int | None = Field(default=None)
    missing_skill_ids: list[str] | None = Field(default=None)
    skill_id: str | None = Field(default=None)
    skill_names: list[str] | None = Field(default=None)
    skills: list[str] | None = Field(default=None)
    skill_version_id: str | None = Field(default=None)
    skill_version_ids: list[str] | None = Field(default=None)
    preset_id: str | None = Field(default=None)
    preset_version_id: str | None = Field(default=None)
    mcp_integration_id: str | None = Field(default=None)
    mcp_integration_ids: list[str] | None = Field(default=None)
    tool_ids: list[str] | None = Field(default=None)


class AgentPresetValidationErrorResponse(BaseModel):
    """HTTP response body for agent preset validation failures."""

    detail: str | AgentPresetValidationErrorDetail


class AgentPresetSubagentEligibility(BaseModel):
    """Whether a preset version can be attached as a preset-backed subagent."""

    eligible: bool = True
    reasons: list[AgentPresetSubagentEligibilityReason] = Field(default_factory=list)
    message: str | None = None


class AgentPresetSkillBindingBase(Schema):
    """Shared fields for preset skill bindings.

    Bindings reference a skill only; presets always run its latest published
    version, so there is no version to pin.
    """

    skill_id: uuid.UUID


class AgentPresetSkillBindingRead(Schema):
    """Resolved preset skill binding with metadata."""

    skill_id: uuid.UUID
    skill_version_id: uuid.UUID
    skill_name: str
    skill_version: int


MAX_PRESET_RESOURCE_BINDINGS = 32
"""Most tables and cases one preset can bind."""


class AgentPresetResourceToolRead(Schema):
    """One tool generated for a bound table or case."""

    name: str = Field(description="Tool name, the `tool_approvals` key.")
    operation: str
    access: ResourceAccess = Field(description="Access the binding needs for it.")
    action: str = Field(description="Registry action the tool runs.")
    requires_approval: bool = Field(
        description="Registry default for `action`; rules in `tool_approvals` "
        "for `rule_names`, then `action`, take precedence."
    )
    rule_names: list[str] = Field(
        description="`tool_approvals` keys that govern this tool, highest "
        "precedence first: `name`, then stored older names of the same tool. "
        "The first with a rule wins."
    )


class AgentPresetResourceBindingRead(ResourceBinding):
    """A table or case bound to a preset, with its current name and tools."""

    name: str | None = Field(
        default=None,
        description="Table name, or case short ID; null, with no tools, when "
        "the caller cannot read the resource.",
    )
    tools: list[AgentPresetResourceToolRead]


class AgentPresetSkillResourceBindingRead(AgentPresetResourceBindingRead):
    """A table or case an attached skill declares, resolved in this workspace."""

    skill_id: uuid.UUID
    skill_name: str


class AgentPresetSkillBindingChange(BaseModel):
    """Diff entry for skill binding changes between preset versions."""

    skill_id: uuid.UUID
    skill_name: str
    old_skill_version_id: uuid.UUID | None = None
    old_skill_version: int | None = None
    new_skill_version_id: uuid.UUID | None = None
    new_skill_version: int | None = None


PresetName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
]
PresetSlug = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
]
PresetModelField = Annotated[
    str,
    StringConstraints(max_length=120),
]
PresetModelWriteField = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
]

# Stored in both `model_name` and `model_provider` when a preset inherits the
# organization default model. The pair is the only stored fact: API responses,
# Git sync exports and diffs derive `inherit_default_model` from it and report
# the model fields as None.
INHERITED_MODEL_SENTINEL = "__workspace_default__"


def is_inherited_model(model_name: str | None, model_provider: str | None) -> bool:
    """Return whether a stored model pair means "inherit the default model".

    Both fields must hold the sentinel. A row with the sentinel in only one
    field is not inheriting, and run resolution rejects it.
    """
    return (
        model_name == INHERITED_MODEL_SENTINEL
        and model_provider == INHERITED_MODEL_SENTINEL
    )


def exposed_preset_model_field(
    value: str | None, *, inherit_default_model: bool
) -> str | None:
    """Hide the DB compatibility sentinel when ``inherit_default_model`` is true."""
    if inherit_default_model:
        return None
    return value


class AgentPresetExecutionConfig(Schema):
    """Execution fields that define a preset version."""

    instructions: str | None = Field(default=None)
    inherit_default_model: bool = Field(default=False)
    model_name: PresetModelField | None = Field(default=None)
    model_provider: PresetModelField | None = Field(default=None)
    catalog_id: uuid.UUID | None = Field(default=None)
    base_url: str | None = Field(default=None, max_length=500)
    output_type: OutputType | None = Field(default=None)
    actions: list[str] | None = Field(default=None)
    namespaces: list[str] | None = Field(default=None)
    tool_approvals: dict[str, bool] | None = Field(default=None)
    tool_tunnels: dict[str, str] | None = Field(default=None)
    mcp_integrations: list[str] | None = Field(default=None)
    agents: AgentSubagentsConfig = Field(default_factory=AgentSubagentsConfig)
    retries: int = Field(default=3, ge=0)
    reasoning_effort: ReasoningLevel | None = Field(default=None)
    enable_internet_access: bool = Field(default=False)

    @model_validator(mode="after")
    def normalize_inherited_model_fields(self) -> AgentPresetExecutionConfig:
        # Read models are built from stored rows, so derive the flag from the
        # sentinel pair. Never raise here: a bad row must not break a list.
        if self.inherit_default_model or is_inherited_model(
            self.model_name, self.model_provider
        ):
            self.inherit_default_model = True
            self.model_name = None
            self.model_provider = None
        elif (
            self.model_name == INHERITED_MODEL_SENTINEL
            or self.model_provider == INHERITED_MODEL_SENTINEL
        ):
            self.model_name = None
            self.model_provider = None
        return self

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: object) -> object:
        """Accept the deprecated ``enable_thinking`` flag from older callers."""
        return read_enable_thinking_as_reasoning_effort(data)

    @computed_field(json_schema_extra={"deprecated": True})
    @property
    def enable_thinking(self) -> bool:
        """Deprecated: API readers written before ``reasoning_effort`` read this."""
        return self.reasoning_effort != ReasoningLevel.OFF


class AgentPresetExecutionConfigWrite(Schema):
    """Write-time execution validation for mutable preset fields."""

    instructions: str | None = Field(default=None)
    inherit_default_model: bool = Field(default=False)
    model_name: PresetModelWriteField | None = Field(default=None)
    model_provider: PresetModelWriteField | None = Field(default=None)
    catalog_id: uuid.UUID | None = Field(default=None)
    base_url: str | None = Field(default=None, max_length=500)
    output_type: OutputType | None = Field(default=None)
    actions: list[str] | None = Field(default=None)
    namespaces: list[str] | None = Field(default=None)
    tool_approvals: dict[str, bool] | None = Field(default=None)
    tool_tunnels: dict[str, str] | None = Field(default=None)
    mcp_integrations: list[str] | None = Field(default=None)
    agents: AgentSubagentsConfig = Field(default_factory=AgentSubagentsConfig)
    retries: int = Field(default=3, ge=0)
    reasoning_effort: ReasoningLevel | None = Field(default=None)
    enable_internet_access: bool = Field(default=False)

    @model_validator(mode="after")
    def validate_model_inheritance(self) -> AgentPresetExecutionConfigWrite:
        if self.inherit_default_model:
            if any(
                value is not None
                for value in (
                    self.model_name,
                    self.model_provider,
                    self.catalog_id,
                    self.base_url,
                )
            ):
                raise ValueError(
                    "model_name, model_provider, catalog_id, and base_url cannot "
                    "be set when inherit_default_model is true"
                )
            return self
        if self.model_name is None or self.model_provider is None:
            raise ValueError(
                "model_name and model_provider are required when "
                "inherit_default_model is false"
            )
        if (
            self.model_name == INHERITED_MODEL_SENTINEL
            or self.model_provider == INHERITED_MODEL_SENTINEL
        ):
            raise ValueError(
                f"{INHERITED_MODEL_SENTINEL!r} is reserved for inherited default models"
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: object) -> object:
        """Accept the deprecated ``enable_thinking`` flag from older callers."""
        return read_enable_thinking_as_reasoning_effort(data)


class AgentPresetBase(AgentPresetExecutionConfigWrite):
    """Shared fields for agent preset mutations."""

    description: str | None = Field(default=None, max_length=1000)
    use_in_chat: bool = Field(default=False)
    skills: list[AgentPresetSkillBindingBase] | None = Field(default=None)
    resource_bindings: list[ResourceBinding] | None = Field(
        default=None, max_length=MAX_PRESET_RESOURCE_BINDINGS
    )


class AgentPresetCreate(AgentPresetBase):
    """Payload for creating a new agent preset."""

    name: PresetName
    slug: PresetSlug | None = None


class AgentPresetMoveToFolder(BaseModel):
    """Payload for moving an agent preset to a folder."""

    folder_path: str | None = None


class AgentPresetUpdate(BaseModel):
    """Payload for updating an existing agent preset."""

    name: PresetName | None = None
    use_in_chat: bool | None = Field(default=None)
    slug: PresetSlug | None = None
    description: str | None = Field(default=None, max_length=1000)
    instructions: str | None = Field(default=None)
    inherit_default_model: bool | None = Field(default=None)
    model_name: PresetModelWriteField | None = None
    model_provider: PresetModelWriteField | None = None
    catalog_id: uuid.UUID | None = None
    base_url: str | None = Field(default=None, max_length=500)
    output_type: OutputType | None = Field(default=None)
    actions: list[str] | None = Field(default=None)
    namespaces: list[str] | None = Field(default=None)
    tool_approvals: dict[str, bool] | None = Field(default=None)
    tool_tunnels: dict[str, str] | None = Field(default=None)
    mcp_integrations: list[str] | None = Field(default=None)
    agents: AgentSubagentsConfig | None = Field(default=None)
    retries: int | None = Field(default=None, ge=0)
    reasoning_effort: ReasoningLevel | None = Field(default=None)
    enable_internet_access: bool | None = Field(default=None)
    skills: list[AgentPresetSkillBindingBase] | None = Field(default=None)
    resource_bindings: list[ResourceBinding] | None = Field(
        default=None, max_length=MAX_PRESET_RESOURCE_BINDINGS
    )
    """Replaces the preset's bound tables and cases; omit to keep them."""

    enable_thinking: Literal[True] | None = Field(
        default=None,
        description="Deprecated: use reasoning_effort. True turns a preset at off on.",
    )

    @model_validator(mode="before")
    @classmethod
    def read_enable_thinking(cls, data: object) -> object:
        """Accept the deprecated ``enable_thinking`` flag from older callers."""
        normalized = read_enable_thinking_as_reasoning_effort(data)
        # Older builders echo ``true`` on every save; it must not reset the level.
        if (
            isinstance(data, dict)
            and isinstance(normalized, dict)
            and "reasoning_effort" not in data
            and normalized.get("reasoning_effort") == ENABLE_THINKING_ON_LEVEL
        ):
            return {**data, "enable_thinking": True}
        return normalized

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> AgentPresetUpdate:
        non_nullable = {
            "use_in_chat": self.use_in_chat,
            "inherit_default_model": self.inherit_default_model,
            "retries": self.retries,
            "enable_internet_access": self.enable_internet_access,
        }
        for field_name, value in non_nullable.items():
            if field_name in self.model_fields_set and value is None:
                raise ValueError(
                    f"{field_name} cannot be null; omit the field to leave it unchanged"
                )
        if self.inherit_default_model is True and any(
            value is not None
            for value in (
                self.model_name,
                self.model_provider,
                self.catalog_id,
                self.base_url,
            )
        ):
            raise ValueError(
                "model_name, model_provider, catalog_id, and base_url cannot "
                "be set when inherit_default_model is true"
            )
        if (
            self.model_name == INHERITED_MODEL_SENTINEL
            or self.model_provider == INHERITED_MODEL_SENTINEL
        ):
            raise ValueError(
                f"{INHERITED_MODEL_SENTINEL!r} is reserved for inherited default models"
            )
        return self


class AgentPresetToolSummary(Schema):
    """Effective registry tool count and tool sources for preset list UIs."""

    tool_count: int = Field(default=0)
    namespaces: list[str] = Field(default_factory=list)
    mcp_slugs: list[str] = Field(default_factory=list)


def build_agent_preset_tool_summary(
    policy: EffectivePresetTools,
) -> AgentPresetToolSummary:
    """Build a tool summary from a resolved preset policy.

    Args:
        policy: Effective registry tools and MCP grants after policy filtering.

    Returns:
        Registry tool count, distinct sorted namespaces, and granted MCP slugs.
    """
    return AgentPresetToolSummary(
        tool_count=len(policy.actions),
        namespaces=sorted({action.rpartition(".")[0] for action in policy.actions}),
        mcp_slugs=list(policy.mcp_slugs),
    )


class AgentPresetWorkflowReference(Schema):
    """A workflow whose draft runs a preset through `ai.preset_agent`."""

    preset_id: uuid.UUID
    workflow_id: WorkflowIDShort
    workflow_title: str


class AgentPresetReadMinimal(Schema):
    """Minimal API model for reading agent presets in list endpoints."""

    id: uuid.UUID
    workspace_id: WorkspaceID
    name: str
    slug: str
    description: str | None
    use_in_chat: bool = Field(default=False)
    inherit_default_model: bool = Field(default=False)
    model_provider: str | None = None
    model_name: str | None = None
    folder_id: uuid.UUID | None = None
    tags: list[TagRead] = Field(default_factory=list)
    current_version_id: uuid.UUID | None = None
    capabilities: list[AgentPresetCapability] = Field(default_factory=list)
    tool_summary: AgentPresetToolSummary = Field(default_factory=AgentPresetToolSummary)
    skill_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="Workspace skills bound to the preset head.",
    )
    current_version_subagent_eligibility: AgentPresetSubagentEligibility = Field(
        default_factory=AgentPresetSubagentEligibility
    )
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def normalize_inherited_model_fields(self) -> AgentPresetReadMinimal:
        # Derived from the stored sentinel pair; never raises (see above).
        if self.inherit_default_model or is_inherited_model(
            self.model_name, self.model_provider
        ):
            self.inherit_default_model = True
            self.model_name = None
            self.model_provider = None
        elif (
            self.model_name == INHERITED_MODEL_SENTINEL
            or self.model_provider == INHERITED_MODEL_SENTINEL
        ):
            self.model_name = None
            self.model_provider = None
        return self


def build_agent_preset_read_minimal(
    preset: AgentPreset,
    *,
    supports_subagent_approvals: bool,
) -> AgentPresetReadMinimal:
    """Build a minimal preset response without exposing approval rule details.

    Args:
        preset: The preset head to read.
        supports_subagent_approvals: Whether enabled backends support
            approval-gated subagents.
    """
    read = AgentPresetReadMinimal.model_validate(preset)
    agents_config = cast(
        AgentSubagentsConfig | Mapping[str, object] | None, preset.agents
    )
    tool_approvals = cast(Mapping[str, bool] | None, preset.tool_approvals)
    return read.model_copy(
        update={
            "capabilities": _agent_preset_capabilities(
                agents_config=agents_config,
                tool_approvals=tool_approvals,
                enable_internet_access=bool(preset.enable_internet_access),
            ),
            "current_version_subagent_eligibility": build_subagent_eligibility(
                agents_config=agents_config,
                tool_approvals=tool_approvals,
                supports_subagent_approvals=supports_subagent_approvals,
            ),
        }
    )


def _agent_preset_capabilities(
    *,
    agents_config: AgentSubagentsConfig | Mapping[str, object] | None,
    tool_approvals: Mapping[str, bool] | None,
    enable_internet_access: bool,
) -> list[AgentPresetCapability]:
    """Return lightweight capability flags for preset list UIs."""

    capabilities: list[AgentPresetCapability] = []
    agents = AgentSubagentsConfig.model_validate(agents_config or {})
    if has_manual_tool_approvals(tool_approvals):
        capabilities.append("approvals")
    if agents.subagents:
        capabilities.append("subagents")
    if enable_internet_access:
        capabilities.append("internet_access")
    return capabilities


def build_subagent_eligibility(
    *,
    agents_config: AgentSubagentsConfig | Mapping[str, object] | None,
    tool_approvals: Mapping[str, bool] | None,
    supports_subagent_approvals: bool,
) -> AgentPresetSubagentEligibility:
    """Return whether this preset version can be attached as a subagent.

    Args:
        agents_config: The version's own subagents.
        tool_approvals: The version's effective approval rules.
        supports_subagent_approvals: Whether enabled backends support
            approval-gated subagents.
    """

    reasons: list[AgentPresetSubagentEligibilityReason] = []
    agents = AgentSubagentsConfig.model_validate(agents_config or {})
    if agents.subagents:
        reasons.append("subagents_attached")
    if not supports_subagent_approvals and has_manual_tool_approvals(tool_approvals):
        reasons.append("tool_approvals")
    return AgentPresetSubagentEligibility(
        eligible=not reasons,
        reasons=reasons,
        message=_subagent_eligibility_message(reasons),
    )


def _subagent_eligibility_message(
    reasons: list[AgentPresetSubagentEligibilityReason],
) -> str | None:
    if not reasons:
        return None
    reason_set = set(reasons)
    if reason_set == {"subagents_attached"}:
        return (
            "This version defines its own subagents. Remove those subagents before "
            "attaching this version as a subagent."
        )
    if reason_set == {"tool_approvals"}:
        return (
            "This version requires manual approvals, which are not supported for "
            "preset subagents yet."
        )
    return (
        "This version defines its own subagents and requires manual approvals, "
        "which are not supported for preset subagents yet."
    )


class PresetToolSourceRead(Schema):
    """The authored or skill origin of a policy-affected tool."""

    tool_id: str
    skill_id: uuid.UUID | None = None
    skill_name: str | None = None


class AgentPresetToolPolicyRead(Schema):
    """Non-secret effective policy for rendering preset configuration."""

    actions: list[str] = Field(default_factory=list)
    skill_actions: list[str] = Field(
        default_factory=list,
        description="Effective registry actions granted by attached skills.",
    )
    max_tools: int | None = Field(default=None)
    requires_internet_access: bool = False
    has_approvals: bool = False
    blocked_tools: list[PresetToolSourceRead] = Field(default_factory=list)
    internet_sources: list[PresetToolSourceRead] = Field(default_factory=list)
    resource_tool_count: int = Field(
        default=0,
        description="Tools generated for bound tables and cases, including skills'.",
    )


class AgentPresetChannelTool(Schema):
    """One tool an agent's channel connection grants."""

    name: str
    title: str
    description: str
    requires_approval: bool = Field(
        description="Default when `tool_approvals` has no rule for `name`."
    )


class AgentPresetChannelToolGroup(Schema):
    """Tools one provider connection grants the agent in channel conversations."""

    provider: str = Field(description="Provider id, such as `slack`.")
    title: str = Field(description="Provider display name.")
    label: str = Field(description="Which connection, such as `as @Tracecat`.")
    tools: list[AgentPresetChannelTool]
    supersedes: list[str] = Field(
        default_factory=list,
        description="Registry action namespaces the agent does not use while connected.",
    )


class AgentPresetChannelToolsRead(Schema):
    """Tools granted by the agent's channel connections; empty when it has none."""

    groups: list[AgentPresetChannelToolGroup] = Field(default_factory=list)
    failed_plugins: list[str] = Field(
        default_factory=list,
        description="Plugins that failed to load or answer; their groups are missing.",
    )


class AgentPresetToolPolicyPreview(Schema):
    """Unsaved tool selections to evaluate using the runtime policy pipeline."""

    actions: list[str] = Field(default_factory=list)
    namespaces: list[str] = Field(default_factory=list)
    mcp_integrations: list[str] = Field(default_factory=list)
    skill_ids: list[uuid.UUID] = Field(default_factory=list)
    tool_approvals: dict[str, bool] = Field(default_factory=dict)
    resource_bindings: list[ResourceBinding] = Field(default_factory=list)


class AgentPresetRead(AgentPresetExecutionConfig):
    """API model for reading agent presets."""

    tool_policy: AgentPresetToolPolicyRead = Field(
        default_factory=AgentPresetToolPolicyRead
    )
    id: uuid.UUID
    workspace_id: WorkspaceID
    name: str
    use_in_chat: bool = Field(default=False)
    slug: str
    description: str | None = Field(default=None, max_length=1000)
    current_version_id: uuid.UUID | None = None
    folder_id: uuid.UUID | None = None
    skills: list[AgentPresetSkillBindingRead] = Field(default_factory=list)
    resource_bindings: list[AgentPresetResourceBindingRead] = Field(
        default_factory=list
    )
    skill_resource_bindings: list[AgentPresetSkillResourceBindingRead] = Field(
        default_factory=list,
        description="Tables and cases the attached skills declare; read-only.",
    )
    context_window_warning: ModelContextWindowWarning | None = Field(
        default=None,
        description=(
            "Advisory warning when the selected model's context window is "
            "below the recommended minimum for agents."
        ),
    )
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentPresetVersionReadMinimal(Schema):
    """Metadata returned when listing immutable preset versions."""

    id: uuid.UUID
    preset_id: uuid.UUID
    workspace_id: WorkspaceID
    version: int
    capabilities: list[AgentPresetCapability] = Field(default_factory=list)
    subagent_eligibility: AgentPresetSubagentEligibility = Field(
        default_factory=AgentPresetSubagentEligibility
    )
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentPresetVersionRead(AgentPresetExecutionConfig):
    """Full response model for an immutable preset version."""

    tool_policy: AgentPresetToolPolicyRead = Field(
        default_factory=AgentPresetToolPolicyRead
    )
    id: uuid.UUID
    preset_id: uuid.UUID
    workspace_id: WorkspaceID
    version: int
    capabilities: list[AgentPresetCapability] = Field(default_factory=list)
    subagent_eligibility: AgentPresetSubagentEligibility = Field(
        default_factory=AgentPresetSubagentEligibility
    )
    skills: list[AgentPresetSkillBindingRead] = Field(default_factory=list)
    restore_skills: list[AgentPresetSkillBindingRead]
    resource_bindings: list[AgentPresetResourceBindingRead] = Field(
        default_factory=list
    )
    skill_resource_bindings: list[AgentPresetSkillResourceBindingRead] = Field(
        default_factory=list,
        description="Tables and cases the attached skills declare; read-only.",
    )
    context_window_warning: ModelContextWindowWarning | None = Field(
        default=None,
        description=(
            "Advisory warning when the selected model's context window is "
            "below the recommended minimum for agents."
        ),
    )
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ScalarFieldChange(BaseModel):
    """Scalar field change between two preset versions."""

    field: str
    old_value: Any = None
    new_value: Any = None


class StringListFieldChange(BaseModel):
    """List diff for preset version fields."""

    field: str
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)


class ToolApprovalFieldChange(BaseModel):
    """Approval diff for a single tool."""

    tool: str
    old_value: bool | None = None
    new_value: bool | None = None


class ToolTunnelFieldChange(BaseModel):
    """Tunnel routing diff for a single tool."""

    tool: str
    old_value: str | None = None
    new_value: str | None = None


class AgentPresetVersionDiff(BaseModel):
    """Structured diff between two preset versions."""

    base_version_id: uuid.UUID
    base_version: int
    compare_version_id: uuid.UUID
    compare_version: int
    instructions_changed: bool = False
    base_instructions: str | None = None
    compare_instructions: str | None = None
    scalar_changes: list[ScalarFieldChange] = Field(default_factory=list)
    list_changes: list[StringListFieldChange] = Field(default_factory=list)
    tool_approval_changes: list[ToolApprovalFieldChange] = Field(default_factory=list)
    tool_tunnel_changes: list[ToolTunnelFieldChange] = Field(default_factory=list)
    skill_changes: list[AgentPresetSkillBindingChange] = Field(default_factory=list)
    total_changes: int = 0


type AgentPresetApproverKind = Literal["user", "group", "role"]

# Cap on a preset's total grants and on one request body; far above any org's headcount.
MAX_AGENT_PRESET_APPROVERS = 10_000


class AgentPresetApproverRef(BaseModel):
    """A user, group, or role named as an approver."""

    model_config = ConfigDict(frozen=True)

    kind: AgentPresetApproverKind
    id: uuid.UUID


class AgentPresetApproverRead(AgentPresetApproverRef):
    """An approver or approver option with its display name."""

    name: str
    email: str | None = Field(default=None, description="Set for users only.")


class AgentPresetApproversUpdate(BaseModel):
    """Approvers to add to or remove from a preset; repeats collapse to one."""

    approvers: list[AgentPresetApproverRef] = Field(
        max_length=MAX_AGENT_PRESET_APPROVERS
    )
