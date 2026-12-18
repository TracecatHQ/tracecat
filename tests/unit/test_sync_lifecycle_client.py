"""The API sends native commands without writing lifecycle status to SQL."""

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select
from temporalio.common import Priority, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from tests.unit.test_durable_workspace_sync import push_inputs
from tracecat.db.models import WorkspaceSyncOperation
from tracecat.exceptions import ScopeDeniedError, TracecatNotFoundError
from tracecat.workspace_sync.operations.domain import fingerprint
from tracecat.workspace_sync.operations.lifecycle_client import SyncLifecycleService
from tracecat.workspace_sync.operations.lifecycle_types import (
    SyncLifecycleInput,
    SyncLifecycleSnapshot,
    SyncLifecycleState,
    SyncPreparedRef,
)
from tracecat.workspace_sync.operations.schemas import (
    SyncOperationCommand,
    SyncOperationCreate,
    SyncPushApplyOverrides,
)
from tracecat.workspace_sync.operations.service import SyncOperationService
from tracecat.workspace_sync.operations.types import (
    SyncOperationConflictError,
    SyncOperationStartError,
    SyncStatus,
)


@pytest.fixture(autouse=True)
def history_session(session, monkeypatch):
    # Unit rows live in the fixture's rollback-only transaction. Only redirect
    # this database boundary; integration tests exercise real service sessions.
    @asynccontextmanager
    async def with_session(role):
        yield SyncOperationService(session, role)

    monkeypatch.setattr(SyncOperationService, "with_session", with_session)


def snapshot(inputs, role, *, status: SyncStatus = "queued", revision=0):
    now = datetime.now(UTC)
    state = SyncLifecycleState(
        status, "fetching", revision, now, now + timedelta(hours=24)
    )
    return SyncLifecycleSnapshot(
        SyncLifecycleInput(inputs, role, fingerprint(inputs.model_dump(mode="json"))),
        state,
    )


def temporal_client(monkeypatch, current):
    handle = Mock(
        query=AsyncMock(side_effect=lambda *a, **kw: current[0]),
        execute_update=AsyncMock(),
    )
    client = Mock(
        start_workflow=AsyncMock(), get_workflow_handle_for=Mock(return_value=handle)
    )
    monkeypatch.setattr(
        "tracecat.workspace_sync.operations.lifecycle_client.get_temporal_client",
        AsyncMock(return_value=client),
    )
    return client, handle


@pytest.mark.anyio
async def test_lost_start_response_has_no_saved_request_and_reuses_identity(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    service = SyncLifecycleService(session, svc_role)
    client, _ = temporal_client(monkeypatch, [snapshot(inputs, svc_role)])
    client.start_workflow.side_effect = [
        TimeoutError("Synthetic unsafe provider detail"),
        WorkflowAlreadyStartedError(
            service.workflow_id(inputs.id), "WorkspaceSyncLifecycleWorkflow"
        ),
    ]
    log = Mock()
    monkeypatch.setattr(service, "_log_failure", log)
    with pytest.raises(SyncOperationStartError) as error:
        await service.create(inputs)
    assert error.value.__context__ is None
    assert "unsafe provider" not in str(error.value)
    log.assert_called_once()
    assert (
        await session.scalar(select(func.count()).select_from(WorkspaceSyncOperation))
        == 0
    )
    accepted = await service.create(inputs)
    assert accepted.id == inputs.id and accepted.status == "queued"
    calls = client.start_workflow.await_args_list
    assert [c.kwargs["id"] for c in calls] == [service.workflow_id(inputs.id)] * 2
    org_key = Priority(fairness_key=str(svc_role.organization_id))
    assert all(c.kwargs["priority"] == org_key for c in calls)
    assert all(
        c.kwargs["id_reuse_policy"] == WorkflowIDReusePolicy.REJECT_DUPLICATE
        for c in calls
    )
    assert (
        await session.scalar(select(func.count()).select_from(WorkspaceSyncOperation))
        == 0
    )


@pytest.mark.anyio
async def test_reused_operation_id_requires_identical_inputs(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    service = SyncLifecycleService(session, svc_role)
    client, _ = temporal_client(monkeypatch, [snapshot(inputs, svc_role)])
    client.start_workflow.side_effect = WorkflowAlreadyStartedError(
        service.workflow_id(inputs.id), "WorkspaceSyncLifecycleWorkflow"
    )
    assert inputs.push is not None
    changed = inputs.model_copy(
        update={"push": inputs.push.model_copy(update={"branch": "sync/changed"})}
    )
    with pytest.raises(SyncOperationConflictError):
        await service.create(changed)


@pytest.mark.anyio
async def test_workflow_query_cannot_expose_another_actor(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    owner = svc_role.model_copy(update={"user_id": uuid.uuid4()})
    temporal_client(monkeypatch, [snapshot(inputs, owner)])
    with pytest.raises(TracecatNotFoundError):
        await SyncLifecycleService(session, svc_role).get(inputs.id)


@pytest.mark.anyio
async def test_query_is_authoritative_when_history_is_delayed(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    row = WorkspaceSyncOperation(
        id=inputs.id,
        workspace_id=svc_role.workspace_id,
        actor_id=svc_role.actor_id,
        direction="push",
        status="queued",
        stage="fetching",
        attempt=0,
        inputs=inputs.model_dump(mode="json"),
        actor=svc_role.model_dump(mode="json"),
        expires_at=datetime.now(UTC) + timedelta(hours=24),
        summary={"lifecycle_version": 2},
    )
    session.add(row)
    await session.commit()
    value = snapshot(inputs, svc_role, status="applying", revision=7)
    value = replace(
        value,
        state=replace(
            value.state, stage="finishing", data_applied=True, preview_revision=1
        ),
    )
    temporal_client(monkeypatch, [value])
    response = await SyncLifecycleService(session, svc_role).get(inputs.id)
    assert response.status == "applying" and response.stage == "finishing"
    assert response.state_revision == 7 and response.data_applied
    await session.refresh(row)
    assert row.status == "queued" and row.stage == "fetching"
    assert not session.dirty


@pytest.mark.anyio
async def test_lost_update_response_repeats_identical_command_without_sql_transition(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    value = snapshot(inputs, svc_role, status="ready", revision=3)
    value = replace(
        value,
        state=replace(
            value.state,
            stage="awaiting_confirmation",
            preview_revision=1,
            preview=SyncPreparedRef(
                "synthetic", "a" * 40, 3, [], value.state.expires_at
            ),
        ),
    )
    current = [value]
    _, handle = temporal_client(monkeypatch, current)
    attempts = 0

    async def update(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("Synthetic unavailable worker")
        current[0] = replace(
            value,
            state=replace(value.state, status="applying", stage="applying", revision=4),
        )

    handle.execute_update.side_effect = update
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=1, state_revision=3
    )
    service = SyncLifecycleService(session, svc_role)
    with pytest.raises(SyncOperationStartError):
        await service.command(inputs.id, "apply", command)
    assert (await service.command(inputs.id, "apply", command)).status == "applying"
    calls = handle.execute_update.await_args_list
    assert calls[0] == calls[1]
    assert (
        await session.scalar(select(func.count()).select_from(WorkspaceSyncOperation))
        == 0
    )


@pytest.mark.anyio
async def test_start_failure_logs_typed_cause_without_provider_data(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    client, _ = temporal_client(monkeypatch, [snapshot(inputs, svc_role)])
    client.start_workflow.side_effect = TimeoutError(
        "Synthetic sensitive provider detail"
    )
    service = SyncLifecycleService(session, svc_role)
    log = Mock()
    monkeypatch.setattr(service.logger, "warning", log)
    with pytest.raises(SyncOperationStartError):
        await service.create(inputs)
    assert log.call_args.kwargs["error_type"] == "TimeoutError"
    assert log.call_args.kwargs["action"] == "start"
    assert "sensitive" not in str(log.call_args)


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["completed", "expired", "failed"])
async def test_terminal_history_survives_temporal_retention(
    session, svc_role, monkeypatch, status
):
    inputs = push_inputs()
    session.add(
        WorkspaceSyncOperation(
            id=inputs.id,
            workspace_id=svc_role.workspace_id,
            actor_id=svc_role.actor_id,
            direction="push",
            status=status,
            stage="finished",
            attempt=0,
            inputs=inputs.model_dump(mode="json"),
            actor=svc_role.model_dump(mode="json"),
            expires_at=datetime.now(UTC),
            summary={
                "lifecycle_version": 2,
                "retryable": False,
                "lifecycle_revision": 8,
            },
        )
    )
    await session.commit()
    client, handle = temporal_client(monkeypatch, [])
    handle.query.side_effect = AssertionError("Retained audit must not query Temporal")
    response = await SyncLifecycleService(session, svc_role).get(inputs.id)
    assert response.status == status and response.state_revision == 8
    client.get_workflow_handle_for.assert_not_called()
    assert (
        await SyncLifecycleService(session, svc_role).create(inputs)
    ).status == status
    client.start_workflow.assert_not_called()
    assert inputs.push is not None
    changed = inputs.model_copy(
        update={"push": inputs.push.model_copy(update={"branch": "sync/changed"})}
    )
    with pytest.raises(SyncOperationConflictError):
        await SyncLifecycleService(session, svc_role).create(changed)


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["apply", "retry"])
@pytest.mark.parametrize("direction", ["push", "pull"])
async def test_push_command_checks_scope_before_consuming_preview(
    session, svc_role, monkeypatch, kind, direction
):
    inputs = (
        push_inputs()
        if direction == "push"
        else SyncOperationCreate.model_validate(
            {
                "id": str(uuid.uuid4()),
                "direction": "pull",
                "pull": {"commit_sha": "a" * 40},
            }
        )
    )
    role = svc_role.model_copy(update={"scopes": frozenset({"workspace_sync:pull"})})
    value = snapshot(
        inputs, role, status="ready" if kind == "apply" else "failed", revision=3
    )
    if direction == "pull":
        value = replace(
            value,
            state=replace(
                value.state,
                stage="awaiting_confirmation" if kind == "apply" else "applying",
                preview=SyncPreparedRef(
                    "synthetic",
                    "a" * 40,
                    0,
                    [],
                    value.state.expires_at,
                    write_scopes=[],
                ),
            ),
        )
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=1, state_revision=3
    )
    if direction == "push":
        with pytest.raises(ScopeDeniedError):
            await SyncLifecycleService(session, role).command(inputs.id, kind, command)
        handle.execute_update.assert_not_awaited()
        # Restoring access can use the same preview and command: none was consumed.
        await SyncLifecycleService(session, svc_role).command(inputs.id, kind, command)
    else:
        await SyncLifecycleService(session, role).command(inputs.id, kind, command)
    handle.execute_update.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["apply", "retry"])
@pytest.mark.parametrize("authority", ["revoked", "newly_granted", "current_push_only"])
async def test_pull_write_preflight_preserves_unconsumed_preview(
    session, svc_role, monkeypatch, kind, authority
):
    inputs = SyncOperationCreate.model_validate(
        {"id": str(uuid.uuid4()), "direction": "pull", "pull": {"commit_sha": "a" * 40}}
    )
    narrow = svc_role.model_copy(
        update={"scopes": frozenset({"workspace_sync:pull", "variable:read"})}
    )
    owner = narrow if authority == "newly_granted" else svc_role
    current = narrow if authority == "revoked" else svc_role
    if authority == "current_push_only":
        owner = svc_role.model_copy(
            update={
                "scopes": frozenset(
                    {"workspace_sync:pull", "variable:create", "variable:update"}
                )
            }
        )
        current = svc_role.model_copy(
            update={
                "scopes": frozenset(
                    {"workspace_sync:push", "variable:create", "variable:update"}
                )
            }
        )
    value = snapshot(
        inputs, owner, status="ready" if kind == "apply" else "failed", revision=3
    )
    value = replace(
        value,
        state=replace(
            value.state,
            stage="awaiting_confirmation" if kind == "apply" else "applying",
            preview_revision=1,
            preview=SyncPreparedRef(
                "synthetic",
                "a" * 40,
                0,
                [],
                value.state.expires_at,
                write_scopes=["variable:create", "variable:update"],
            ),
        ),
    )
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=1, state_revision=3
    )
    with pytest.raises(ScopeDeniedError):
        await SyncLifecycleService(session, current).command(inputs.id, kind, command)
    handle.execute_update.assert_not_awaited()
    assert value.state.revision == 3 and value.state.preview_revision == 1
    if authority == "revoked":
        await SyncLifecycleService(session, svc_role).command(inputs.id, kind, command)
        handle.execute_update.assert_awaited_once()
        assert handle.execute_update.await_args.args[1].command_id == command.command_id


@pytest.mark.anyio
@pytest.mark.parametrize("write_scopes", [None, []])
async def test_pull_permission_metadata_absent_requires_fresh_preview(
    session, svc_role, monkeypatch, write_scopes
):
    inputs = SyncOperationCreate.model_validate(
        {"id": str(uuid.uuid4()), "direction": "pull", "pull": {"commit_sha": "a" * 40}}
    )
    value = snapshot(inputs, svc_role, status="ready", revision=3)
    value = replace(
        value,
        state=replace(
            value.state,
            stage="awaiting_confirmation",
            preview_revision=1,
            preview=SyncPreparedRef(
                "synthetic",
                "a" * 40,
                0,
                [],
                value.state.expires_at,
                write_scopes=write_scopes,
            ),
        ),
    )
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=1, state_revision=3
    )
    if write_scopes is None:
        with pytest.raises(SyncOperationConflictError, match="fresh preview"):
            await SyncLifecycleService(session, svc_role).command(
                inputs.id, "apply", command
            )
        handle.execute_update.assert_not_awaited()
    else:
        await SyncLifecycleService(session, svc_role).command(
            inputs.id, "apply", command
        )
        handle.execute_update.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stage,data_applied", [("preparing", False), ("finishing", True)]
)
async def test_pull_retry_does_not_gate_preparation_or_committed_followups(
    session, svc_role, monkeypatch, stage, data_applied
):
    inputs = SyncOperationCreate.model_validate(
        {"id": str(uuid.uuid4()), "direction": "pull", "pull": {"commit_sha": "a" * 40}}
    )
    narrow = svc_role.model_copy(update={"scopes": frozenset({"workspace_sync:pull"})})
    value = snapshot(inputs, narrow, status="failed", revision=3)
    value = replace(
        value, state=replace(value.state, stage=stage, data_applied=data_applied)
    )
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=0, state_revision=3
    )
    await SyncLifecycleService(session, narrow).command(inputs.id, "retry", command)
    handle.execute_update.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("apply", "queued"),
        ("apply", "running"),
        ("apply", "failed"),
        ("retry", "queued"),
        ("retry", "running"),
        ("retry", "applying"),
    ],
)
async def test_command_rejects_future_revision_before_sending_update(
    session, svc_role, monkeypatch, kind, status
):
    inputs = SyncOperationCreate.model_validate(
        {"id": str(uuid.uuid4()), "direction": "pull", "pull": {"commit_sha": "a" * 40}}
    )
    narrow = svc_role.model_copy(update={"scopes": frozenset({"workspace_sync:pull"})})
    value = snapshot(inputs, narrow, status=status, revision=1)
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=1, state_revision=2
    )
    with pytest.raises(SyncOperationConflictError):
        await SyncLifecycleService(session, narrow).command(inputs.id, kind, command)
    handle.execute_update.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["running", "applying"])
async def test_lost_retry_response_retransmission_succeeds_while_in_progress(
    session, svc_role, monkeypatch, status
):
    inputs = push_inputs()
    # Retry was accepted at revision 2 and advanced the workflow to revision 3.
    value = snapshot(inputs, svc_role, status=status, revision=3)
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(), preview_revision=0, state_revision=2
    )
    response = await SyncLifecycleService(session, svc_role).command(
        inputs.id, "retry", command
    )
    assert response.status == status and response.state_revision == 3
    handle.execute_update.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("direction", "kind"),
    [("pull", "apply"), ("push", "retry"), ("pull", "retry")],
)
async def test_push_overrides_rejected_for_pull_or_retry(
    session, svc_role, monkeypatch, direction, kind
):
    inputs = (
        push_inputs()
        if direction == "push"
        else SyncOperationCreate.model_validate(
            {
                "id": str(uuid.uuid4()),
                "direction": "pull",
                "pull": {"commit_sha": "a" * 40},
            }
        )
    )
    status: SyncStatus = "ready" if kind == "apply" else "failed"
    value = snapshot(inputs, svc_role, status=status, revision=2)
    _, handle = temporal_client(monkeypatch, [value])
    command = SyncOperationCommand(
        command_id=uuid.uuid4(),
        preview_revision=1,
        state_revision=2,
        push=SyncPushApplyOverrides(message="Updated message"),
    )
    with pytest.raises(SyncOperationConflictError, match="Push overrides"):
        await SyncLifecycleService(session, svc_role).command(inputs.id, kind, command)
    handle.execute_update.assert_not_awaited()


@pytest.mark.anyio
async def test_push_overrides_forwarded_in_apply_update_and_update_id(
    session, svc_role, monkeypatch
):
    inputs = push_inputs()
    value = snapshot(inputs, svc_role, status="ready", revision=2)
    _, handle = temporal_client(monkeypatch, [value])
    overrides = SyncPushApplyOverrides(
        message="Updated commit message",
        branch="sync/renamed",
        create_pr=False,
    )
    command = SyncOperationCommand(
        command_id=uuid.uuid4(),
        preview_revision=1,
        state_revision=2,
        push=overrides,
    )
    await SyncLifecycleService(session, svc_role).command(inputs.id, "apply", command)
    handle.execute_update.assert_awaited_once()
    sync_command = handle.execute_update.call_args.args[1]
    assert sync_command.push == overrides
    update_id = handle.execute_update.call_args.kwargs["id"]
    assert update_id.endswith(fingerprint(overrides.model_dump(mode="json"))[:16])


@pytest.mark.anyio
async def test_completed_push_replay_rejects_different_overrides(
    session, svc_role, monkeypatch
):
    from tracecat.db.models import WorkspaceSyncOperation

    inputs = push_inputs()
    applied = SyncPushApplyOverrides(
        message="Applied commit message",
        branch="sync/applied",
        create_pr=False,
    )
    session.add(
        WorkspaceSyncOperation(
            id=inputs.id,
            workspace_id=svc_role.workspace_id,
            actor_id=svc_role.actor_id,
            direction="push",
            status="completed",
            stage="finished",
            attempt=1,
            inputs=inputs.model_dump(mode="json"),
            actor=svc_role.model_dump(mode="json"),
            expires_at=datetime.now(UTC),
            summary={
                "lifecycle_version": 2,
                "lifecycle_revision": 3,
                "apply_push": applied.model_dump(mode="json"),
            },
        )
    )
    await session.commit()
    value = snapshot(inputs, svc_role, status="completed", revision=3)
    _, handle = temporal_client(monkeypatch, [value])

    # Replaying with the exact applied overrides returns the completed receipt.
    same = SyncOperationCommand(
        command_id=uuid.uuid4(),
        preview_revision=0,
        state_revision=2,
        push=applied,
    )
    response = await SyncLifecycleService(session, svc_role).command(
        inputs.id, "apply", same
    )
    assert response.status == "completed"
    handle.execute_update.assert_not_awaited()

    # Replaying with different overrides must fail with conflict, not return success.
    different = SyncOperationCommand(
        command_id=same.command_id,
        preview_revision=0,
        state_revision=2,
        push=SyncPushApplyOverrides(
            message="Different message",
            branch="sync/other",
            create_pr=True,
        ),
    )
    with pytest.raises(SyncOperationConflictError):
        await SyncLifecycleService(session, svc_role).command(
            inputs.id, "apply", different
        )
    handle.execute_update.assert_not_awaited()

    # Replaying a retry (which omits push overrides) after completion returns the receipt.
    retry_replay = SyncOperationCommand(
        command_id=uuid.uuid4(),
        preview_revision=0,
        state_revision=2,
    )
    retry_response = await SyncLifecycleService(session, svc_role).command(
        inputs.id, "retry", retry_replay
    )
    assert retry_response.status == "completed"
    handle.execute_update.assert_not_awaited()
