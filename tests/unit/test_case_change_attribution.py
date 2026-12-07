"""End to end: every case change records who made it.

Drives the real Action Gateway app with signed executor tokens, the way
workflow actions and agent tool calls reach it, then a person's and an MCP
client's edits through the cases service, and reads the case's events back
through the gateway. Every change's actor is a user, an agent, a service
account or Tracecat; workflows and MCP clients are how it acted.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from tracecat import config
from tracecat.auth.executor_tokens import mint_executor_token
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import CasePriority, CaseSeverity
from tracecat.cases.schemas import CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    CaseEvent,
    ChangeSet,
    User,
    Workspace,
)
from tracecat.executor.action_gateway.app import create_app
from tracecat.identifiers.workflow import WorkflowUUID

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture
async def alice() -> AsyncIterator[User]:
    user = User(
        id=uuid.uuid4(),
        email=f"alice-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    async with get_async_session_context_manager() as session:
        session.add(user)
        await session.commit()
    yield user
    async with get_async_session_context_manager() as session:
        await session.execute(sa.delete(User).where(User.__table__.c.id == user.id))
        await session.commit()


async def test_case_changes_record_their_actor(
    monkeypatch: pytest.MonkeyPatch, svc_workspace: Workspace, alice: User
) -> None:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    workspace_id = svc_workspace.id
    params = {"workspace_id": str(workspace_id)}

    # An agent session started by a workflow run, using a preset.
    workflow = WorkflowUUID.new(uuid.uuid4())
    source_wf_exec_id = f"{workflow.short()}/exec_{'s' * 22}"
    async with get_async_session_context_manager() as session:
        preset = AgentPreset(
            workspace_id=workspace_id,
            name="Triage",
            slug=f"triage-{uuid.uuid4().hex[:8]}",
            instructions="Triage cases.",
            model_name="claude-sonnet-4-5",
            model_provider="anthropic",
        )
        session.add(preset)
        await session.flush()
        agent_session = AgentSession(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            title="Triage session",
            entity_type="workflow",
            entity_id=uuid.uuid4(),
            agent_preset_id=preset.id,
            source_wf_exec_id=source_wf_exec_id,
        )
        session.add(agent_session)
        await session.commit()

    # A workflow a service account's API key started.
    service_account_id = uuid.uuid4()
    api_key_run_headers = {
        "Authorization": "Bearer "
        + mint_executor_token(
            workspace_id=workspace_id,
            user_id=None,
            service_account_id=service_account_id,
            execution_origin="workflow",
            wf_id=str(workflow),
            wf_exec_id=f"{workflow.short()}/exec_{'k' * 22}",
        )
    }
    # A scheduled workflow: a trigger started it, and it runs as Alice.
    wf_exec_id = f"{workflow.short()}/exec_{'w' * 22}"
    workflow_headers = {
        "Authorization": "Bearer "
        + mint_executor_token(
            workspace_id=workspace_id,
            user_id=alice.id,
            execution_origin="workflow",
            wf_id=str(workflow),
            wf_exec_id=wf_exec_id,
            trigger_chain=[uuid.uuid4()],
        )
    }
    # Alice's agent, calling a tool.
    agent_headers = {
        "Authorization": "Bearer "
        + mint_executor_token(
            workspace_id=workspace_id,
            user_id=alice.id,
            service_id="tracecat-mcp",
            execution_origin="agent",
            agent_session_id=agent_session.id,
            tool_call_id="toolu_1",
            wf_id=str(uuid.uuid4()),
            wf_exec_id="wf_tool_call/exec_tool_call",
        )
    }

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as gw:
        created = await gw.post(
            "/internal/cases",
            params=params,
            headers=api_key_run_headers,
            json={
                "summary": "Suspicious login",
                "description": "Impossible travel",
                "status": "new",
                "priority": "low",
                "severity": "low",
            },
        )
        assert created.status_code == 201, created.text
        case_id = created.json()["id"]

        # One request changing two fields shares one change set.
        response = await gw.patch(
            f"/internal/cases/{case_id}",
            params=params,
            headers=workflow_headers,
            json={"priority": "high", "severity": "high"},
        )
        assert response.status_code == 200, response.text

        response = await gw.patch(
            f"/internal/cases/{case_id}",
            params=params,
            headers=agent_headers,
            json={"status": "in_progress"},
        )
        assert response.status_code == 200, response.text

        # Alice overrides the workflow's priority herself, then an MCP client
        # signed in as her changes the severity.
        alice_role = Role(
            type="user",
            user_id=alice.id,
            workspace_id=workspace_id,
            organization_id=svc_workspace.organization_id,
            service_id="tracecat-api",
            scopes=ADMIN_SCOPES,
        )
        async with CasesService.with_session(role=alice_role) as cases:
            case = await cases.get_case(uuid.UUID(case_id))
            assert case is not None
            await cases.update_case(case, CaseUpdate(priority=CasePriority.MEDIUM))
        mcp_role = alice_role.model_copy(update={"service_id": "tracecat-mcp"})
        async with CasesService.with_session(role=mcp_role) as cases:
            case = await cases.get_case(uuid.UUID(case_id))
            assert case is not None
            await cases.update_case(case, CaseUpdate(severity=CaseSeverity.LOW))

        response = await gw.get(
            f"/internal/cases/{case_id}/events",
            params=params,
            headers=workflow_headers,
        )
        assert response.status_code == 200, response.text
        body = response.json()

    actors: list[tuple[str, dict[str, Any]]] = [
        (event["type"], event["actor"]) for event in reversed(body["events"])
    ]
    by_type = [
        (event_type, actor["actor_type"], actor.get("via"))
        for event_type, actor in actors
    ]
    assert by_type == [
        ("case_created", "service_account", "workflow"),
        ("priority_changed", "user", "workflow"),
        ("severity_changed", "user", "workflow"),
        ("status_changed", "agent", None),
        ("priority_changed", "user", None),
        ("severity_changed", "agent", "mcp"),
    ]

    api_key_actor = actors[0][1]
    assert api_key_actor["actor_id"] == str(service_account_id)
    assert api_key_actor["wf_id"] == str(workflow)

    # Trigger-started, but the run acts as Alice, so Alice made the change.
    workflow_actor = actors[1][1]
    assert workflow_actor["actor_id"] == str(alice.id)
    assert workflow_actor["wf_id"] == str(workflow)
    assert workflow_actor["wf_exec_id"] == wf_exec_id
    # No workflow row exists for this made-up run, so there is no title.
    assert "wf_title" not in workflow_actor

    agent_actor = actors[3][1]
    assert agent_actor["actor_id"] == str(agent_session.id)
    # Looked up when read: the agent's preset name.
    assert agent_actor["actor_name"] == "Triage"
    assert agent_actor["on_behalf_of_user_id"] == str(alice.id)
    assert agent_actor["agent_preset_id"] == str(preset.id)
    assert agent_actor["tool_call_id"] == "toolu_1"
    # The run that started the session, not the tool call's made-up run.
    assert agent_actor["wf_exec_id"] == source_wf_exec_id

    user_actor = actors[4][1]
    assert user_actor["actor_id"] == str(alice.id)
    assert "on_behalf_of_user_id" not in user_actor

    # An MCP client is an agent with no Tracecat session, acting for Alice.
    mcp_actor = actors[5][1]
    assert "actor_id" not in mcp_actor
    assert mcp_actor["on_behalf_of_user_id"] == str(alice.id)
    assert [user["id"] for user in body["users"]] == [str(alice.id)]

    async with get_async_session_context_manager() as session:
        change_set_ids = (
            await session.scalars(
                sa.select(CaseEvent.change_set_id)
                .where(CaseEvent.case_id == uuid.UUID(case_id))
                .order_by(CaseEvent.surrogate_id)
            )
        ).all()
        change_sets = await session.scalar(
            sa.select(sa.func.count())
            .select_from(ChangeSet)
            .where(ChangeSet.workspace_id == workspace_id)
        )
    created_cs, priority_cs, severity_cs, agent_cs, user_cs, mcp_cs = change_set_ids
    assert priority_cs == severity_cs
    assert len({created_cs, priority_cs, agent_cs, user_cs, mcp_cs}) == 5
    assert change_sets == 5
