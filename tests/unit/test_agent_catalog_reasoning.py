"""A requested reasoning effort resolves to a level the model accepts."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from typing import get_args

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry.sdk.agents import ReasoningEffort

from tracecat.agent.catalog import model_lookup, reasoning
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    read_default_reasoning_level,
    read_reasoning_levels,
    resolve_reasoning_effort,
)
from tracecat.agent.catalog.schemas import AgentCatalogRead
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import (
    AgentExecutorInput,
    SandboxedAgentExecutor,
    _config_with_catalog_facts,
)
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.db.models import AgentCatalog, Organization

OFF, MINIMAL, LOW, MEDIUM, HIGH, XHIGH, MAX = ReasoningLevel
CLAUDE_CODE_LEVELS = frozenset(ReasoningLevel) - {MINIMAL}


@pytest.fixture
def warning_caplog(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    sink_id = reasoning.logger.add(
        caplog.handler,
        level="WARNING",
        format="{message} | {extra}",
    )
    with caplog.at_level("WARNING"):
        try:
            yield caplog
        finally:
            reasoning.logger.remove(sink_id)


@pytest.mark.parametrize(
    ("requested", "supported", "expected"),
    [
        # Supported levels pass through.
        (HIGH, (OFF, LOW, MEDIUM, HIGH), HIGH),
        (OFF, (OFF, LOW, MEDIUM, HIGH), OFF),
        # Unsupported levels drop to the nearest lower one.
        (MAX, (OFF, LOW, MEDIUM, HIGH), HIGH),
        (XHIGH, (OFF, LOW, MEDIUM, HIGH, MAX), HIGH),
        (MEDIUM, (MINIMAL, LOW, HIGH), LOW),
        # Nothing lower: the model's lowest level, as for off on always-on models.
        (OFF, (LOW, MEDIUM, HIGH, XHIGH, MAX), LOW),
        (LOW, (MEDIUM, HIGH, XHIGH), MEDIUM),
        (MINIMAL, (HIGH,), HIGH),
        # A level above off never drops to off on a reasoning model.
        (MINIMAL, (OFF, LOW, HIGH), LOW),
        (LOW, (OFF, HIGH), HIGH),
        (MEDIUM, (OFF, LOW, HIGH), LOW),
    ],
)
def test_unsupported_level_falls_back_and_warns(
    requested: ReasoningLevel,
    supported: Sequence[ReasoningLevel],
    expected: ReasoningLevel,
    warning_caplog: pytest.LogCaptureFixture,
) -> None:
    resolved = resolve_reasoning_effort(requested, supported, model_name="model-x")

    assert resolved == expected
    if requested == expected:
        assert warning_caplog.records == []
    else:
        assert len(warning_caplog.records) == 1
        message = warning_caplog.records[0].getMessage()
        assert "'model_name': 'model-x'" in message
        assert f"'requested_reasoning_effort': '{requested.value}'" in message
        assert f"'reasoning_effort': '{expected.value}'" in message


@pytest.mark.parametrize("requested", list(ReasoningLevel))
def test_non_reasoning_model_runs_off_silently(
    requested: ReasoningLevel, warning_caplog: pytest.LogCaptureFixture
) -> None:
    assert resolve_reasoning_effort(requested, (OFF,), model_name="m") == OFF
    assert warning_caplog.records == []


@pytest.mark.parametrize("requested", list(ReasoningLevel))
def test_unknown_model_levels_pass_through(
    requested: ReasoningLevel, warning_caplog: pytest.LogCaptureFixture
) -> None:
    assert resolve_reasoning_effort(requested, None, model_name="m") == requested
    assert warning_caplog.records == []


@pytest.mark.parametrize(
    ("requested", "supported", "model_default", "expected"),
    [
        # No level requested runs the catalog default.
        (None, (OFF, LOW, MEDIUM, HIGH), HIGH, HIGH),
        (None, None, MEDIUM, MEDIUM),
        # A default the model does not accept is clamped like a requested level.
        (None, (OFF, LOW, MEDIUM), XHIGH, MEDIUM),
        (None, (OFF,), HIGH, OFF),
        # Without a catalog default, no level is sent.
        (None, (OFF, LOW, MEDIUM, HIGH), None, None),
        (None, None, None, None),
        (None, (OFF,), None, None),
        # An explicit level ignores the default.
        (LOW, (OFF, LOW, MEDIUM, HIGH), HIGH, LOW),
        (MAX, (OFF, LOW, HIGH), LOW, HIGH),
    ],
)
def test_model_default_request_resolves_catalog_default(
    requested: ReasoningLevel | None,
    supported: tuple[ReasoningLevel, ...] | None,
    model_default: ReasoningLevel | None,
    expected: ReasoningLevel | None,
) -> None:
    config = _config_with_catalog_facts(
        SandboxAgentConfig(
            model_name="gpt-5", model_provider="openai", reasoning_effort=requested
        ),
        CatalogModelFacts(
            reasoning_levels=supported, default_reasoning_level=model_default
        ),
    )

    assert config.reasoning_effort == expected


@pytest.mark.parametrize(
    "supported",
    [
        # gpt-5.1 can turn reasoning off, but minimal still reasons.
        (OFF, MINIMAL, LOW, MEDIUM, HIGH),
        (MINIMAL, LOW, MEDIUM, HIGH),
        None,
    ],
)
def test_runtime_levels_narrow_the_model_levels(
    supported: tuple[ReasoningLevel, ...] | None,
    warning_caplog: pytest.LogCaptureFixture,
) -> None:
    resolved = resolve_reasoning_effort(
        MINIMAL,
        supported,
        model_name="m",
        runtime_supported=CLAUDE_CODE_LEVELS,
    )

    assert resolved == LOW
    assert len(warning_caplog.records) == 1


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (None, None),
        ({}, None),
        ({"reasoning_levels": []}, None),
        ({"reasoning_levels": ["unknown"]}, None),
        ({"reasoning_levels": "high"}, None),
        ({"reasoning_levels": ["off", "high"]}, (OFF, HIGH)),
    ],
)
def test_read_reasoning_levels(
    metadata: dict[str, object] | None,
    expected: tuple[ReasoningLevel, ...] | None,
) -> None:
    assert read_reasoning_levels(metadata) == expected


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (None, None),
        ({}, None),
        ({"default_reasoning_level": None}, None),
        ({"default_reasoning_level": "unknown"}, None),
        ({"default_reasoning_level": ["high"]}, None),
        ({"default_reasoning_level": "medium"}, MEDIUM),
    ],
)
def test_read_default_reasoning_level(
    metadata: dict[str, object] | None, expected: ReasoningLevel | None
) -> None:
    assert read_default_reasoning_level(metadata) == expected


def test_catalog_facts_expose_default_reasoning_level() -> None:
    facts = CatalogModelFacts.from_metadata(
        {"reasoning_levels": ["low", "high"], "default_reasoning_level": "high"}
    )

    assert facts.reasoning_levels == (LOW, HIGH)
    assert facts.default_reasoning_level == HIGH
    assert CatalogModelFacts.from_metadata({}).default_reasoning_level is None


def test_catalog_read_exposes_reasoning_levels() -> None:
    def read(metadata: dict[str, object]) -> AgentCatalogRead:
        return AgentCatalogRead(
            id=uuid.uuid4(),
            custom_provider_id=None,
            organization_id=None,
            model_provider="openai",
            model_name="gpt-5",
            model_metadata=metadata,
        )

    assert read({"reasoning_levels": ["minimal", "high"]}).reasoning_levels == [
        MINIMAL,
        HIGH,
    ]
    assert read({}).reasoning_levels is None


@pytest.fixture
def catalog_lookup_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncSession:
    """Read catalog rows through the test's transaction."""

    @asynccontextmanager
    async def use_test_session(**_: object) -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        model_lookup, "get_async_session_tenant_context_manager", use_test_session
    )
    return session


def _catalog_row(
    organization_id: uuid.UUID | None,
    levels: list[str],
    *,
    model_name: str,
    default_level: str | None = None,
) -> AgentCatalog:
    metadata: dict[str, object] = {"reasoning_levels": levels}
    if default_level is not None:
        metadata["default_reasoning_level"] = default_level
    return AgentCatalog(
        organization_id=organization_id,
        model_provider="openai",
        model_name=f"{model_name}-{uuid.uuid4().hex[:6]}",
        model_metadata=metadata,
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.usefixtures("catalog_lookup_session")
async def test_load_selected_model_facts_reads_visible_reasoning_levels(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    other_org = Organization(
        id=uuid.uuid4(), name="Other", slug=f"other-{uuid.uuid4().hex[:8]}"
    )
    session.add(other_org)
    await session.flush()
    platform_row = _catalog_row(None, ["minimal", "low", "high"], model_name="gpt")
    org_row = _catalog_row(svc_organization.id, ["off", "high"], model_name="org")
    foreign_row = _catalog_row(other_org.id, ["max"], model_name="foreign")
    session.add_all([platform_row, org_row, foreign_row])
    await session.flush()

    async def load(row: AgentCatalog, *, by_id: bool) -> object:
        selection = SandboxAgentConfig(
            model_provider=row.model_provider,
            model_name=row.model_name,
            catalog_id=row.id if by_id else None,
        )
        [facts] = await model_lookup.load_selected_model_facts(
            svc_organization.id, [selection]
        )
        return facts.reasoning_levels

    assert await load(platform_row, by_id=True) == (MINIMAL, LOW, HIGH)
    # Legacy configs without a catalog id read the platform row.
    assert await load(platform_row, by_id=False) == (MINIMAL, LOW, HIGH)
    assert await load(org_row, by_id=True) == (OFF, HIGH)
    # Org rows are not platform rows, and other orgs' rows are invisible.
    assert await load(org_row, by_id=False) is None
    assert await load(foreign_row, by_id=True) is None


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.usefixtures("catalog_lookup_session")
async def test_executor_resolves_root_and_subagent_efforts(
    session: AsyncSession,
    svc_role: Role,
    warning_caplog: pytest.LogCaptureFixture,
) -> None:
    # gpt-5 cannot turn reasoning off.
    root_row = _catalog_row(
        None, ["minimal", "low", "medium", "high"], model_name="gpt-5"
    )
    subagent_row = _catalog_row(
        None, ["off", "minimal", "low", "medium", "high"], model_name="gpt-5.1"
    )
    session.add_all([root_row, subagent_row])
    await session.flush()

    assert svc_role.workspace_id is not None
    executor = SandboxedAgentExecutor(
        input=AgentExecutorInput(
            session_id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            user_prompt="hi",
            config=AgentConfig(
                model_name=root_row.model_name,
                model_provider="openai",
                catalog_id=root_row.id,
                reasoning_effort=OFF,
            ),
            role=svc_role,
            mcp_auth_token="mcp",
            llm_gateway_auth_token="llm",
            subagents=[
                SandboxSubagentConfig(
                    alias="analyst",
                    description="Analyze.",
                    prompt="Analyze.",
                    config=SandboxAgentConfig(
                        model_name=subagent_row.model_name,
                        model_provider="openai",
                        catalog_id=subagent_row.id,
                        reasoning_effort=MAX,
                    ),
                    mcp_auth_token="sub",
                )
            ],
        )
    )

    payload = await executor._with_catalog_model_facts(
        executor._build_runtime_init_payload()
    )

    # Off runs the root model's lowest level.
    assert payload.config.reasoning_effort == MINIMAL
    # Each subagent resolves against its own model.
    assert payload.subagents[0].config.reasoning_effort == HIGH
    assert len(warning_caplog.records) == 2


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.usefixtures("catalog_lookup_session")
async def test_executor_resolves_model_default_efforts(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    # The catalog default is clamped to the levels the model accepts.
    root_row = _catalog_row(
        None, ["low", "medium", "high"], model_name="gpt-5", default_level="xhigh"
    )
    subagent_row = _catalog_row(None, ["low", "high"], model_name="gpt-5.1")
    session.add_all([root_row, subagent_row])
    await session.flush()

    assert svc_role.workspace_id is not None
    executor = SandboxedAgentExecutor(
        input=AgentExecutorInput(
            session_id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            user_prompt="hi",
            config=AgentConfig(
                model_name=root_row.model_name,
                model_provider="openai",
                catalog_id=root_row.id,
            ),
            role=svc_role,
            mcp_auth_token="mcp",
            llm_gateway_auth_token="llm",
            subagents=[
                SandboxSubagentConfig(
                    alias="analyst",
                    description="Analyze.",
                    prompt="Analyze.",
                    config=SandboxAgentConfig(
                        model_name=subagent_row.model_name,
                        model_provider="openai",
                        catalog_id=subagent_row.id,
                    ),
                    mcp_auth_token="sub",
                )
            ],
        )
    )

    payload = await executor._with_catalog_model_facts(
        executor._build_runtime_init_payload()
    )

    assert payload.config.reasoning_effort == HIGH
    # No catalog default: no level, so the provider's default applies.
    assert payload.subagents[0].config.reasoning_effort is None


_SYNTHETIC_PROFILE_ARN = (
    "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/synthetic"
)


@pytest.mark.parametrize(
    ("provider", "metadata", "expected"),
    [
        # A profile ARN names no model, so the foundation model comes first.
        (
            "bedrock",
            {
                "inference_profile_id": _SYNTHETIC_PROFILE_ARN,
                "foundation_model_id": "amazon.nova-pro-v1:0",
            },
            "amazon.nova-pro-v1:0",
        ),
        ("bedrock", {"inference_profile_id": _SYNTHETIC_PROFILE_ARN}, _SYNTHETIC_PROFILE_ARN),
        ("bedrock", {"model_id": "openai.gpt-oss-120b-1:0"}, "openai.gpt-oss-120b-1:0"),
        ("vertex_ai", {"vertex_model": "gemini-2.5-pro"}, "gemini-2.5-pro"),
        ("azure_ai", {"azure_ai_model_name": "claude-sonnet-4-5"}, "claude-sonnet-4-5"),
        # A deployment name is not a model; other providers' names are their models.
        ("azure_openai", {"deployment_name": "prod"}, None),
        ("anthropic", {"model_id": "claude-sonnet-4-5"}, None),
        ("vertex_ai", {"vertex_model": ""}, None),
        ("vertex_ai", None, None),
    ],
)  # fmt: skip
def test_catalog_target_model_name(
    provider: str, metadata: dict[str, object] | None, expected: str | None
) -> None:
    assert model_lookup.catalog_target_model_name(provider, metadata) == expected


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.usefixtures("catalog_lookup_session")
async def test_executor_classes_cloud_rows_by_their_target(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    levels = ["minimal", "low", "medium", "high"]
    # Display names are free text on cloud rows.
    bedrock_claude = AgentCatalog(
        organization_id=svc_role.organization_id,
        model_provider="bedrock",
        model_name=f"prod-assistant-{uuid.uuid4().hex[:6]}",
        model_metadata={
            "reasoning_levels": levels,
            "inference_profile_id": _SYNTHETIC_PROFILE_ARN,
            "foundation_model_id": "anthropic.claude-sonnet-4-5-20250929-v1:0",
        },
    )
    vertex_gemini = AgentCatalog(
        organization_id=svc_role.organization_id,
        model_provider="vertex_ai",
        model_name=f"claude-alt-{uuid.uuid4().hex[:6]}",
        model_metadata={"reasoning_levels": levels, "vertex_model": "gemini-2.5-pro"},
    )
    session.add_all([bedrock_claude, vertex_gemini])
    await session.flush()

    assert svc_role.workspace_id is not None
    executor = SandboxedAgentExecutor(
        input=AgentExecutorInput(
            session_id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            user_prompt="hi",
            config=AgentConfig(
                model_name=bedrock_claude.model_name,
                model_provider="bedrock",
                catalog_id=bedrock_claude.id,
                reasoning_effort=MINIMAL,
            ),
            role=svc_role,
            mcp_auth_token="mcp",
            llm_gateway_auth_token="llm",
            subagents=[
                SandboxSubagentConfig(
                    alias="analyst",
                    description="Analyze.",
                    prompt="Analyze.",
                    config=SandboxAgentConfig(
                        model_name=vertex_gemini.model_name,
                        model_provider="vertex_ai",
                        catalog_id=vertex_gemini.id,
                        reasoning_effort=MINIMAL,
                    ),
                    mcp_auth_token="sub",
                )
            ],
        )
    )

    payload = await executor._with_catalog_model_facts(
        executor._build_runtime_init_payload()
    )

    root, [subagent] = payload.config, payload.subagents
    assert root.target_model_name == "anthropic.claude-sonnet-4-5-20250929-v1:0"
    assert subagent.config.target_model_name == "gemini-2.5-pro"
    # Claude Code cannot send minimal to Claude; Gemini takes it.
    assert root.reasoning_effort == LOW
    assert subagent.config.reasoning_effort == MINIMAL


def test_registry_reasoning_effort_matches_levels() -> None:
    assert get_args(ReasoningEffort.__value__) == tuple(
        level.value for level in ReasoningLevel
    )
