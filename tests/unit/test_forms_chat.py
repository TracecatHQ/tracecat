"""Workspace chat and forms: gated authoring tools and the page context line."""

import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.chat.schemas import VercelChatRequest
from tracecat.db.models import AgentSession
from tracecat.workspaces.prompts import form_page_context

pytestmark = pytest.mark.anyio

FORM_ID = uuid.uuid4()
FORM_PAGE = {"kind": "form", "id": str(FORM_ID)}
WORKSPACE_CHAT = AgentSessionEntity.WORKSPACE_CHAT


def _role(scopes: frozenset[str] = frozenset({"action:*:execute"})) -> Role:
    return Role(
        type="user",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=scopes,
    )


def _chat_session(role: Role, entity_type: AgentSessionEntity) -> AgentSession:
    return AgentSession(
        id=uuid.uuid4(),
        workspace_id=role.workspace_id,
        title="Chat 1",
        entity_type=entity_type.value,
        entity_id=role.workspace_id,
        backend_id="external",
        harness_type="claude_code",
    )


def _gate(monkeypatch: pytest.MonkeyPatch, *, entitled: bool = True) -> AsyncMock:
    is_org_entitled = AsyncMock(return_value=entitled)
    monkeypatch.setattr(
        "tracecat.agent.session.service.is_org_entitled", is_org_entitled
    )
    return is_org_entitled


async def _tools(role: Role, extras: list[str] | None = None) -> list[str]:
    service = AgentSessionService(AsyncMock(), role)
    chat = _chat_session(role, WORKSPACE_CHAT)
    chat.tools = extras
    tools = await service._resolve_workspace_chat_actions(chat)
    assert tools is not None
    return tools


async def test_forms_tools_pass_the_callers_action_scopes_like_any_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate(monkeypatch)
    role = _role(
        frozenset({"action:core.forms.get_form:execute", "action:core.table.*:execute"})
    )

    tools = await _tools(role)

    assert "core.forms.get_form" in tools
    assert "core.forms.update_form" not in tools


async def _turn_instructions(
    role: Role, entity_type: AgentSessionEntity, page_context: dict[str, Any] | None
) -> str:
    """Run one turn with a stub backend and return the instructions it got."""
    request = VercelChatRequest.model_validate(
        {
            "message": {
                "id": "msg-1",
                "role": "user",
                "parts": [{"type": "text", "text": "Add a notice"}],
            },
            "page_context": page_context,
        }
    )
    agent_session = _chat_session(role, entity_type)
    service = AgentSessionService(AsyncMock(add=Mock()), role)
    backend = Mock(spec=DefaultBackend)
    backend.start_turn = AsyncMock()
    base = AgentConfig(
        model_name="test", model_provider="anthropic", instructions="Base prompt."
    )

    @contextlib.asynccontextmanager
    async def configuration(_: AgentSession) -> AsyncIterator[AgentConfig]:
        yield base

    with (
        patch.object(service, "validate_turn_request", return_value=agent_session),
        patch.object(service, "_build_agent_config", configuration),
        patch("tracecat.agent.session.service.get_agent_backend", return_value=backend),
        # Only the page context is under test here.
        patch(
            "tracecat.agent.session.service.artifact_mention_prompt",
            AsyncMock(return_value=None),
        ),
    ):
        await service.run_turn(agent_session.id, request, is_first_prompt=False)
    return backend.start_turn.await_args.args[0].config.instructions  # ty: ignore[missing-union-attribute]


@pytest.mark.parametrize(
    ("entitled", "entity_type", "page_context", "named"),
    [
        (True, WORKSPACE_CHAT, FORM_PAGE, True),
        (False, WORKSPACE_CHAT, FORM_PAGE, False),
        (True, AgentSessionEntity.CASE, FORM_PAGE, False),
        (True, WORKSPACE_CHAT, None, False),
    ],
    ids=["enabled", "no-entitlement", "case-chat", "no-page-context"],
)
async def test_turn_names_the_open_form_only_in_an_enabled_workspace_chat(
    monkeypatch: pytest.MonkeyPatch,
    entitled: bool,
    entity_type: AgentSessionEntity,
    page_context: dict[str, Any] | None,
    named: bool,
) -> None:
    _gate(monkeypatch, entitled=entitled)

    instructions = await _turn_instructions(_role(), entity_type, page_context)

    if named:
        # The line carries the ID the caller sent and nothing else.
        assert instructions == f"Base prompt.\n\n{form_page_context(FORM_ID)}"
        assert f"`{FORM_ID}`" in instructions
    else:
        assert instructions == "Base prompt."
