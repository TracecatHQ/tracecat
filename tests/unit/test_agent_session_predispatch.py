"""Unit tests for API pre-dispatch batching, deduplication, and Gate B3 invariants."""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest

from tracecat.agent.session.router import (
    _require_workspace_chat_entitlement_for_session_tree,
)
from tracecat.agent.session.service import (
    AgentSessionService,
    SessionAwaitingApprovalsError,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.chat.schemas import BasicChatRequest, ChatPageContext
from tracecat.db.models import AgentSession
from tracecat.exceptions import EntitlementRequired
from tracecat.tiers.enums import Entitlement


def _role(*, user_id: uuid.UUID | None = None) -> Role:
    return Role(
        type="user",
        user_id=user_id or uuid.uuid4(),
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute", "agent:read"}),
    )


def _session(
    role: Role,
    *,
    entity_type: AgentSessionEntity = AgentSessionEntity.WORKSPACE_CHAT,
    forked_from: uuid.UUID | None = None,
    backend_id: str = "oss",
) -> AgentSession:
    assert role.workspace_id is not None
    sess = AgentSession(
        workspace_id=role.workspace_id,
        title="Test",
        created_by=role.user_id,
        entity_type=entity_type.value,
        entity_id=role.workspace_id,
        backend_id=backend_id,
        harness_type="claude_code",
        forked_from_session_id=forked_from,
    )
    sess.id = uuid.uuid4()
    return sess


@pytest.mark.anyio
async def test_validate_turn_request_batches_pending_approvals_and_first_prompt() -> (
    None
):
    """validate_turn_request reads pending approvals + first-prompt in one query and
    satisfies the subsequent is_first_prompt_for_session call from request cache."""
    role = _role()
    agent_session = _session(role)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (False, True)))
    )
    service = AgentSessionService(cast(Any, db), role)
    service.get_session = AsyncMock(return_value=agent_session)  # type: ignore[method-assign]

    validated = await service.validate_turn_request(
        agent_session.id, BasicChatRequest(message="hello")
    )
    assert validated is agent_session
    assert db.execute.await_count == 1

    # Subsequent first-prompt check hits the per-request cache: 0 extra DB queries.
    assert await service.is_first_prompt_for_session(agent_session.id) is True
    assert db.execute.await_count == 1


@pytest.mark.anyio
async def test_validate_turn_request_still_refuses_pending_approvals_when_batched() -> (
    None
):
    """Gate B3: batched admission check still refuses sessions awaiting approvals."""
    role = _role()
    agent_session = _session(role)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (True, False)))
    )
    service = AgentSessionService(cast(Any, db), role)
    service.get_session = AsyncMock(return_value=agent_session)  # type: ignore[method-assign]

    with pytest.raises(SessionAwaitingApprovalsError):
        await service.validate_turn_request(
            agent_session.id, BasicChatRequest(message="hello")
        )


@pytest.mark.anyio
async def test_workspace_chat_entitlement_tree_dedupes_and_primes_builtin_skills() -> (
    None
):
    """Workspace Chat entitlement is checked once across a forked ancestry chain and
    reused by _resolve_builtin_workspace_chat_skills without another DB round trip."""
    role = _role()
    ancestor = _session(role, entity_type=AgentSessionEntity.WORKSPACE_CHAT)
    child = _session(
        role,
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
        forked_from=ancestor.id,
    )
    db = AsyncMock()
    service = AgentSessionService(db, role)
    service.get_session = AsyncMock(return_value=ancestor)  # type: ignore[method-assign]

    check = AsyncMock(return_value=None)
    skill_entitlement = AsyncMock(
        side_effect=AssertionError("must reuse verified workspace_chat entitlement")
    )
    with (
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            check,
        ),
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            skill_entitlement,
        ),
    ):
        await _require_workspace_chat_entitlement_for_session_tree(
            svc=service,
            session=db,
            role=role,
            agent_session=child,
        )
        skills = await service._resolve_builtin_workspace_chat_skills()

    # Checked once despite two WORKSPACE_CHAT sessions in the tree.
    check.assert_awaited_once()
    assert skills == list(BUILTIN_WORKSPACE_CHAT_SKILLS)


@pytest.mark.anyio
async def test_workspace_chat_entitlement_refusal_never_marks_service_entitled() -> (
    None
):
    """Gate B3: when Workspace Chat entitlement refuses, service stays unentitled."""
    role = _role()
    agent_session = _session(role, entity_type=AgentSessionEntity.WORKSPACE_CHAT)
    db = AsyncMock()
    service = AgentSessionService(db, role)

    with (
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(side_effect=EntitlementRequired("workspace_chat")),
        ),
        pytest.raises(EntitlementRequired),
    ):
        await _require_workspace_chat_entitlement_for_session_tree(
            svc=service,
            session=db,
            role=role,
            agent_session=agent_session,
        )

    assert service._workspace_chat_entitled_cache is None


@pytest.mark.anyio
async def test_forms_enabled_is_memoized_across_page_context_and_actions() -> None:
    """_forms_enabled queries Entitlement.FORMS once per AgentSessionService instance."""
    role = _role()
    agent_session = _session(role, entity_type=AgentSessionEntity.WORKSPACE_CHAT)
    service = AgentSessionService(AsyncMock(), role)
    is_entitled = AsyncMock(return_value=True)

    with patch("tracecat.agent.session.service.is_org_entitled", is_entitled):
        prompt = await service._page_context_prompt(
            agent_session, ChatPageContext(kind="form", id=uuid.uuid4())
        )
        actions = await service._resolve_workspace_chat_actions(agent_session)

    assert prompt is not None
    assert actions is not None
    is_entitled.assert_awaited_once_with(
        service.session, role.organization_id, Entitlement.FORMS
    )


@pytest.mark.anyio
async def test_prompt_origin_skips_history_query_on_first_prompt() -> None:
    """When is_first_prompt is True, _prompt_origin_run_id skips querying empty history."""
    role = _role()
    db = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=AssertionError("must not query empty agent_session_history")
        )
    )
    service = AgentSessionService(cast(Any, db), role)
    session_id, run_id = uuid.uuid4(), uuid.uuid4()
    message_id = str(uuid.uuid4())

    with patch(
        "tracecat.agent.session.service.resolve_prompt_origin",
        AsyncMock(return_value=None),
    ) as resolve:
        origin = await service._prompt_origin_run_id(
            session_id, message_id, run_id, is_first_prompt=True
        )

    assert origin is None
    resolve.assert_awaited_once_with(session_id, message_id, run_id, row_run_id=None)


@pytest.mark.anyio
async def test_build_agent_config_passes_load_credentials_false() -> None:
    """_build_agent_config never asks AgentManagementService to fetch/decrypt secrets."""
    role = _role()
    agent_session = _session(role, entity_type=AgentSessionEntity.WORKSPACE_CHAT)
    service = AgentSessionService(AsyncMock(), role)
    service.mark_workspace_chat_entitled()
    service._forms_enabled_cache = False

    seen_model_kwargs: list[dict[str, Any]] = []

    @contextlib.asynccontextmanager
    async def fake_with_model_config(**kwargs: Any):
        seen_model_kwargs.append(kwargs)
        yield SimpleNamespace(
            name="claude-sonnet-4",
            provider="anthropic",
            catalog_id=uuid.uuid4(),
        )

    with patch(
        "tracecat.agent.session.service.AgentManagementService",
        return_value=SimpleNamespace(
            with_model_config=fake_with_model_config,
            presets=None,
        ),
    ):
        async with service._build_agent_config(agent_session) as cfg:
            assert isinstance(cfg, AgentConfig)
            assert cfg.model_name == "claude-sonnet-4"

    assert seen_model_kwargs == [{"load_credentials": False}]

    # Preset branch also passes load_credentials=False.
    preset_session = _session(role, entity_type=AgentSessionEntity.AGENT_PRESET)
    preset_session.agent_preset_id = uuid.uuid4()
    seen_preset_kwargs: list[dict[str, Any]] = []

    @contextlib.asynccontextmanager
    async def fake_with_preset_config(**kwargs: Any):
        seen_preset_kwargs.append(kwargs)
        yield AgentConfig(
            model_name="claude-sonnet-4",
            model_provider="anthropic",
            instructions="hi",
        )

    with patch(
        "tracecat.agent.session.service.AgentManagementService",
        return_value=SimpleNamespace(
            with_preset_config=fake_with_preset_config,
            presets=Mock(),
        ),
    ):
        async with service._build_agent_config(preset_session) as cfg:
            assert cfg.instructions == "hi"

    assert len(seen_preset_kwargs) == 1
    assert seen_preset_kwargs[0]["load_credentials"] is False
