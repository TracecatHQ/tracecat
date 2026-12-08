"""Validation tests for agent preset request schemas."""

import uuid
from datetime import UTC, datetime
from typing import Any, Self, cast

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.sql.schema import CallableColumnDefault

from tracecat.agent.preset.internal_router import (
    PresetCreateRequest,
    PresetUpdateRequest,
)
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
)
from tracecat.agent.preset.schemas import (
    INHERITED_MODEL_SENTINEL,
    AgentPresetCreate,
    AgentPresetRead,
    AgentPresetToolSummary,
    AgentPresetUpdate,
    build_agent_preset_read_minimal,
    build_agent_preset_tool_summary,
    build_subagent_eligibility,
    is_inherited_model,
)
from tracecat.agent.preset.types import EffectivePresetTools
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    AnyAttachedSubagentRef,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
)
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.db.models import AgentPreset, AgentPresetVersion
from tracecat.workspace_sync.schemas import AgentPresetResourceSpec
from tracecat.workspace_sync.serialization import serialize_yaml_model


def make_agent_preset(
    *,
    name: str = "Preset",
    slug: str = "preset",
    tool_approvals: dict[str, bool] | None = None,
    agents: dict[str, object] | None = None,
    enable_internet_access: bool = False,
    use_in_chat: bool = False,
    inherit_default_model: bool = False,
) -> AgentPreset:
    timestamp = datetime(2026, 3, 9, tzinfo=UTC)
    return AgentPreset(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name=name,
        slug=slug,
        description=None,
        use_in_chat=use_in_chat,
        model_provider=(
            INHERITED_MODEL_SENTINEL if inherit_default_model else "openai"
        ),
        model_name=(
            INHERITED_MODEL_SENTINEL if inherit_default_model else "gpt-4o-mini"
        ),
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
        enable_thinking=True,
    )

    assert payload.name == "Triage preset"
    assert payload.slug == "triage-preset"
    assert payload.model_name == "gpt-4o-mini"
    assert payload.model_provider == "openai"
    assert payload.use_in_chat is False


def test_agent_preset_create_rejects_catalog_without_legacy_model_fields() -> None:
    with pytest.raises(ValidationError):
        AgentPresetCreate.model_validate(
            {
                "name": "Catalog preset",
                "catalog_id": str(uuid.uuid4()),
            }
        )


def test_agent_preset_create_requires_model_fields_without_catalog_id() -> None:
    with pytest.raises(ValidationError):
        AgentPresetCreate.model_validate({"name": "Legacy preset"})


def test_agent_preset_create_accepts_skill_binding_without_version() -> None:
    skill_id = uuid.uuid4()

    payload = AgentPresetCreate.model_validate(
        {
            "name": "Skill-only preset",
            "model_name": "gpt-4o-mini",
            "model_provider": "openai",
            "skills": [{"skill_id": str(skill_id)}],
        }
    )

    assert payload.skills is not None
    assert payload.skills[0].skill_id == skill_id
    assert payload.skills[0].model_dump(mode="json") == {"skill_id": str(skill_id)}


def test_agent_preset_create_ignores_legacy_skill_version_id() -> None:
    skill_id = uuid.uuid4()

    payload = AgentPresetCreate.model_validate(
        {
            "name": "Legacy skill binding",
            "model_name": "gpt-4o-mini",
            "model_provider": "openai",
            "skills": [
                {
                    "skill_id": str(skill_id),
                    "skill_version_id": str(uuid.uuid4()),
                }
            ],
        }
    )

    assert payload.skills is not None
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


def test_agent_preset_read_schema_accepts_legacy_whitespace_model_fields() -> None:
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
            "enable_thinking": True,
            "enable_internet_access": False,
            "current_version_id": None,
            "created_at": "2026-03-09T00:00:00Z",
            "updated_at": "2026-03-09T00:00:00Z",
        }
    )

    assert payload.model_name == "   "
    assert payload.model_provider == "   "
    assert payload.enable_thinking is True


def test_agent_preset_read_minimal_exposes_capabilities() -> None:
    payload = build_agent_preset_read_minimal(
        make_agent_preset(
            name="Approval preset",
            slug="approval-preset",
            tool_approvals={
                "core.http_request": False,
                "core.cases.create_case": True,
            },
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


def test_agent_preset_read_minimal_exposes_current_version_subagent_eligibility() -> (
    None
):
    payload = build_agent_preset_read_minimal(
        make_agent_preset(
            name="Parent preset",
            slug="parent-preset",
            tool_approvals={"core.http_request": True},
            agents={"subagents": []},
        ),
        supports_subagent_approvals=False,
    )

    dumped = payload.model_dump(mode="json")
    assert dumped["current_version_subagent_eligibility"] == {
        "eligible": False,
        "reasons": ["tool_approvals"],
        "message": (
            "This version requires manual approvals, which are not supported for "
            "preset subagents yet."
        ),
    }
    assert dumped["capabilities"] == ["approvals"]
    assert "agents" not in dumped


def test_build_subagent_eligibility_allows_no_attached_children() -> None:
    eligibility = build_subagent_eligibility(
        agents_config={"subagents": []},
        tool_approvals={"core.http_request": False},
        supports_subagent_approvals=False,
    )

    assert eligibility.eligible is True
    assert eligibility.reasons == []


def test_build_subagent_eligibility_allows_approvals_when_a_backend_runs_them() -> None:
    eligibility = build_subagent_eligibility(
        agents_config={"subagents": []},
        tool_approvals={"core.http_request": True},
        supports_subagent_approvals=True,
    )

    assert eligibility.eligible is True
    assert eligibility.reasons == []
    assert eligibility.message is None
    assert eligibility.message is None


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


def test_agents_config_rejects_misspelled_subagents_field() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AgentSubagentsConfig.model_validate({"subagent": [{"preset": "analyst"}]})


def test_build_subagent_eligibility_rejects_nested_subagents() -> None:
    eligibility = build_subagent_eligibility(
        agents_config={
            "subagents": [{"preset": "nested-child"}],
        },
        tool_approvals={"core.http_request": True},
        supports_subagent_approvals=True,
    )

    assert eligibility.eligible is False
    assert eligibility.reasons == ["subagents_attached"]
    assert eligibility.message == (
        "This version defines its own subagents. Remove those subagents before "
        "attaching this version as a subagent."
    )


@pytest.mark.parametrize(
    "field_name",
    [
        "inherit_default_model",
        "retries",
        "enable_thinking",
        "enable_internet_access",
    ],
)
def test_agent_preset_update_rejects_null_for_non_nullable_fields(
    field_name: str,
) -> None:
    with pytest.raises(ValidationError, match="cannot be null"):
        AgentPresetUpdate.model_validate({field_name: None})


def test_agent_preset_create_accepts_inherit_default_model_without_model() -> None:
    payload = AgentPresetCreate.model_validate(
        {"name": "Builtin triage", "inherit_default_model": True}
    )

    assert payload.inherit_default_model is True
    assert payload.model_name is None
    assert payload.model_provider is None
    assert payload.catalog_id is None


@pytest.mark.parametrize(
    "extra",
    [
        {"model_name": "gpt-4o-mini"},
        {"model_provider": "openai"},
        {"catalog_id": str(uuid.uuid4())},
        {"base_url": "https://example.com/v1"},
    ],
)
def test_agent_preset_create_and_update_reject_inherit_with_explicit_model(
    extra: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match="inherit_default_model"):
        AgentPresetCreate.model_validate(
            {"name": "Conflict preset", "inherit_default_model": True, **extra}
        )
    with pytest.raises(ValidationError, match="inherit_default_model"):
        AgentPresetUpdate.model_validate({"inherit_default_model": True, **extra})


def test_agent_preset_read_minimal_accepts_inherited_model() -> None:
    payload = build_agent_preset_read_minimal(
        make_agent_preset(
            name="Inherited preset",
            slug="inherited-preset",
            inherit_default_model=True,
        ),
        supports_subagent_approvals=False,
    )

    assert payload.inherit_default_model is True
    assert payload.model_name is None
    assert payload.model_provider is None


def test_agent_preset_read_minimal_does_not_raise_on_half_sentinel_rows() -> None:
    # An old pod can write the sentinel into one field only. Reads must not
    # raise, and the row is not inheriting; run resolution rejects it.
    preset = make_agent_preset(name="Half sentinel", slug="half-sentinel")
    preset.model_name = INHERITED_MODEL_SENTINEL

    payload = build_agent_preset_read_minimal(preset, supports_subagent_approvals=False)

    assert payload.inherit_default_model is False
    assert payload.model_name == INHERITED_MODEL_SENTINEL
    assert payload.model_provider == "openai"


def test_is_inherited_model_needs_both_sentinels() -> None:
    assert is_inherited_model(INHERITED_MODEL_SENTINEL, INHERITED_MODEL_SENTINEL)
    assert not is_inherited_model(INHERITED_MODEL_SENTINEL, "openai")
    assert not is_inherited_model("gpt-4o-mini", INHERITED_MODEL_SENTINEL)
    assert not is_inherited_model(None, None)


def test_sync_spec_omits_inherit_default_model_for_pinned_presets() -> None:
    pinned = AgentPresetResourceSpec(
        id="p1",
        slug="pinned",
        name="Pinned",
        model_name="gpt-4o-mini",
        model_provider="openai",
    )
    inheriting = AgentPresetResourceSpec(
        id="p2",
        slug="inheriting",
        name="Inheriting",
        inherit_default_model=True,
    )

    assert "inherit_default_model" not in serialize_yaml_model(pinned)
    assert "inherit_default_model: true" in serialize_yaml_model(inheriting)


def test_agent_preset_write_schemas_reject_inherited_model_sentinel() -> None:
    from tracecat.agent.preset.service import _preset_values
    from tracecat.workspace_sync.schemas import AgentPresetResourceSpec

    with pytest.raises(ValidationError, match="reserved"):
        AgentPresetCreate.model_validate(
            {
                "name": "Bad sentinel",
                "model_name": INHERITED_MODEL_SENTINEL,
                "model_provider": "openai",
            }
        )
    with pytest.raises(ValidationError, match="reserved"):
        AgentPresetUpdate.model_validate({"model_provider": INHERITED_MODEL_SENTINEL})
    with pytest.raises(ValidationError, match="reserved"):
        AgentPresetResourceSpec(
            id="p1",
            slug="bad-sync-preset",
            name="Bad sync preset",
            inherit_default_model=False,
            model_name=INHERITED_MODEL_SENTINEL,
            model_provider="openai",
        )

    inheriting = make_agent_preset(
        name="Managed inheriting",
        slug="managed-inheriting",
        inherit_default_model=True,
    )
    assert _preset_values(
        inheriting, ("inherit_default_model", "model_name", "model_provider")
    ) == {
        "inherit_default_model": True,
        "model_name": None,
        "model_provider": None,
    }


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
