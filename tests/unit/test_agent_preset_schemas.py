"""Validation tests for agent preset request schemas."""

import uuid
from datetime import UTC, datetime
from typing import Any, Self, cast

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.sql.schema import CallableColumnDefault

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.preset.internal_router import (
    PresetCreateRequest,
    PresetUpdateRequest,
)
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
)
from tracecat.agent.preset.schemas import (
    AgentPresetCreate,
    AgentPresetRead,
    AgentPresetToolSummary,
    AgentPresetUpdate,
    build_agent_preset_read_minimal,
    build_agent_preset_tool_summary,
    build_subagent_eligibility,
)
from tracecat.agent.preset.service import resolve_legacy_enable_thinking
from tracecat.agent.preset.types import EffectivePresetTools
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    AnyAttachedSubagentRef,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
)
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.db.models import AgentPreset, AgentPresetVersion


def make_agent_preset(
    *,
    name: str = "Preset",
    slug: str = "preset",
    tool_approvals: dict[str, bool] | None = None,
    agents: dict[str, object] | None = None,
    enable_internet_access: bool = False,
    use_in_chat: bool = False,
) -> AgentPreset:
    timestamp = datetime(2026, 3, 9, tzinfo=UTC)
    return AgentPreset(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name=name,
        slug=slug,
        description=None,
        use_in_chat=use_in_chat,
        model_provider="openai",
        model_name="gpt-4o-mini",
        current_version_id=None,
        tool_approvals=tool_approvals,
        agents=agents or {},
        enable_internet_access=enable_internet_access,
        created_at=timestamp,
        updated_at=timestamp,
    )


def test_agent_preset_create_trims_required_fields() -> None:
    payload = AgentPresetCreate(
        name="  Triage preset  ",
        slug="  triage-preset  ",
        description="trim check",
        instructions=None,
        model_name="  gpt-4o-mini  ",
        model_provider="  openai  ",
        base_url=None,
        output_type=None,
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        retries=3,
        reasoning_effort=ReasoningLevel.MEDIUM,
    )

    assert payload.name == "Triage preset"
    assert payload.slug == "triage-preset"
    assert payload.model_name == "gpt-4o-mini"
    assert payload.model_provider == "openai"
    assert payload.use_in_chat is False


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "Catalog preset", "catalog_id": str(uuid.uuid4())},
        {"name": "Legacy preset"},
    ],
)
def test_agent_preset_create_requires_model_fields(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AgentPresetCreate.model_validate(payload)


@pytest.mark.parametrize(
    "extra_skill_fields", [{}, {"skill_version_id": str(uuid.uuid4())}]
)
def test_agent_preset_create_skill_binding_ignores_legacy_version_id(
    extra_skill_fields: dict[str, str],
) -> None:
    skill_id = uuid.uuid4()
    payload = AgentPresetCreate.model_validate(
        {
            "name": "Skill preset",
            "model_name": "gpt-4o-mini",
            "model_provider": "openai",
            "skills": [{"skill_id": str(skill_id), **extra_skill_fields}],
        }
    )

    assert payload.skills is not None
    assert payload.skills[0].skill_id == skill_id
    assert payload.skills[0].model_dump(mode="json") == {"skill_id": str(skill_id)}


@pytest.mark.parametrize(
    ("schema_cls", "kwargs"),
    [
        (
            AgentPresetUpdate,
            {
                "name": "   ",
                "model_name": "gpt-4o-mini",
                "model_provider": "openai",
            },
        ),
        (
            PresetCreateRequest,
            {
                "name": "   ",
                "slug": "triage-preset",
                "model_name": "gpt-4o-mini",
                "model_provider": "openai",
            },
        ),
        (
            PresetUpdateRequest,
            {
                "name": "   ",
            },
        ),
    ],
)
def test_agent_preset_request_schemas_reject_blank_trimmed_values(
    schema_cls: type[BaseModel],
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        schema_cls.model_validate(kwargs)


@pytest.mark.parametrize("schema_cls", [PresetCreateRequest, PresetUpdateRequest])
def test_internal_agent_preset_request_schemas_reject_invalid_catalog_id(
    schema_cls: type[BaseModel],
) -> None:
    with pytest.raises(ValidationError):
        schema_cls.model_validate(
            {
                "name": "Triage preset",
                "catalog_id": "not-a-uuid",
            }
        )


@pytest.mark.parametrize(
    ("thinking_fields", "expected"),
    [
        ({"reasoning_effort": "xhigh"}, ReasoningLevel.XHIGH),
        # Rows written before reasoning_effort carry only the legacy flag.
        ({"enable_thinking": True}, ReasoningLevel.HIGH),
        ({"enable_thinking": False}, ReasoningLevel.OFF),
    ],
    ids=["current", "legacy-on", "legacy-off"],
)
def test_agent_preset_read_schema_accepts_legacy_whitespace_model_fields(
    thinking_fields: dict[str, object], expected: ReasoningLevel
) -> None:
    payload = AgentPresetRead.model_validate(
        {
            "id": "522b4d28-ae2b-4705-bb53-c3aa9071fe16",
            "workspace_id": "6b2bb4d8-8461-486d-b4ca-e10a5a19d2f2",
            "name": "Legacy preset",
            "slug": "legacy-preset",
            "description": None,
            "instructions": None,
            "model_name": "   ",
            "model_provider": "   ",
            "base_url": None,
            "output_type": None,
            "actions": None,
            "namespaces": None,
            "tool_approvals": None,
            "mcp_integrations": None,
            "retries": 3,
            **thinking_fields,
            "enable_internet_access": False,
            "current_version_id": None,
            "created_at": "2026-03-09T00:00:00Z",
            "updated_at": "2026-03-09T00:00:00Z",
        }
    )

    assert payload.model_name == "   "
    assert payload.model_provider == "   "
    assert payload.reasoning_effort == expected
    assert payload.enable_thinking is (expected != ReasoningLevel.OFF)


def test_agent_preset_read_minimal_exposes_capabilities_and_eligibility() -> None:
    payload = build_agent_preset_read_minimal(
        make_agent_preset(
            name="Approval preset",
            slug="approval-preset",
            tool_approvals={
                "core.http_request": False,
                "core.cases.create_case": True,
            },
            agents={"subagents": []},
            enable_internet_access=True,
        ),
        supports_subagent_approvals=False,
    )

    dumped = payload.model_dump(mode="json")
    assert payload.tool_summary == AgentPresetToolSummary()
    assert dumped["capabilities"] == ["approvals", "internet_access"]
    assert dumped["current_version_subagent_eligibility"] == {
        "eligible": False,
        "reasons": ["tool_approvals"],
        "message": (
            "This version requires manual approvals, which are not supported for "
            "preset subagents yet."
        ),
    }
    assert "tool_approvals" not in dumped
    assert "agents" not in dumped


@pytest.mark.parametrize(
    (
        "agents_config",
        "tool_approvals",
        "supports_approvals",
        "eligible",
        "reasons",
        "message",
    ),
    [
        ({"subagents": []}, {"core.http_request": False}, False, True, [], None),
        ({"subagents": []}, {"core.http_request": True}, True, True, [], None),
        (
            {"subagents": [{"preset": "nested-child"}]},
            {"core.http_request": True},
            True,
            False,
            ["subagents_attached"],
            "This version defines its own subagents. Remove those subagents before "
            "attaching this version as a subagent.",
        ),
    ],
)
def test_build_subagent_eligibility(
    agents_config: dict[str, object],
    tool_approvals: dict[str, bool],
    supports_approvals: bool,
    eligible: bool,
    reasons: list[str],
    message: str | None,
) -> None:
    eligibility = build_subagent_eligibility(
        agents_config=agents_config,
        tool_approvals=tool_approvals,
        supports_subagent_approvals=supports_approvals,
    )

    assert eligibility.eligible is eligible
    assert eligibility.reasons == reasons
    assert eligibility.message == message


class LegacyAgentsConfig(BaseModel):
    """The pre-removal reader contract, including its enabled validator."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(default=False)
    subagents: list[AnyAttachedSubagentRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_subagents_enabled(self) -> Self:
        if not self.enabled and self.subagents:
            raise ValueError("subagents require enabled=true")
        return self


@pytest.mark.parametrize("enabled", [None, True, False])
@pytest.mark.parametrize("model", [AgentSubagentsConfig, ResolvedAgentsConfig])
def test_agents_config_normalizes_deprecated_enabled_for_old_readers(
    enabled: bool | None,
    model: type[AgentSubagentsConfig] | type[ResolvedAgentsConfig],
) -> None:
    payload: dict[str, object] = {
        "subagents": [
            {
                "preset": "analyst",
                "preset_id": str(uuid.uuid4()),
                "preset_version_id": str(uuid.uuid4()),
            }
        ]
    }
    if enabled is not None:
        payload["enabled"] = enabled
    config = model.model_validate(payload)
    dumped = config.model_dump(mode="json")
    assert dumped["enabled"] is True
    assert [
        ref.preset for ref in LegacyAgentsConfig.model_validate(dumped).subagents
    ] == ["analyst"]


class LegacyRuntimeAgentsConfig(BaseModel):
    """Previous workflow worker's activity-result and binding conversion."""

    enabled: bool = Field(default=False)
    subagents: list[ResolvedSubagentConfig] = Field(default_factory=list)

    def to_agents_binding(self) -> LegacyAgentsConfig:
        return LegacyAgentsConfig(
            enabled=self.enabled,
            subagents=[subagent.binding for subagent in self.subagents],
        )


@pytest.mark.parametrize("enabled", [None, False, True])
def test_runtime_agents_result_is_readable_by_previous_workflow_worker(
    enabled: bool | None,
) -> None:
    child = ResolvedSubagentConfig(
        binding=ResolvedAttachedSubagentRef(
            preset="analyst",
            preset_id=uuid.uuid4(),
            preset_version_id=uuid.uuid4(),
        ),
        description="Analyst",
        prompt="Review the request.",
        config=AgentConfigPayload(
            model_name="gpt-4o-mini", model_provider="openai", retries=3
        ),
    )
    payload: dict[str, object] = {"subagents": [child.model_dump(mode="json")]}
    if enabled is not None:
        payload["enabled"] = enabled
    result = ResolvedAgentsRuntimeConfig.model_validate(payload)
    old_result = LegacyRuntimeAgentsConfig.model_validate_json(result.model_dump_json())

    assert old_result.enabled is True
    assert [ref.preset for ref in old_result.to_agents_binding().subagents] == [
        "analyst"
    ]


@pytest.mark.parametrize("model", [AgentPreset, AgentPresetVersion])
def test_orm_agents_default_validates_against_schema(
    model: type[DeclarativeBase],
) -> None:
    """A row written with the ORM default must validate for both new and old app readers."""
    column = model.__table__.c.agents
    default = column.default
    assert isinstance(default, CallableColumnDefault)

    # SQLAlchemy wraps the zero-arg lambda, so the execution context is unused.
    value = default.arg(cast(Any, None))

    assert value == AgentSubagentsConfig().model_dump(mode="json")
    assert ResolvedAgentsConfig.model_validate(value).subagents == []
    assert column.server_default is not None
    assert (
        str(column.server_default.arg)
        == '\'{"enabled": true, "subagents": []}\'::jsonb'
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"subagent": [{"preset": "analyst"}]},
        {"subagents": [{"preset": "analyst", "max_turn": 3}]},
    ],
)
def test_agents_config_rejects_misspelled_subagents_field(
    payload: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AgentSubagentsConfig.model_validate(payload)


@pytest.mark.parametrize(
    "field_name",
    ["retries", "enable_internet_access", "use_in_chat"],
)
def test_agent_preset_update_rejects_null_for_non_nullable_fields(
    field_name: str,
) -> None:
    with pytest.raises(ValidationError, match="cannot be null"):
        AgentPresetUpdate.model_validate({field_name: None})


_MODEL = {"model_name": "gpt-4o-mini", "model_provider": "openai"}


@pytest.mark.parametrize(
    ("schema", "payload"),
    [
        pytest.param(AgentPresetCreate, {"name": "Triage", **_MODEL}, id="create"),
        pytest.param(
            PresetCreateRequest, {"name": "Triage", **_MODEL}, id="internal-create"
        ),
        pytest.param(AgentPresetUpdate, {}, id="update"),
        pytest.param(PresetUpdateRequest, {}, id="internal-update"),
    ],
)
def test_preset_writes_read_a_null_level_as_high(
    schema: type[
        AgentPresetCreate
        | PresetCreateRequest
        | AgentPresetUpdate
        | PresetUpdateRequest
    ],
    payload: dict[str, Any],
) -> None:
    # A later release sends null for the model's default.
    written = schema.model_validate({**payload, "reasoning_effort": None})

    if isinstance(written, PresetUpdateRequest):
        written = AgentPresetUpdate(**written.model_dump(exclude_unset=True))
    assert written.reasoning_effort == ReasoningLevel.HIGH
    assert "reasoning_effort" in written.model_fields_set


def test_null_level_keeps_the_write_schema_unchanged() -> None:
    schema = AgentPresetCreate.model_json_schema()["properties"]["reasoning_effort"]

    assert "anyOf" not in schema
    assert schema["default"] == ReasoningLevel.HIGH.value


@pytest.mark.parametrize(
    "actions, namespaces",
    [
        ((), []),
        (
            ("tools.virustotal.lookup_url", "core.cases.read", "tools.virustotal.scan"),
            ["core.cases", "tools.virustotal"],
        ),
    ],
)
def test_build_agent_preset_tool_summary(
    actions: tuple[str, ...], namespaces: list[str]
) -> None:
    """Summaries count registry actions and report distinct sorted namespaces."""
    policy = EffectivePresetTools(
        actions=actions,
        skill_actions=(),
        mcp_grants=(),
        mcp_slugs=(),
        tool_approvals={},
        requires_internet_access=False,
        blocked_tools=(),
        internet_sources=(),
    )
    assert build_agent_preset_tool_summary(policy) == AgentPresetToolSummary(
        tool_count=len(actions), namespaces=namespaces
    )


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"enable_thinking": False}, ReasoningLevel.OFF),
        ({"enable_thinking": "false"}, ReasoningLevel.OFF),
        ({"enable_thinking": False, "reasoning_effort": "high"}, ReasoningLevel.HIGH),
        ({"enable_thinking": True, "reasoning_effort": "max"}, ReasoningLevel.MAX),
    ],
    ids=["legacy-off", "legacy-string", "explicit-level-wins", "explicit-max-wins"],
)
def test_agent_preset_update_reads_legacy_enable_thinking(
    data: dict[str, object], expected: ReasoningLevel
) -> None:
    update = AgentPresetUpdate.model_validate(data)

    assert update.model_dump(exclude_unset=True) == {"reasoning_effort": expected}


@pytest.mark.parametrize("enable_thinking", [True, 1, "true"])
def test_agent_preset_update_legacy_thinking_on_only_turns_off_presets_on(
    enable_thinking: object,
) -> None:
    update = AgentPresetUpdate.model_validate({"enable_thinking": enable_thinking})

    assert update.model_dump(exclude_unset=True) == {"enable_thinking": True}
    assert resolve_legacy_enable_thinking(update, ReasoningLevel.OFF).model_dump(
        exclude_unset=True
    ) == {"reasoning_effort": ReasoningLevel.HIGH}
    assert (
        resolve_legacy_enable_thinking(update, ReasoningLevel.LOW).model_dump(
            exclude_unset=True
        )
        == {}
    )


def test_agent_preset_update_treats_null_enable_thinking_as_unset() -> None:
    update = AgentPresetUpdate.model_validate({"enable_thinking": None})

    assert update.model_dump(exclude_unset=True) == {}


def test_agent_preset_update_rejects_invalid_enable_thinking() -> None:
    with pytest.raises(ValidationError):
        AgentPresetUpdate.model_validate({"enable_thinking": "sometimes"})


@pytest.mark.parametrize(
    ("enable_thinking", "dumped"),
    [
        (True, {"enable_thinking": True}),
        (False, {"reasoning_effort": ReasoningLevel.OFF}),
    ],
)
def test_internal_update_request_forwards_legacy_enable_thinking(
    enable_thinking: bool, dumped: dict[str, object]
) -> None:
    # Registry callers reach AgentPresetUpdate through the internal router.
    request = PresetUpdateRequest(enable_thinking=enable_thinking)
    update = AgentPresetUpdate(**request.model_dump(exclude_unset=True))

    assert update.model_dump(exclude_unset=True) == dumped
