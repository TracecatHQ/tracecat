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
    ("requested", "supported", "runtime_supported", "expected", "expect_warning"),
    [
        # Supported levels pass through.
        (HIGH, (OFF, LOW, MEDIUM, HIGH), None, HIGH, False),
        (OFF, (OFF, LOW, MEDIUM, HIGH), None, OFF, False),
        # Unsupported levels drop to the nearest lower one.
        (MAX, (OFF, LOW, MEDIUM, HIGH), None, HIGH, True),
        (XHIGH, (OFF, LOW, MEDIUM, HIGH, MAX), None, HIGH, True),
        (MEDIUM, (MINIMAL, LOW, HIGH), None, LOW, True),
        # Nothing lower: the model's lowest level, as for off on always-on models.
        (OFF, (LOW, MEDIUM, HIGH, XHIGH, MAX), None, LOW, True),
        (LOW, (MEDIUM, HIGH, XHIGH), None, MEDIUM, True),
        (MINIMAL, (HIGH,), None, HIGH, True),
        # A level above off never drops to off on a reasoning model.
        (MINIMAL, (OFF, LOW, HIGH), None, LOW, True),
        (LOW, (OFF, HIGH), None, HIGH, True),
        (MEDIUM, (OFF, LOW, HIGH), None, LOW, True),
        # Non-reasoning models silently run off.
        *((level, (OFF,), None, OFF, False) for level in ReasoningLevel),
        # Unknown model levels pass through silently.
        *((level, None, None, level, False) for level in ReasoningLevel),
        # Runtime limits narrow model levels without dropping minimal to off.
        (MINIMAL, (OFF, MINIMAL, LOW, MEDIUM, HIGH), CLAUDE_CODE_LEVELS, LOW, True),
        (MINIMAL, (MINIMAL, LOW, MEDIUM, HIGH), CLAUDE_CODE_LEVELS, LOW, True),
        (MINIMAL, None, CLAUDE_CODE_LEVELS, LOW, True),
    ],
)
def test_resolve_reasoning_effort_fallback_and_warnings(
    requested: ReasoningLevel,
    supported: Sequence[ReasoningLevel] | None,
    runtime_supported: frozenset[ReasoningLevel] | None,
    expected: ReasoningLevel,
    expect_warning: bool,
    warning_caplog: pytest.LogCaptureFixture,
) -> None:
    resolved = resolve_reasoning_effort(
        requested,
        supported,
        model_name="model-x",
        runtime_supported=runtime_supported,
    )

    assert resolved == expected
    if not expect_warning:
        assert warning_caplog.records == []
    else:
        assert len(warning_caplog.records) == 1
        message = warning_caplog.records[0].getMessage()
        assert "'model_name': 'model-x'" in message
        assert f"'requested_reasoning_effort': '{requested.value}'" in message
        assert f"'reasoning_effort': '{expected.value}'" in message


@pytest.mark.parametrize(
    ("requested", "supported", "model_default", "expected"),
    [
        # No level requested defaults to medium, rounded to nearest supported level.
        (None, (OFF, LOW, MEDIUM, HIGH), HIGH, MEDIUM),
        (None, None, MEDIUM, MEDIUM),
        (None, (OFF, LOW, MEDIUM), XHIGH, MEDIUM),
        (None, (OFF, HIGH), HIGH, HIGH),
        (None, (LOW, HIGH), None, LOW),
        # Off-only / non-reasoning models stay off.
        (None, (OFF,), HIGH, OFF),
        (None, (OFF,), None, OFF),
        # Unknown levels default to medium.
        (None, None, None, MEDIUM),
        # An explicit level ignores the default.
        (LOW, (OFF, LOW, MEDIUM, HIGH), HIGH, LOW),
        (MAX, (OFF, LOW, HIGH), LOW, HIGH),
    ],
)
def test_unset_reasoning_effort_defaults_to_medium_rounded_to_supported(
    requested: ReasoningLevel | None,
    supported: tuple[ReasoningLevel, ...] | None,
    model_default: ReasoningLevel | None,
    expected: ReasoningLevel,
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
    (
        "metadata",
        "expected_levels",
        "expected_raw_default",
        "expected_effective_default",
    ),
    [
        (None, None, None, MEDIUM),
        ({}, None, None, MEDIUM),
        ({"reasoning_levels": [], "default_reasoning_level": None}, None, None, MEDIUM),
        (
            {"reasoning_levels": ["unknown"], "default_reasoning_level": "unknown"},
            None,
            None,
            MEDIUM,
        ),
        (
            {"reasoning_levels": "high", "default_reasoning_level": ["high"]},
            None,
            None,
            MEDIUM,
        ),
        (
            {"reasoning_levels": ["off"], "default_reasoning_level": None},
            (OFF,),
            None,
            OFF,
        ),
        (
            {"reasoning_levels": ["off", "high"], "default_reasoning_level": "medium"},
            (OFF, HIGH),
            MEDIUM,
            HIGH,
        ),
        (
            {"reasoning_levels": ["low", "high"], "default_reasoning_level": "high"},
            (LOW, HIGH),
            HIGH,
            LOW,
        ),
    ],
)
def test_read_catalog_reasoning_facts(
    metadata: dict[str, object] | None,
    expected_levels: tuple[ReasoningLevel, ...] | None,
    expected_raw_default: ReasoningLevel | None,
    expected_effective_default: ReasoningLevel,
) -> None:
    assert read_reasoning_levels(metadata) == expected_levels
    assert read_default_reasoning_level(metadata) == expected_raw_default
    facts = CatalogModelFacts.from_metadata(metadata)
    assert facts.reasoning_levels == expected_levels
    assert facts.default_reasoning_level == expected_raw_default
    read = AgentCatalogRead(
        id=uuid.uuid4(),
        custom_provider_id=None,
        organization_id=None,
        model_provider="openai",
        model_name="gpt-5",
        model_metadata=metadata,
    )
    assert read.reasoning_levels == (
        list(expected_levels) if expected_levels is not None else None
    )
    assert read.default_reasoning_level == expected_effective_default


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
    model_provider: str = "openai",
    default_level: str | None = None,
    extra_metadata: dict[str, object] | None = None,
) -> AgentCatalog:
    metadata: dict[str, object] = {"reasoning_levels": levels, **(extra_metadata or {})}
    if default_level is not None:
        metadata["default_reasoning_level"] = default_level
    return AgentCatalog(
        organization_id=organization_id,
        model_provider=model_provider,
        model_name=f"{model_name}-{uuid.uuid4().hex[:6]}",
        model_metadata=metadata,
    )


def _executor_for(
    svc_role: Role,
    *,
    root_row: AgentCatalog,
    subagent_row: AgentCatalog,
    root_effort: ReasoningLevel | None = None,
    subagent_effort: ReasoningLevel | None = None,
) -> SandboxedAgentExecutor:
    assert svc_role.workspace_id is not None
    return SandboxedAgentExecutor(
        input=AgentExecutorInput(
            session_id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            user_prompt="hi",
            config=AgentConfig(
                model_name=root_row.model_name,
                model_provider=root_row.model_provider,
                catalog_id=root_row.id,
                reasoning_effort=root_effort,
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
                        model_provider=subagent_row.model_provider,
                        catalog_id=subagent_row.id,
                        reasoning_effort=subagent_effort,
                    ),
                    mcp_auth_token="sub",
                )
            ],
        )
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

    executor = _executor_for(
        svc_role,
        root_row=root_row,
        subagent_row=subagent_row,
        root_effort=OFF,
        subagent_effort=MAX,
    )
    payload = await executor._with_catalog_model_facts(
        executor._build_runtime_init_payload()
    )

    assert payload.config.reasoning_effort == MINIMAL
    assert payload.subagents[0].config.reasoning_effort == HIGH
    assert len(warning_caplog.records) == 2


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.usefixtures("catalog_lookup_session")
async def test_executor_resolves_default_medium_efforts(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    # Unset reasoning_effort defaults to medium, rounded to the nearest supported level.
    root_row = _catalog_row(
        None, ["low", "medium", "high"], model_name="gpt-5", default_level="xhigh"
    )
    subagent_row = _catalog_row(None, ["low", "high"], model_name="gpt-5.1")
    session.add_all([root_row, subagent_row])
    await session.flush()

    executor = _executor_for(svc_role, root_row=root_row, subagent_row=subagent_row)
    payload = await executor._with_catalog_model_facts(
        executor._build_runtime_init_payload()
    )

    assert payload.config.reasoning_effort == MEDIUM
    # Without medium, rounds down to nearest lower supported level (low).
    assert payload.subagents[0].config.reasoning_effort == LOW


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
    bedrock_claude = _catalog_row(
        svc_role.organization_id,
        levels,
        model_name="prod-assistant",
        model_provider="bedrock",
        extra_metadata={
            "inference_profile_id": _SYNTHETIC_PROFILE_ARN,
            "foundation_model_id": "anthropic.claude-sonnet-4-5-20250929-v1:0",
        },
    )
    vertex_gemini = _catalog_row(
        svc_role.organization_id,
        levels,
        model_name="claude-alt",
        model_provider="vertex_ai",
        extra_metadata={"vertex_model": "gemini-3-flash-preview"},
    )
    session.add_all([bedrock_claude, vertex_gemini])
    await session.flush()

    executor = _executor_for(
        svc_role,
        root_row=bedrock_claude,
        subagent_row=vertex_gemini,
        root_effort=MINIMAL,
        subagent_effort=MINIMAL,
    )
    payload = await executor._with_catalog_model_facts(
        executor._build_runtime_init_payload()
    )

    root, [subagent] = payload.config, payload.subagents
    assert root.target_model_name == "anthropic.claude-sonnet-4-5-20250929-v1:0"
    assert subagent.config.target_model_name == "gemini-3-flash-preview"
    # Claude Code cannot send minimal to Claude; Gemini takes it.
    assert root.reasoning_effort == LOW
    assert subagent.config.reasoning_effort == MINIMAL


def test_registry_reasoning_effort_matches_levels() -> None:
    assert get_args(ReasoningEffort.__value__) == tuple(
        level.value for level in ReasoningLevel
    )
