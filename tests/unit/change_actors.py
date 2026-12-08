"""Shared setup for change history tests: a person, an agent and a workflow as actors.

Plain helpers, not fixtures, so each test module declares the fixtures it
needs with these bodies.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
)
from tracecat.db.models import (
    AgentPreset,
    AgentPresetVersion,
    AgentSession,
    User,
    Workspace,
)
from tracecat.identifiers.workflow import WorkflowUUID


async def create_user(session: AsyncSession, name: str) -> User:
    """A committed basic user with a unique email."""
    user = User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


def user_role(workspace: Workspace, user: User) -> Role:
    """The user's API role in the workspace, with every scope."""
    return Role(
        type="user",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        user_id=user.id,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


async def create_agent_session(
    session: AsyncSession, workspace: Workspace, source_wf_exec_id: str | None = None
) -> AgentSession:
    """A committed agent session on version 1 of a "Triage" preset.

    Args:
        session: The test's session.
        workspace: The workspace.
        source_wf_exec_id: The run that started the session, if any.
    """
    preset = AgentPreset(
        workspace_id=workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="claude-sonnet-4-5",
        model_provider="anthropic",
    )
    session.add(preset)
    await session.flush()
    version = AgentPresetVersion(
        workspace_id=workspace.id,
        preset_id=preset.id,
        version=1,
        model_name="claude-sonnet-4-5",
        model_provider="anthropic",
    )
    session.add(version)
    await session.flush()
    agent = AgentSession(
        id=uuid.uuid4(),
        workspace_id=workspace.id,
        title="Triage session",
        entity_type="workflow",
        entity_id=uuid.uuid4(),
        agent_preset_id=preset.id,
        agent_preset_version_id=version.id,
        source_wf_exec_id=source_wf_exec_id,
    )
    session.add(agent)
    await session.commit()
    return agent


@contextmanager
def as_agent(agent: AgentSession, tool_call_id: str | None = None) -> Iterator[None]:
    """Run as the agent's tool call, with that tool call's ID if given."""
    session_token = ctx_agent_session_id.set(agent.id)
    provenance_token = (
        ctx_executor_provenance.set(_provenance("t", tool_call_id))
        if tool_call_id is not None
        else None
    )
    try:
        yield
    finally:
        if provenance_token is not None:
            ctx_executor_provenance.reset(provenance_token)
        ctx_agent_session_id.reset(session_token)


@contextmanager
def via_workflow() -> Iterator[None]:
    """Run as a workflow action (acting as the role's user)."""
    token = ctx_executor_provenance.set(_provenance("w", None))
    try:
        yield
    finally:
        ctx_executor_provenance.reset(token)


def _provenance(exec_char: str, tool_call_id: str | None) -> ExecutorProvenance:
    """A new workflow run's provenance; the execution ID repeats ``exec_char``."""
    workflow = WorkflowUUID.new(uuid.uuid4())
    return ExecutorProvenance(
        wf_id=str(workflow),
        wf_exec_id=f"{workflow.short()}/exec_{exec_char * 22}",
        service_account_id=None,
        tool_call_id=tool_call_id,
    )
