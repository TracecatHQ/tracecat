"""Admission gate wiring in the executor action activity."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from tracecat import config
from tracecat.admission.gate import NotAdmittedError
from tracecat.admission.leases import Waiter
from tracecat.admission.types import (
    ADMISSION_ACK_SIGNAL,
    ADMISSION_WAKE_SIGNAL,
    ConcurrencyResource,
    NotAdmitted,
    NotAdmittedReason,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import ActionStatement, RunActionInput, RunContext
from tracecat.executor import activities as executor_activities
from tracecat.executor.activities import ExecutorActivities
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock

STARTED = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-executor"],
    )


def _run_input(
    *, for_each: str | None = None, agent_session_id: uuid.UUID | None = None
) -> RunActionInput:
    wf_id = WorkflowUUID.new_uuid4()
    action_name = "core.transform.reshape"
    return RunActionInput(
        task=ActionStatement(
            action=action_name,
            args={"value": "ok"},
            ref="limited",
            for_each=for_each,
        ),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=f"{wf_id.short()}/exec_test",
            wf_run_id=uuid.uuid4(),
            environment="test",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test-version"},
            actions={action_name: "tracecat_registry"},
        ),
        agent_session_id=agent_session_id,
    )


def _info(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "attempt": 2,
        "activity_id": "7",
        "workflow_id": "wf_x/exec_y",
        "workflow_run_id": "run-1",
        "task_queue": "shared-action-queue",
        "started_time": STARTED,
        "scheduled_time": STARTED,
        "start_to_close_timeout": timedelta(seconds=120),
        "schedule_to_close_timeout": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _lease(units: int = 1) -> MagicMock:
    lease = MagicMock()
    lease.units = units
    lease.renew = AsyncMock(return_value=None)
    lease.release = AsyncMock(return_value=[])
    return lease


@pytest.fixture
def mocks() -> Iterator[SimpleNamespace]:
    with (
        patch.object(executor_activities, "activity") as mock_activity,
        patch.object(executor_activities, "get_executor_backend"),
        patch.object(
            executor_activities, "dispatch_action", new_callable=AsyncMock
        ) as dispatch,
        patch.object(
            executor_activities, "materialize_context", new_callable=AsyncMock
        ) as materialize,
        patch.object(
            executor_activities.gate, "acquire", new_callable=AsyncMock
        ) as acquire,
    ):
        mock_activity.info.return_value = _info()
        mock_activity.heartbeat = MagicMock()
        materialize.side_effect = lambda ctx: ctx
        dispatch.return_value = {"ok": True}
        yield SimpleNamespace(
            activity=mock_activity,
            dispatch=dispatch,
            materialize=materialize,
            acquire=acquire,
        )


@pytest.mark.anyio
async def test_not_admitted_returns_before_any_effect(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=4, limit=4
    )

    result = await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert result == NotAdmitted(
        resource=ConcurrencyResource.ACTIONS, in_use=4, limit=4, attempt=2
    )
    mocks.materialize.assert_not_awaited()
    mocks.dispatch.assert_not_awaited()
    kwargs = mocks.acquire.await_args.kwargs
    assert kwargs["org_id"] == role.organization_id
    assert kwargs["resource"] is ConcurrencyResource.ACTIONS
    assert kwargs["lease_id"] == "run-1:7:2"
    assert kwargs["units"] == 1
    assert kwargs["deadline"] == STARTED + timedelta(seconds=120)


@pytest.mark.anyio
async def test_agent_tool_calls_count_against_the_tool_call_limit(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.acquire.return_value = _lease()

    result = await ExecutorActivities.execute_action_activity(
        _run_input(agent_session_id=uuid.uuid4()), role
    )

    assert not isinstance(result, NotAdmitted)
    mocks.dispatch.assert_awaited_once()
    assert mocks.acquire.await_args.kwargs["resource"] is (
        ConcurrencyResource.TOOL_CALLS
    )


@pytest.mark.anyio
async def test_not_admitted_tool_call_executes_nothing(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.TOOL_CALLS, in_use=2, limit=2
    )

    result = await ExecutorActivities.execute_action_activity(
        _run_input(agent_session_id=uuid.uuid4()), role
    )

    assert result == NotAdmitted(
        resource=ConcurrencyResource.TOOL_CALLS, in_use=2, limit=2, attempt=2
    )
    mocks.materialize.assert_not_awaited()
    mocks.dispatch.assert_not_awaited()


@pytest.mark.anyio
async def test_for_each_reserves_its_width_and_runs_no_wider(
    role: Role, mocks: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY", 6)
    lease = _lease(units=2)  # the gate clamped 6 to the org's limit of 2
    mocks.acquire.return_value = lease

    await ExecutorActivities.execute_action_activity(
        _run_input(for_each="${{ for var.x in [1, 2, 3] }}"), role
    )

    assert mocks.acquire.await_args.kwargs["units"] == 6
    assert mocks.dispatch.await_args.kwargs["max_concurrency"] == 2
    lease.release.assert_awaited_once()


@pytest.mark.anyio
async def test_uncounted_run_keeps_the_configured_width(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.acquire.return_value = None  # unlimited, or failed open

    await ExecutorActivities.execute_action_activity(
        _run_input(for_each="${{ for var.x in [1, 2, 3] }}"), role
    )

    assert mocks.acquire.await_args.kwargs["units"] > 1
    assert mocks.dispatch.await_args.kwargs["max_concurrency"] is None


@pytest.mark.anyio
async def test_lease_is_released_when_the_action_fails(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease()
    mocks.acquire.return_value = lease
    mocks.dispatch.side_effect = RuntimeError("boom")

    with pytest.raises(ApplicationError):
        await ExecutorActivities.execute_action_activity(_run_input(), role)

    lease.release.assert_awaited_once()


@pytest.mark.anyio
async def test_lease_is_released_when_materialization_fails(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease()
    mocks.acquire.return_value = lease
    mocks.materialize.side_effect = OSError("s3 down")

    with pytest.raises(OSError):
        await ExecutorActivities.execute_action_activity(_run_input(), role)

    lease.release.assert_awaited_once()
    mocks.dispatch.assert_not_awaited()


@pytest.mark.anyio
async def test_renewal_runs_even_with_heartbeats_off(
    role: Role, mocks: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(executor_activities, "LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    lease = _lease()
    mocks.acquire.return_value = lease

    async def slow_dispatch(**_: Any) -> dict[str, bool]:
        await asyncio.sleep(0.08)
        return {"ok": True}

    mocks.dispatch.side_effect = slow_dispatch

    await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert lease.renew.await_count >= 2
    mocks.activity.heartbeat.assert_not_called()
    lease.release.assert_awaited_once()


@pytest.mark.anyio
async def test_heartbeat_loop_heartbeats_before_renewing() -> None:
    order: list[str] = []

    async def renew() -> None:
        order.append("renew")

    with patch.object(executor_activities, "activity") as mock_activity:
        mock_activity.heartbeat = MagicMock(side_effect=lambda _: order.append("hb"))
        task = asyncio.create_task(
            executor_activities._heartbeat_loop(0.01, "ref", "action", renew=renew)
        )
        await asyncio.sleep(0.035)
        task.cancel()
        await task

    assert order[:4] == ["hb", "renew", "hb", "renew"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("overrides", "lease_id", "deadline"),
    [
        ({}, "run-1:7:2", STARTED + timedelta(seconds=120)),
        (
            {
                "scheduled_time": STARTED - timedelta(seconds=5),
                "start_to_close_timeout": timedelta(seconds=120),
                "schedule_to_close_timeout": timedelta(seconds=30),
            },
            "run-1:7:2",
            STARTED + timedelta(seconds=25),
        ),
        (
            {
                "workflow_run_id": None,
                "scheduled_time": STARTED - timedelta(seconds=5),
                "start_to_close_timeout": None,
                "schedule_to_close_timeout": timedelta(seconds=30),
            },
            "wf_x/exec_y:7:2",
            STARTED + timedelta(seconds=25),
        ),
        (
            {"workflow_run_id": None, "workflow_id": None, "attempt": 3},
            "no-workflow:7:3",
            STARTED + timedelta(seconds=120),
        ),
    ],
)
async def test_lease_id_and_deadline_follow_the_activity_info(
    role: Role,
    mocks: SimpleNamespace,
    overrides: dict[str, Any],
    lease_id: str,
    deadline: datetime,
) -> None:
    mocks.activity.info.return_value = _info(**overrides)
    mocks.acquire.return_value = _lease()

    await ExecutorActivities.execute_action_activity(_run_input(), role)

    kwargs = mocks.acquire.await_args.kwargs
    assert kwargs["lease_id"] == lease_id
    assert kwargs["deadline"] == deadline


@pytest.mark.anyio
async def test_lease_deadline_without_activity_timeouts_uses_executor_timeouts(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.activity.info.return_value = _info(
        start_to_close_timeout=None, schedule_to_close_timeout=None
    )
    mocks.acquire.return_value = _lease()
    fallback = timedelta(
        seconds=config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT
        + config.TRACECAT__EXECUTOR_ACTIVITY_PLATFORM_TIMEOUT
    )

    before = datetime.now(UTC)
    await ExecutorActivities.execute_action_activity(_run_input(), role)
    after = datetime.now(UTC)

    deadline = mocks.acquire.await_args.kwargs["deadline"]
    assert before + fallback <= deadline <= after + fallback


def _probe_input() -> RunActionInput:
    return _run_input().model_copy(update={"ack_admission": True})


@pytest.mark.anyio
async def test_admitted_probe_signals_the_run(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.activity.info.return_value = _info(attempt=1)
    mocks.acquire.return_value = _lease()
    handle = MagicMock()
    handle.signal = AsyncMock(return_value=None)
    mocks.activity.client.return_value.get_workflow_handle.return_value = handle

    await ExecutorActivities.execute_action_activity(_probe_input(), role)

    mocks.activity.client.return_value.get_workflow_handle.assert_called_once_with(
        "wf_x/exec_y", run_id="run-1"
    )
    handle.signal.assert_awaited_once_with(ADMISSION_ACK_SIGNAL, "7")


@pytest.mark.anyio
async def test_retry_attempt_probe_does_not_signal_the_run(
    role: Role, mocks: SimpleNamespace
) -> None:
    """Platform retries of an admitted probe must not spam WorkflowExecutionSignaled."""
    mocks.activity.info.return_value = _info(attempt=2)
    mocks.acquire.return_value = _lease()
    handle = MagicMock()
    handle.signal = AsyncMock(return_value=None)
    mocks.activity.client.return_value.get_workflow_handle.return_value = handle

    await ExecutorActivities.execute_action_activity(_probe_input(), role)

    handle.signal.assert_not_awaited()
    mocks.activity.client.assert_not_called()


@pytest.mark.anyio
async def test_not_admitted_carries_workflow_owned_user_retries_flag(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.activity.info.return_value = _info(attempt=3)
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=4, limit=4
    )
    run_input = _run_input().model_copy(
        update={"workflow_owned_user_retries": True, "user_attempt": 1}
    )

    result = await ExecutorActivities.execute_action_activity(run_input, role)

    assert isinstance(result, NotAdmitted)
    assert result.attempt == 3
    assert result.workflow_owned_user_retries is True
    assert result.ran_nothing_for_user is True


@pytest.mark.anyio
async def test_not_admitted_probe_and_plain_dispatch_send_no_signal(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.acquire.return_value = _lease()
    await ExecutorActivities.execute_action_activity(_run_input(), role)

    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=1, limit=1
    )
    await ExecutorActivities.execute_action_activity(_probe_input(), role)

    mocks.activity.client.assert_not_called()


@pytest.mark.anyio
async def test_failed_admission_signal_does_not_fail_the_action(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.activity.info.return_value = _info(attempt=1)
    mocks.acquire.return_value = _lease()
    handle = MagicMock()
    handle.signal = AsyncMock(side_effect=RuntimeError("temporal unreachable"))
    mocks.activity.client.return_value.get_workflow_handle.return_value = handle

    result = await ExecutorActivities.execute_action_activity(_probe_input(), role)

    assert not isinstance(result, NotAdmitted)
    mocks.dispatch.assert_awaited_once()


@pytest.mark.anyio
async def test_cancellation_during_admission_signal_releases_the_lease(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.activity.info.return_value = _info(attempt=1)
    lease = _lease()
    mocks.acquire.return_value = lease
    handle = MagicMock()
    handle.signal = AsyncMock(side_effect=asyncio.CancelledError())
    mocks.activity.client.return_value.get_workflow_handle.return_value = handle

    with pytest.raises(asyncio.CancelledError):
        await ExecutorActivities.execute_action_activity(_probe_input(), role)

    lease.release.assert_awaited_once()
    mocks.dispatch.assert_not_awaited()


def _wake_input(**kwargs: Any) -> RunActionInput:
    return _run_input(**kwargs).model_copy(update={"wake_on_release": True})


def _closed_run() -> RPCError:
    return RPCError(
        "workflow execution already completed", RPCStatusCode.NOT_FOUND, b""
    )


def _waiter(name: str) -> Waiter:
    return Waiter(workflow_id=f"wf_{name}/exec_{name}", run_id=f"run-{name}")


def _signal_handles(
    mocks: SimpleNamespace, outcomes: dict[str, BaseException | None]
) -> list[tuple[str, str]]:
    """Signal each run with the given outcome; returns (run ID, signal) sent."""
    sent: list[tuple[str, str]] = []

    def get_handle(_workflow_id: str, *, run_id: str) -> MagicMock:
        async def signal(name: str, *args: Any) -> None:
            del args
            sent.append((run_id, name))
            if (error := outcomes.get(run_id)) is not None:
                raise error

        handle = MagicMock()
        handle.signal = AsyncMock(side_effect=signal)
        return handle

    mocks.activity.client.return_value.get_workflow_handle.side_effect = get_handle
    return sent


@pytest.mark.anyio
async def test_only_opted_in_action_dispatches_queue_their_run(
    role: Role, mocks: SimpleNamespace
) -> None:
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=1, limit=1
    )

    opted_in_result = await ExecutorActivities.execute_action_activity(
        _wake_input(), role
    )
    opted_in = mocks.acquire.await_args.kwargs["waiter"]
    plain_result = await ExecutorActivities.execute_action_activity(_run_input(), role)
    plain = mocks.acquire.await_args.kwargs["waiter"]
    tool_call_result = await ExecutorActivities.execute_action_activity(
        _wake_input(agent_session_id=uuid.uuid4()), role
    )
    tool_call = mocks.acquire.await_args.kwargs["waiter"]

    assert opted_in == Waiter(workflow_id="wf_x/exec_y", run_id="run-1")
    assert plain is None
    assert tool_call is None
    assert isinstance(opted_in_result, NotAdmitted) and opted_in_result.queued is True
    assert isinstance(plain_result, NotAdmitted) and plain_result.queued is False
    assert (
        isinstance(tool_call_result, NotAdmitted) and tool_call_result.queued is False
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reason",
    [
        NotAdmittedReason.EXECUTOR_OVERLOADED,
        NotAdmittedReason.LIMIT_UNAVAILABLE,
    ],
)
async def test_deferred_refusal_never_sets_queued(
    role: Role, mocks: SimpleNamespace, reason: NotAdmittedReason
) -> None:
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=-1, limit=-1, reason=reason
    )

    result = await ExecutorActivities.execute_action_activity(_wake_input(), role)

    assert isinstance(result, NotAdmitted)
    assert result.reason == reason
    assert result.queued is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ack_admission", "attempt", "expected_dequeue"),
    [
        (True, 1, True),
        (False, 1, False),
        (True, 2, False),
        (False, 2, False),
    ],
)
async def test_only_first_attempt_probe_dequeues_waiter_on_admission(
    role: Role,
    mocks: SimpleNamespace,
    ack_admission: bool,
    attempt: int,
    expected_dequeue: bool,
) -> None:
    mocks.activity.info.return_value = _info(attempt=attempt)
    mocks.acquire.return_value = _lease()
    handle = MagicMock()
    handle.signal = AsyncMock(return_value=None)
    mocks.activity.client.return_value.get_workflow_handle.return_value = handle

    run_input = _wake_input().model_copy(update={"ack_admission": ack_admission})
    await ExecutorActivities.execute_action_activity(run_input, role)

    assert mocks.acquire.await_args.kwargs["dequeue_waiter"] is expected_dequeue


@pytest.mark.anyio
async def test_wide_for_each_never_queues_its_run(
    role: Role, mocks: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A one-unit release would wake it into another refusal; it waits on its timer."""
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY", 4)
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=3, limit=4
    )

    result = await ExecutorActivities.execute_action_activity(
        _wake_input(for_each="${{ for var.x in [1, 2, 3, 4] }}"), role
    )

    assert isinstance(result, NotAdmitted)
    assert result.queued is False
    kwargs = mocks.acquire.await_args.kwargs
    assert kwargs["units"] == 4
    assert kwargs["waiter"] is None


@pytest.mark.anyio
async def test_one_wide_for_each_still_queues_its_run(
    role: Role, mocks: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY", 1)
    mocks.acquire.side_effect = NotAdmittedError(
        resource=ConcurrencyResource.ACTIONS, in_use=1, limit=1
    )

    result = await ExecutorActivities.execute_action_activity(
        _wake_input(for_each="${{ for var.x in [1, 2] }}"), role
    )

    assert isinstance(result, NotAdmitted)
    assert result.queued is True
    assert mocks.acquire.await_args.kwargs["waiter"] == Waiter(
        workflow_id="wf_x/exec_y", run_id="run-1"
    )


@pytest.mark.anyio
async def test_release_that_frees_units_wakes_the_popped_run(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease()
    lease.release.return_value = [_waiter("blocked")]
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {})

    result = await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert not isinstance(result, NotAdmitted)
    lease.release.assert_awaited_once_with(pop_waiters=True)
    assert sent == [("run-blocked", ADMISSION_WAKE_SIGNAL)]


@pytest.mark.anyio
async def test_multi_unit_release_wakes_every_popped_waiter(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease(units=4)
    lease.release.return_value = [_waiter(f"w{i}") for i in range(4)]
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {})

    result = await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert not isinstance(result, NotAdmitted)
    lease.release.assert_awaited_once_with(pop_waiters=True)
    assert sent == [(f"run-w{i}", ADMISSION_WAKE_SIGNAL) for i in range(4)]


@pytest.mark.anyio
async def test_multi_unit_release_still_wakes_already_popped_waiters_after_max_skips(
    role: Role, mocks: SimpleNamespace
) -> None:
    """Hitting ADMISSION_WAKE_MAX_SKIPS on one closed slot still wakes the rest."""
    lease = _lease(units=3)
    lease.release.return_value = [
        _waiter("closed-0"),
        _waiter("open-1"),
        _waiter("open-2"),
    ]
    lease.store.pop_waiter = AsyncMock(
        side_effect=[_waiter(f"closed-{i}") for i in range(1, 10)]
    )
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {f"run-closed-{i}": _closed_run() for i in range(10)})

    await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert [run_id for run_id, _ in sent] == [
        "run-closed-0",
        "run-closed-1",
        "run-closed-2",
        "run-closed-3",
        "run-open-1",
        "run-open-2",
    ]
    assert (
        lease.store.pop_waiter.await_count
        == executor_activities.ADMISSION_WAKE_MAX_SKIPS
    )


@pytest.mark.anyio
async def test_wake_skips_closed_runs_for_the_next_waiter(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease()
    lease.release.return_value = [_waiter("closed-1")]
    lease.store.pop_waiter = AsyncMock(
        side_effect=[_waiter("closed-2"), _waiter("open")]
    )
    mocks.acquire.return_value = lease
    sent = _signal_handles(
        mocks, {"run-closed-1": _closed_run(), "run-closed-2": _closed_run()}
    )

    await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert [run_id for run_id, _ in sent] == [
        "run-closed-1",
        "run-closed-2",
        "run-open",
    ]


@pytest.mark.anyio
async def test_wake_gives_up_after_a_few_closed_runs(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease()
    lease.release.return_value = [_waiter("closed-0")]
    lease.store.pop_waiter = AsyncMock(
        side_effect=[_waiter(f"closed-{i}") for i in range(1, 10)]
    )
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {f"run-closed-{i}": _closed_run() for i in range(10)})

    await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert len(sent) == 1 + executor_activities.ADMISSION_WAKE_MAX_SKIPS
    assert (
        lease.store.pop_waiter.await_count
        == executor_activities.ADMISSION_WAKE_MAX_SKIPS
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""),
        RuntimeError("temporal unreachable"),
        TimeoutError(),
    ],
)
async def test_ambiguous_wake_failure_stops_and_never_fails_the_action(
    role: Role, mocks: SimpleNamespace, error: Exception
) -> None:
    lease = _lease()
    lease.release.return_value = [_waiter("blocked")]
    lease.store.pop_waiter = AsyncMock()
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {"run-blocked": error})

    result = await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert not isinstance(result, NotAdmitted)
    assert sent == [("run-blocked", ADMISSION_WAKE_SIGNAL)]
    lease.store.pop_waiter.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""),
        RuntimeError("temporal unreachable"),
        TimeoutError(),
    ],
)
async def test_ambiguous_wake_failure_still_signals_remaining_popped_waiters(
    role: Role, mocks: SimpleNamespace, error: Exception
) -> None:
    """An error or timeout on waiter 0 of 3 must still signal waiters 1 and 2."""
    lease = _lease(units=3)
    lease.release.return_value = [_waiter("w0"), _waiter("w1"), _waiter("w2")]
    lease.store.pop_waiter = AsyncMock()
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {"run-w0": error})

    result = await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert not isinstance(result, NotAdmitted)
    assert sent == [
        ("run-w0", ADMISSION_WAKE_SIGNAL),
        ("run-w1", ADMISSION_WAKE_SIGNAL),
        ("run-w2", ADMISSION_WAKE_SIGNAL),
    ]
    lease.store.pop_waiter.assert_not_awaited()


@pytest.mark.anyio
async def test_pop_waiter_failure_still_signals_remaining_popped_waiters(
    role: Role, mocks: SimpleNamespace
) -> None:
    """A timeout or Redis error inside pop_waiter must not strand later popped runs."""
    lease = _lease(units=3)
    lease.release.return_value = [_waiter("closed-0"), _waiter("w1"), _waiter("w2")]
    lease.store.pop_waiter = AsyncMock(side_effect=TimeoutError())
    mocks.acquire.return_value = lease
    sent = _signal_handles(mocks, {"run-closed-0": _closed_run()})

    with patch.object(executor_activities, "logger") as log:
        result = await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert not isinstance(result, NotAdmitted)
    assert sent == [
        ("run-closed-0", ADMISSION_WAKE_SIGNAL),
        ("run-w1", ADMISSION_WAKE_SIGNAL),
        ("run-w2", ADMISSION_WAKE_SIGNAL),
    ]
    pop_warnings = [
        c
        for c in log.warning.call_args_list
        if c.args[0] == "concurrency.wake_pop_failed"
    ]
    assert len(pop_warnings) == 1
    assert "workflow_id" not in pop_warnings[0].kwargs


@pytest.mark.anyio
async def test_failed_action_still_wakes_the_popped_run(
    role: Role, mocks: SimpleNamespace
) -> None:
    lease = _lease()
    lease.release.return_value = [_waiter("blocked")]
    mocks.acquire.return_value = lease
    mocks.dispatch.side_effect = RuntimeError("boom")
    sent = _signal_handles(mocks, {})

    with pytest.raises(ApplicationError):
        await ExecutorActivities.execute_action_activity(_run_input(), role)

    assert sent == [("run-blocked", ADMISSION_WAKE_SIGNAL)]
