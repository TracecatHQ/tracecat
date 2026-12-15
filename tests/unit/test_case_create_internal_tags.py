"""The registry SDK's ``create_case`` endpoint keeps the tags it is sent."""

from __future__ import annotations

import uuid

import httpx
import pytest

from tracecat import config
from tracecat.auth.executor_tokens import mint_executor_token
from tracecat.db.models import Workspace
from tracecat.executor.action_gateway.app import create_app
from tracecat.identifiers.workflow import WorkflowUUID

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]

CASE = {
    "summary": "Suspicious login",
    "description": "Impossible travel",
    "status": "new",
    "priority": "low",
    "severity": "low",
}


@pytest.fixture
def gateway_headers(
    monkeypatch: pytest.MonkeyPatch, svc_workspace: Workspace
) -> dict[str, str]:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    workflow = WorkflowUUID.new(uuid.uuid4())
    token = mint_executor_token(
        workspace_id=svc_workspace.id,
        user_id=None,
        service_account_id=uuid.uuid4(),
        execution_origin="workflow",
        wf_id=str(workflow),
        wf_exec_id=f"{workflow.short()}/exec_{'t' * 22}",
    )
    return {"Authorization": f"Bearer {token}"}


async def test_create_case_adds_tags(
    svc_workspace: Workspace, gateway_headers: dict[str, str]
) -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as gw:
        response = await gw.post(
            "/internal/cases",
            params={"workspace_id": str(svc_workspace.id)},
            headers=gateway_headers,
            json={**CASE, "tags": ["phishing"], "create_missing_tags": True},
        )

    assert response.status_code == 201, response.text
    assert [tag["name"] for tag in response.json()["tags"]] == ["phishing"]


async def test_create_case_rejects_unknown_tags(
    svc_workspace: Workspace, gateway_headers: dict[str, str]
) -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as gw:
        response = await gw.post(
            "/internal/cases",
            params={"workspace_id": str(svc_workspace.id)},
            headers=gateway_headers,
            json={**CASE, "tags": ["does-not-exist"]},
        )

    assert response.status_code == 400, response.text
