"""A requested reasoning effort resolves to a level the model accepts."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import get_args
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry.sdk.agents import ReasoningEffort

from tracecat.agent.catalog import model_lookup, reasoning
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    read_reasoning_levels,
    resolve_reasoning_effort,
)
from tracecat.agent.catalog.schemas import AgentCatalogRead
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import AgentExecutorInput, SandboxedAgentExecutor
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.db.models import AgentCatalog, Organization

OFF, MINIMAL, LOW, MEDIUM, HIGH, XHIGH, MAX = ReasoningLevel
CLAUDE_CODE_LEVELS = frozenset(ReasoningLevel) - {MINIMAL}


@pytest.fixture
def warning(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr(reasoning.logger, "warning", mock)
    return mock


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
    warning: MagicMock,
) -> None:
    resolved = resolve_reasoning_effort(requested, supported, model_name="model-x")

    assert resolved == expected
    if requested == expected:
        warning.assert_not_called()
    else:
        warning.assert_called_once()
        assert warning.call_args.kwargs == {
            "model_name": "model-x",
            "requested_reasoning_effort": requested.value,
            "reasoning_effort": expected.value,
        }


@pytest.mark.parametrize("requested", list(ReasoningLevel))
def test_non_reasoning_model_runs_off_silently(
    requested: ReasoningLevel, warning: MagicMock
) -> None:
    assert resolve_reasoning_effort(requested, (OFF,), model_name="m") == OFF
    warning.assert_not_called()


@pytest.mark.parametrize("requested", list(ReasoningLevel))
def test_unknown_model_levels_pass_through(
    requested: ReasoningLevel, warning: MagicMock
) -> None:
    assert resolve_reasoning_effort(requested, None, model_name="m") == requested
    warning.assert_not_called()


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
    warning: MagicMock,
) -> None:
    resolved = resolve_reasoning_effort(
        MINIMAL,
        supported,
        model_name="m",
        runtime_supported=CLAUDE_CODE_LEVELS,
    )

    assert resolved == LOW
    warning.assert_called_once()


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
    organization_id: uuid.UUID | None, levels: list[str], *, model_name: str
) -> AgentCatalog:
    return AgentCatalog(
        organization_id=organization_id,
        model_provider="openai",
        model_name=f"{model_name}-{uuid.uuid4().hex[:6]}",
        model_metadata={"reasoning_levels": levels},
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
    warning: MagicMock,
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
    assert warning.call_count == 2


def test_registry_reasoning_effort_matches_levels() -> None:
    assert get_args(ReasoningEffort.__value__) == tuple(
        level.value for level in ReasoningLevel
    )
