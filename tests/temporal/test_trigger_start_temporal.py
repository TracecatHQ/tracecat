"""Object storage dispatch through the shared start step, against real Temporal.

The dispatcher tests replace Temporal with mocks. This one keeps the real
start call and a real Temporal server (no worker, so runs stay open) and
checks what the fixed run IDs promise: an event starts one run per binding,
with the trigger linked, and the same event delivered again starts nothing
new.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import uuid
from collections.abc import AsyncGenerator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment

from tracecat.db.models import (
    EventOutbox,
    EventSource,
    ObjectStorageTrigger,
    Trigger,
    TriggerBinding,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.common import DSLInput
from tracecat.triggers import dispatch
from tracecat.triggers.dispatch import TriggerOutboxDispatcher
from tracecat.triggers.start import trigger_exec_id
from tracecat.triggers.types import build_occurrence_key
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
    """Route the dispatcher's sessions to the test and its starts to ``env``."""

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
        patch.object(
            dispatch, "get_async_session_bypass_rls_context_manager", _session
        ),
        patch.object(dispatch, "is_org_entitled", AsyncMock(return_value=True)),
    ):
        yield env.client


def _definition() -> dict[str, Any]:
    dsl = DSLInput.model_validate(
        {
            "title": "On upload",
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


async def _trigger_with_workflows(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[EventSource, Trigger, list[TriggerBinding]]:
    """An object storage trigger bound to two published workflows."""
    source = EventSource(
        workspace_id=workspace_id,
        kind="aws_sns",
        name="bucket",
        config={"topic_arn": f"arn:aws:sns:us-east-1:123456789012:{uuid.uuid4().hex}"},
        status="online",
        endpoint_token=secrets.token_hex(16),
    )
    trigger = Trigger(
        workspace_id=workspace_id,
        kind="object_storage",
        name="Uploads",
        status="online",
    )
    workflows = [
        Workflow(
            workspace_id=workspace_id, title=f"On upload {i}", description="", version=1
        )
        for i in range(2)
    ]
    session.add_all([source, trigger, *workflows])
    await session.flush()
    session.add(
        ObjectStorageTrigger(
            trigger_id=trigger.id,
            workspace_id=workspace_id,
            source_id=source.id,
            key_prefix="",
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
    await session.flush()
    return source, trigger, bindings


async def _enqueue(
    session: AsyncSession, source: EventSource, sequencer: str
) -> EventOutbox:
    event = {
        "provider": "aws",
        "bucket": "uploads",
        "key": "in/a.csv",
        "version": None,
        "sequencer": sequencer,
    }
    row = EventOutbox(
        workspace_id=source.workspace_id,
        kind="object_storage",
        source_id=source.id,
        occurrence_key=build_occurrence_key(
            bucket="uploads", key="in/a.csv", version_id=None, sequencer=sequencer
        ),
        payload=event,
    )
    session.add(row)
    await session.commit()
    return row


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
async def test_an_event_starts_one_linked_run_per_binding_and_a_redelivery_none(
    outbox: AsyncSession, svc_workspace: Workspace, wired: Client
) -> None:
    source, trigger, bindings = await _trigger_with_workflows(outbox, svc_workspace.id)
    sequencer = secrets.token_hex(8)
    row = await _enqueue(outbox, source, sequencer)
    exec_ids: list[str] = []
    for binding in bindings:
        assert binding.workflow_id is not None
        exec_ids.append(
            trigger_exec_id(binding.id, row.occurrence_key, binding.workflow_id)
        )
    assert len(set(exec_ids)) == 2

    first = await TriggerOutboxDispatcher().dispatch_batch()

    assert (first.claimed, first.delivered) == (1, 1)
    run_ids: dict[str, str] = {}
    for wf_exec_id in exec_ids:
        description = await wired.get_workflow_handle(wf_exec_id).describe()
        attributes = {
            pair.key.name: pair.value
            for pair in description.typed_search_attributes.search_attributes
        }
        assert attributes[TemporalSearchAttr.TRIGGER_ID.value] == str(trigger.id)
        assert attributes[TemporalSearchAttr.TRIGGER_TYPE.value] == "object_storage"
        run_ids[wf_exec_id] = description.run_id
    assert (
        await outbox.scalar(select(EventOutbox.id).where(EventOutbox.id == row.id))
        is None
    )

    # The same object event again, after the first row was delivered: the
    # fixed IDs make Temporal reject both starts, and the row still finishes.
    again = await _enqueue(outbox, source, sequencer)
    assert again.occurrence_key == row.occurrence_key

    second = await TriggerOutboxDispatcher().dispatch_batch()

    assert (second.claimed, second.delivered, second.retrying) == (1, 1, 0)
    for wf_exec_id, run_id in run_ids.items():
        assert await _run_ids(wired, wf_exec_id) == [run_id]
