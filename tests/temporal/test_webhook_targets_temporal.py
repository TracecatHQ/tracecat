"""A webhook with wait mode off, against real Temporal (no worker, runs stay open).

The unit tests replace Temporal with mocks. This one keeps the real start
calls and checks what the fixed run IDs promise on the off path: a request
starts one linked run per workflow target, and a retry of the same event by
the dispatcher (after a crash or a failed start) starts nothing new.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment

from tracecat.db.models import (
    EventOutbox,
    Trigger,
    TriggerBinding,
    Webhook,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.common import DSLInput
from tracecat.triggers import dispatch
from tracecat.triggers.dispatch import TriggerOutboxDispatcher
from tracecat.triggers.handlers import webhook as webhook_handler
from tracecat.triggers.handlers.webhook import WebhookEvent
from tracecat.triggers.start import trigger_exec_id
from tracecat.webhooks import targets
from tracecat.webhooks.targets import start_webhook_targets
from tracecat.workflow.executions import service as executions_service
from tracecat.workflow.executions.enums import TemporalSearchAttr

pytestmark = [pytest.mark.temporal, pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[a.key for a in TemporalSearchAttr],
        dev_server_log_level="error",
    ) as environment:
        yield environment


@pytest.fixture
async def outbox(session: AsyncSession) -> AsyncSession:
    """The test's session with the outbox emptied inside its transaction."""
    await session.execute(delete(EventOutbox))
    await session.flush()
    return session


@pytest.fixture
def wired(
    env: WorkflowEnvironment, outbox: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Client]:
    """Route the request's and dispatcher's sessions to the test, starts to ``env``."""

    @contextlib.asynccontextmanager
    async def _session() -> AsyncGenerator[AsyncSession]:
        try:
            yield outbox
        except Exception:
            await outbox.rollback()
            raise

    monkeypatch.setattr(
        executions_service,
        "get_temporal_client",
        AsyncMock(return_value=env.client),
    )
    with (
        patch.object(targets, "get_async_session_bypass_rls_context_manager", _session),
        patch.object(
            dispatch, "get_async_session_bypass_rls_context_manager", _session
        ),
        patch.object(webhook_handler, "is_org_entitled", AsyncMock(return_value=True)),
    ):
        yield env.client


def _definition() -> dict[str, Any]:
    dsl = DSLInput.model_validate(
        {
            "title": "Intake",
            "description": "",
            "entrypoint": {"ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )
    return dsl.model_dump(exclude_unset=True)


async def _webhook_with_two_workflows(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[Trigger, list[TriggerBinding]]:
    """An online webhook with wait mode off, bound to its own and one other workflow."""
    workflows = [
        Workflow(
            workspace_id=workspace_id, title=f"Intake {i}", description="", version=1
        )
        for i in range(2)
    ]
    trigger = Trigger(
        workspace_id=workspace_id, kind="webhook", name="Alerts", status="online"
    )
    session.add_all([trigger, *workflows])
    await session.flush()
    session.add(
        Webhook(
            workspace_id=workspace_id,
            workflow_id=workflows[0].id,
            status="online",
            awaitable=False,
            trigger_id=trigger.id,
        )
    )
    bindings: list[TriggerBinding] = []
    for workflow in workflows:
        session.add(
            WorkflowDefinition(
                workspace_id=workspace_id,
                workflow_id=workflow.id,
                version=1,
                content=_definition(),
            )
        )
        bindings.append(
            TriggerBinding(
                workspace_id=workspace_id,
                trigger_id=trigger.id,
                target_type="workflow",
                workflow_id=workflow.id,
            )
        )
    session.add_all(bindings)
    await session.commit()
    return trigger, bindings


async def _run_ids(client: Client, wf_exec_id: str) -> list[str]:
    """The run IDs Temporal holds under a workflow ID, waiting out visibility lag."""
    runs: list[str] = []
    for _ in range(50):
        runs = [
            e.run_id
            async for e in client.list_workflows(f"WorkflowId = '{wf_exec_id}'")
        ]
        if runs:
            break
        await asyncio.sleep(0.2)
    return runs


@pytest.mark.usefixtures("db")
async def test_a_request_starts_one_linked_run_per_target_and_a_retry_none(
    outbox: AsyncSession, svc_workspace: Workspace, wired: Client
) -> None:
    trigger, bindings = await _webhook_with_two_workflows(outbox, svc_workspace.id)

    response = await start_webhook_targets(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        trigger_id=trigger.id,
        events=[WebhookEvent(body={"alert": "x"})],
    )

    assert {run["status"] for run in response["runs"]} == {"started"}
    run_ids: dict[str, str] = {}
    for run in response["runs"]:
        wf_exec_id = run.get("wf_exec_id")
        assert wf_exec_id is not None
        description = await wired.get_workflow_handle(wf_exec_id).describe()
        attributes = {
            pair.key.name: pair.value
            for pair in description.typed_search_attributes.search_attributes
        }
        assert attributes[TemporalSearchAttr.TRIGGER_ID.value] == str(trigger.id)
        assert attributes[TemporalSearchAttr.TRIGGER_TYPE.value] == "webhook"
        run_ids[wf_exec_id] = description.run_id
    assert len(run_ids) == 2
    assert await outbox.scalar(select(func.count()).select_from(EventOutbox)) == 0

    # The request died after its row was written (simulated: record only,
    # then let the lease run out). The dispatcher starts both targets.
    [recorded] = await targets._record(
        outbox, svc_workspace.id, trigger.id, [[WebhookEvent(body={"alert": "y"})]]
    )
    await outbox.execute(
        update(EventOutbox)
        .where(EventOutbox.id == recorded.id)
        .values(next_attempt_at=func.now() - timedelta(seconds=1))
    )
    await outbox.commit()

    first = await TriggerOutboxDispatcher().dispatch_batch()

    assert (first.claimed, first.delivered) == (1, 1)
    retried: dict[str, str] = {}
    for binding in bindings:
        assert binding.workflow_id is not None
        wf_exec_id = trigger_exec_id(
            binding.id, recorded.occurrence_key, binding.workflow_id
        )
        retried[wf_exec_id] = (
            await wired.get_workflow_handle(wf_exec_id).describe()
        ).run_id

    # The same event delivered again (a lease that ran out after the starts
    # landed): Temporal rejects both starts and the row still finishes.
    outbox.add(
        EventOutbox(
            workspace_id=svc_workspace.id,
            kind="webhook",
            trigger_id=trigger.id,
            occurrence_key=recorded.occurrence_key,
            payload=recorded.payload,
        )
    )
    await outbox.commit()

    second = await TriggerOutboxDispatcher().dispatch_batch()

    assert (second.claimed, second.delivered, second.retrying) == (1, 1, 0)
    for wf_exec_id, run_id in retried.items():
        assert await _run_ids(wired, wf_exec_id) == [run_id]
