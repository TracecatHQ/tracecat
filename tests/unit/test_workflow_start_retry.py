"""A workflow start that failed on an unavailable Temporal is sent once more on request.

NDJSON webhook batches ask for it: a 503 makes the sender repeat the batches
that already started. Real route and start service, with a fake Temporal client.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import orjson
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from tracecat import config
from tracecat.admission import pacing as pacing_module
from tracecat.admission.pacing import UNPACED, StartSlot
from tracecat.api.common import temporal_rpc_exception_handler
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.storage.object import InlineObject
from tracecat.webhooks import router as webhook_router_module
from tracecat.webhooks.dependencies import (
    validate_incoming_webhook,
    validate_workflow_definition,
)
from tracecat.workflow.executions import service as service_module
from tracecat.workflow.executions.enums import TriggerType
from tracecat.workflow.executions.service import (
    WorkflowExecutionsService,
    WorkflowStartTimeoutError,
)

_WF_ID = WorkflowUUID.new_uuid4()
_LIMIT_SECONDS = 2.0
_LATE = 0.75 * _LIMIT_SECONDS
_NEVER = 60 * _LIMIT_SECONDS
_LINES = 20
_BATCHES = 3
_DEFINITION: dict[str, Any] = {
    "title": "Intake",
    "description": "",
    "entrypoint": {"ref": "start"},
    "actions": [
        {"ref": "start", "action": "core.transform.reshape", "args": {"value": "ok"}}
    ],
}


@dataclass
class FakeTemporal:
    """Temporal client that keeps runs by ID and rejects a taken one."""

    faults: dict[int, Exception] = field(default_factory=dict)
    """What the n-th start call ends with."""
    landed: set[int] = field(default_factory=set)
    """Failing start calls that start the run all the same."""
    delays: dict[int, float] = field(default_factory=dict)
    """Seconds until the n-th start call is answered."""
    runs: dict[str, list[dict[str, int]]] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    store: AsyncMock = field(default_factory=AsyncMock)
    reserve: AsyncMock = field(default_factory=lambda: AsyncMock(return_value=UNPACED))
    refund: AsyncMock = field(default_factory=AsyncMock)

    async def start_workflow(self, _workflow: Any, args: Any, **kwargs: Any) -> None:
        self.calls.append({"args": args, **kwargs})
        number = len(self.calls)
        fault = self.faults.get(number)
        if taken := kwargs["id"] in self.runs:
            fault = WorkflowAlreadyStartedError(kwargs["id"], "DSLWorkflow")
        if not taken and (fault is None or number in self.landed):
            self.runs[kwargs["id"]] = args.trigger_inputs.data
        await asyncio.sleep(self.delays.get(number, 0))
        if fault is not None:
            raise fault

    def runs_per_line(self) -> list[int]:
        counts = Counter(line["n"] for batch in self.runs.values() for line in batch)
        return [counts[n] for n in range(_LINES)]


async def _store(_key: str, data: Any) -> InlineObject:
    return InlineObject(data=data)


@pytest.fixture
def temporal(monkeypatch: pytest.MonkeyPatch) -> FakeTemporal:
    temporal = FakeTemporal()
    temporal.store.side_effect = _store
    monkeypatch.setattr(config, "TEMPORAL__CLIENT_RPC_TIMEOUT", str(_LIMIT_SECONDS))
    monkeypatch.setattr(
        service_module,
        "get_object_storage",
        lambda: SimpleNamespace(store=temporal.store),
    )
    monkeypatch.setattr(
        service_module,
        "StartPacer",
        lambda: SimpleNamespace(reserve=temporal.reserve, refund=temporal.refund),
    )
    return temporal


@pytest.fixture
def service(temporal: FakeTemporal) -> Iterator[WorkflowExecutionsService]:
    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-runner",
    )
    service = WorkflowExecutionsService(client=temporal, role=role)  # ty: ignore[invalid-argument-type] -- fake client
    with patch.object(service, "_resolve_execution_timeout", return_value=None):
        yield service


async def _start(service: WorkflowExecutionsService, *, retry: bool = True) -> None:
    await service.create_workflow_execution_wait_for_start(
        dsl=DSLInput(**_DEFINITION),
        wf_id=_WF_ID,
        payload=[{"n": 0}],
        trigger_type=TriggerType.WEBHOOK,
        **({"retry_unanswered_start": True} if retry else {}),
    )


def _rpc_error(status: RPCStatusCode) -> RPCError:
    return RPCError(status.name, status, b"")


_UNAVAILABLE = pytest.mark.parametrize(
    "fault",
    [
        pytest.param(_rpc_error(RPCStatusCode.UNAVAILABLE), id="unavailable"),
        pytest.param(_rpc_error(RPCStatusCode.DEADLINE_EXCEEDED), id="deadline"),
    ],
)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@_UNAVAILABLE
@pytest.mark.parametrize("landed", [True, False])
async def test_second_try_repeats_only_the_start_call(
    service: WorkflowExecutionsService,
    temporal: FakeTemporal,
    fault: Exception,
    landed: bool,
) -> None:
    temporal.faults = {1: fault}
    temporal.landed = {1} if landed else set()

    await _start(service)

    first, second = temporal.calls
    assert first == second
    assert list(temporal.runs) == [first["id"]]
    temporal.store.assert_awaited_once()
    temporal.reserve.assert_awaited_once()
    temporal.refund.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("first_try_seconds", "remaining"),
    [(8, timedelta(seconds=12)), (25, timedelta(0))],
    ids=["delay_left", "delay_over"],
)
async def test_second_try_waits_only_for_the_rest_of_its_slot(
    service: WorkflowExecutionsService,
    temporal: FakeTemporal,
    monkeypatch: pytest.MonkeyPatch,
    first_try_seconds: int,
    remaining: timedelta,
) -> None:
    delay, timeout = timedelta(seconds=20), timedelta(minutes=5)
    temporal.reserve.return_value = StartSlot(delay=delay, reserved_at=100.0)
    temporal.faults = {1: _rpc_error(RPCStatusCode.UNAVAILABLE)}
    # Only the pacing clock moves, by one step per start call.
    clock = SimpleNamespace(
        monotonic=lambda: 100.0 + first_try_seconds * len(temporal.calls)
    )
    monkeypatch.setattr(pacing_module, "time", clock)

    with patch.object(service, "_resolve_execution_timeout", return_value=timeout):
        await _start(service)

    first, second = temporal.calls
    assert first.pop("start_delay") == delay
    assert first.pop("execution_timeout") == timeout + delay
    assert second.pop("start_delay", None) == (remaining or None)
    assert second.pop("execution_timeout") == timeout + remaining
    assert first == second
    temporal.store.assert_awaited_once()
    temporal.reserve.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "retry"),
    [
        (_rpc_error(RPCStatusCode.RESOURCE_EXHAUSTED), True),
        (_rpc_error(RPCStatusCode.INVALID_ARGUMENT), True),
        (_rpc_error(RPCStatusCode.UNAVAILABLE), False),
    ],
    ids=["throttled", "not_transient", "default"],
)
async def test_other_starts_are_sent_once(
    service: WorkflowExecutionsService,
    temporal: FakeTemporal,
    fault: Exception,
    retry: bool,
) -> None:
    temporal.faults = {1: fault}

    with pytest.raises(RPCError):
        await _start(service, retry=retry)

    assert len(temporal.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("retry", [True, False])
async def test_start_without_an_answer_is_sent_once(
    service: WorkflowExecutionsService, temporal: FakeTemporal, retry: bool
) -> None:
    temporal.delays = {1: _NEVER}

    with pytest.raises(WorkflowStartTimeoutError):
        await _start(service, retry=retry)

    assert len(temporal.calls) == 1
    temporal.refund.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("retry", [True, False])
async def test_late_answer_is_waited_for(
    service: WorkflowExecutionsService, temporal: FakeTemporal, retry: bool
) -> None:
    temporal.delays = {1: _LATE, 2: _LATE}

    await _start(service, retry=retry)

    assert len(temporal.calls) == 1


@pytest.mark.anyio
async def test_id_taken_on_the_first_try_still_raises(
    service: WorkflowExecutionsService, temporal: FakeTemporal
) -> None:
    wf_exec_id = generate_exec_id(_WF_ID)
    temporal.runs[wf_exec_id] = []

    with (
        patch.object(service_module, "generate_exec_id", return_value=wf_exec_id),
        pytest.raises(WorkflowAlreadyStartedError),
    ):
        await _start(service)

    assert len(temporal.calls) == 1
    temporal.refund.assert_awaited_once()


@pytest.mark.anyio
async def test_first_error_is_raised_when_both_tries_fail(
    service: WorkflowExecutionsService, temporal: FakeTemporal
) -> None:
    first = _rpc_error(RPCStatusCode.UNAVAILABLE)
    second = _rpc_error(RPCStatusCode.INTERNAL)
    temporal.faults = {1: first, 2: second}

    with pytest.raises(RPCError) as raised:
        await _start(service)

    assert raised.value is first
    assert first.__cause__ is second
    assert len(temporal.calls) == 2
    temporal.reserve.assert_awaited_once()
    temporal.refund.assert_not_awaited()


@pytest.mark.anyio
async def test_both_tries_share_the_time_limit(
    service: WorkflowExecutionsService, temporal: FakeTemporal
) -> None:
    temporal.faults = {1: _rpc_error(RPCStatusCode.UNAVAILABLE)}
    temporal.delays = {1: _LATE, 2: _NEVER}

    started = time.monotonic()
    with pytest.raises(WorkflowStartTimeoutError):
        await _start(service)

    assert time.monotonic() - started < _LATE + 0.75 * _LIMIT_SECONDS
    assert len(temporal.calls) == 2


@pytest.mark.anyio
async def test_cancelled_second_try_is_the_last(
    service: WorkflowExecutionsService, temporal: FakeTemporal
) -> None:
    temporal.faults = {1: _rpc_error(RPCStatusCode.UNAVAILABLE)}
    temporal.delays = {2: _NEVER}
    task = asyncio.create_task(_start(service))
    while len(temporal.calls) < 2:
        assert not task.done()
        await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(temporal.calls) == 2


# ---------------------------------------------------------------------------
# Webhook route
# ---------------------------------------------------------------------------


async def _no_delay[T](it: Iterable[T], *, delay: float = 0) -> AsyncIterator[T]:
    del delay
    for item in it:
        yield item


@pytest.fixture
def client(service: WorkflowExecutionsService) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(webhook_router_module.router)
    app.add_exception_handler(RPCError, temporal_rpc_exception_handler)

    async def _validate(request: Request) -> None:
        request.state.webhook_include_headers = False
        request.state.webhook_trigger_id = None
        request.state.webhook_awaitable = True
        ctx_role.set(service.role)

    app.dependency_overrides[validate_incoming_webhook] = _validate
    app.dependency_overrides[validate_workflow_definition] = lambda: SimpleNamespace(
        content=_DEFINITION, registry_lock=None
    )
    with (
        patch.object(
            WorkflowExecutionsService, "connect", AsyncMock(return_value=service)
        ),
        patch.object(webhook_router_module, "cooperative", _no_delay),
    ):
        yield TestClient(app, raise_server_exceptions=False)


def _send(client: TestClient) -> httpx2.Response:
    return client.post(
        f"/webhooks/{_WF_ID.short()}/secret",
        content=b"\n".join(orjson.dumps({"n": n}) for n in range(_LINES)),
        headers={"content-type": "application/x-ndjson"},
    )


def _assert_503(response: httpx2.Response) -> None:
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json()["detail"]["code"] == "temporal_unavailable"


@_UNAVAILABLE
@pytest.mark.parametrize("landed", [True, False])
def test_unavailable_batch_start_does_not_fail_the_request(
    client: TestClient, temporal: FakeTemporal, fault: Exception, landed: bool
) -> None:
    temporal.faults = {2: fault}
    temporal.landed = {2} if landed else set()

    response = _send(client)

    assert response.status_code == 200
    assert temporal.runs_per_line() == [1] * _LINES
    assert response.json()["wf_exec_id"] == list(temporal.runs)[-1]


@_UNAVAILABLE
@pytest.mark.parametrize(
    "second_status", [RPCStatusCode.UNAVAILABLE, RPCStatusCode.INTERNAL]
)
def test_batch_failing_twice_answers_503_and_stops(
    client: TestClient,
    temporal: FakeTemporal,
    fault: Exception,
    second_status: RPCStatusCode,
) -> None:
    temporal.faults = {2: fault, 3: _rpc_error(second_status)}

    _assert_503(_send(client))

    first, second, third = temporal.calls
    assert first["id"] != second["id"]
    assert second == third
    assert [line["n"] for line in third["args"].trigger_inputs.data] == [*range(8, 16)]
    assert temporal.reserve.await_count == 2
    temporal.refund.assert_not_awaited()


def test_batch_without_an_answer_is_sent_once(
    client: TestClient, temporal: FakeTemporal
) -> None:
    temporal.delays = {2: _NEVER}

    _assert_503(_send(client))

    assert len(temporal.calls) == 2


def test_throttled_batch_answers_503_at_once(
    client: TestClient, temporal: FakeTemporal
) -> None:
    temporal.faults = {2: _rpc_error(RPCStatusCode.RESOURCE_EXHAUSTED)}

    _assert_503(_send(client))

    assert len(temporal.calls) == 2


def test_identical_requests_each_run_in_full(
    client: TestClient, temporal: FakeTemporal
) -> None:
    assert [_send(client).status_code for _ in range(2)] == [200, 200]
    assert temporal.runs_per_line() == [2] * _LINES
    assert len(temporal.calls) == 2 * _BATCHES


def test_single_payload_start_is_sent_once(
    client: TestClient, temporal: FakeTemporal
) -> None:
    temporal.faults = {1: _rpc_error(RPCStatusCode.UNAVAILABLE)}

    _assert_503(client.post(f"/webhooks/{_WF_ID.short()}/secret", json={"n": 0}))

    assert len(temporal.calls) == 1
